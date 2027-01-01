# tests/test_voicecaddie_lm.py
import asyncio
import queue
import struct
import threading
import time

import pytest
import sc4pro_protocol as sc4
from sc4pro_driver import Sc4ProDriver
from voicecaddie_lm import ShotInfo, ShotDeduper, VoiceCaddieLM


def _shot(shot_id=None, arrival=0.0, metrics=None):
    return ShotInfo(ball_hit=True, arrival=arrival,
                    metrics=metrics or {}, shot_id=shot_id)


def test_dedup_same_shot_id_within_window_rejected():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A1", arrival=0.3)) is False


def test_dedup_different_shot_id_accepted():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A2", arrival=0.3)) is True


def test_dedup_window_expiry_accepts():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A1", arrival=2.0)) is True


def test_dedup_no_id_uses_arrival_window():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(arrival=0.0)) is True
    assert d.should_accept(_shot(arrival=0.3)) is False   # burst duplicate
    assert d.should_accept(_shot(arrival=2.0)) is True    # next shot


def test_shot_info_is_frozen():
    # Ruling: the brief's version wrapped `assert False` in a try/except/pass,
    # which swallows the assertion and passes whether or not ShotInfo is frozen.
    # Assert the frozen invariant directly so an unfreeze regresses loudly.
    s = _shot()
    raised = False
    try:
        s.ball_hit = False
    except Exception:
        raised = True
    assert raised, "ShotInfo must be frozen"


class _FakeClient:
    """Stands in for BleakClient; is_connected is settable."""
    def __init__(self):
        self.is_connected = False
        self.services = []          # empty -> nothing to subscribe
        self.disconnected_cb = None

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    async def start_notify(self, char, cb):
        pass


# --- driver integration test scaffolding -------------------------------
# Synthetic SC4 Pro shot packets. The byte layout matches the device wire
# format (pinned by tests/test_sc4pro_protocol.py); the flight numbers are the
# real values captured from the garage probe, packed as float32 so the decode
# assertions are exact.


def _f32(x):
    return struct.pack("<f", x)


def _shot_packet(index, seq, payload13):
    """20-byte shot packet: [0x53][0x73][index u16LE][seq u8][payload 13B][0x45][cs]."""
    pkt = bytearray(20)
    pkt[0] = 0x53
    pkt[1] = sc4.CMD_SHOT
    pkt[2] = index & 0xFF
    pkt[3] = (index >> 8) & 0xFF
    pkt[4] = seq
    pkt[5:18] = payload13
    pkt[18] = 0x45
    pkt[19] = sc4.checksum(pkt)
    return bytes(pkt)


def _shot_packets(index=0):
    """The six sub-packets of one shot, as full packets keyed by seq."""
    seq1 = bytes([26, 12, 31, 13, 22, 39, 0, 3]) + _f32(17.5) + bytes([0])
    seq2 = _f32(1000.0) + _f32(20.0) + _f32(59.589) + bytes([0])
    seq3 = _f32(44.0) + _f32(17.0) + _f32(191.64) + bytes([0])
    seq4 = _f32(200.0) + _f32(35.0) + _f32(4400.0) + bytes([0])
    seq5 = _f32(-1.9) + _f32(19.4) + bytes([0xD3, 0x00, 0x30, 0x00, 0x00])
    seq6 = struct.pack("<Hhhhh", 4379, 562, 732, 128, -70) + bytes([0, 0, 0])
    payloads = {1: seq1, 2: seq2, 3: seq3, 4: seq4, 5: seq5, 6: seq6}
    return {seq: _shot_packet(index, seq, p) for seq, p in payloads.items()}


def _ack_packet(cmd):
    pkt = bytearray(20)
    pkt[0] = 0x53
    pkt[1] = cmd
    pkt[2] = 0x01          # status byte; the driver matches acks by cmd only
    pkt[18] = 0x45
    pkt[19] = sc4.checksum(pkt)
    return bytes(pkt)


class _FakeChar:
    def __init__(self, uuid, properties):
        self.uuid = uuid
        self.properties = list(properties)
        self.descriptors = []
        self.handle = 0


class _FakeService:
    def __init__(self, uuid, chars):
        self.uuid = uuid
        self.characteristics = chars
        self.description = ""


class _FakeSc4Client:
    """Simulates an SC4 Pro over BLE: acks every command, pushes the seq=1
    sub-packet on a ball hit, and answers ShotDataRequest(N) with sub-packet
    N+1 (N=6 is a no-op terminator)."""

    def __init__(self):
        self.services = [_FakeService(sc4.SERVICE_UUID, [
            _FakeChar(sc4.TX_UUID, {"write"}),
            _FakeChar(sc4.RX_UUID, {"notify"}),
        ])]
        self.is_connected = True
        self.address = "e0:53:70:5e:20:e6"
        self._rx_char = self.services[0].characteristics[1]
        self._notify_cb = None
        self.written = []
        self.shot_packets = _shot_packets(0)

    async def write_gatt_char(self, char, packet, response=False):
        packet = bytes(packet)
        self.written.append(packet)
        cmd = packet[1]
        if cmd == sc4.CMD_SHOT:
            seq = packet[4]
            if 1 <= seq <= 5:
                self._push(self.shot_packets[seq + 1])
        else:
            self._push(_ack_packet(cmd))

    async def start_notify(self, char, cb):
        if str(char.uuid).lower() == sc4.RX_UUID.lower():
            self._notify_cb = cb

    async def connect(self):
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False

    def _push(self, packet):
        if self._notify_cb is not None:
            self._notify_cb(self._rx_char, packet)


def test_on_driver_shot_builds_and_queues():
    # The client's shot-emission seam: a complete decoded shot becomes a
    # ShotInfo with ball_hit=True, the index as shot_id, merged metrics.
    lm = VoiceCaddieLM()
    lm._on_driver_shot(7, {"ball_speed": 59.589, "carry": 191.64, "club": 3})
    assert lm.shot_queue.qsize() == 1
    shot = lm.shot_queue.get()
    assert shot.ball_hit is True
    assert shot.shot_id == "7"
    assert shot.metrics["ball_speed"] == 59.589


def test_on_driver_shot_dedup_same_index_rejected():
    # A re-pushed shot (same index) within the dedup window is collapsed.
    lm = VoiceCaddieLM()
    lm._on_driver_shot(7, {"ball_speed": 59.589})
    lm._on_driver_shot(7, {"ball_speed": 59.589})
    assert lm.shot_queue.qsize() == 1


def test_on_driver_shot_distinct_index_accepted():
    lm = VoiceCaddieLM()
    lm._on_driver_shot(7, {"ball_speed": 59.589})
    lm._on_driver_shot(8, {"ball_speed": 60.1})
    assert lm.shot_queue.qsize() == 2


def test_driver_arms_pulls_and_emits_shot():
    # Full driver path: handshake arms the device, a seq=1 push triggers the
    # pull of sub-packets 2..6, and on_shot receives the merged decode.
    async def scenario():
        client = _FakeSc4Client()
        emitted = []
        driver = Sc4ProDriver(
            client, log=None,
            on_shot=lambda idx, fields: emitted.append((idx, fields)))
        driver.bind(asyncio.get_running_loop())
        # Wire the fake's notify callback (the real client does this in
        # _run_session) so acks and shot packets reach the driver.
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()
        # Handshake command sequence: Sync, DS2, DS1, Eq, DS2, DS2, DS1, SR, SR.
        cmds = [p[1] for p in client.written]
        assert cmds == [sc4.CMD_SYNC, sc4.CMD_DS2, sc4.CMD_DS1, sc4.CMD_EQ,
                        sc4.CMD_DS2, sc4.CMD_DS2, sc4.CMD_DS1,
                        sc4.CMD_SHOT_READY, sc4.CMD_SHOT_READY]
        # Ball hit: the device pushes seq=1 for index 0.
        client._push(client.shot_packets[1])
        for _ in range(300):
            if emitted:
                break
            await asyncio.sleep(0.01)
        assert emitted, "on_shot did not fire after the pull"
        idx, fields = emitted[0]
        assert idx == 0
        assert fields["club"] == 3
        assert fields["ball_speed"] == pytest.approx(59.589, rel=1e-3)
        assert fields["carry"] == pytest.approx(191.64, rel=1e-3)
        # Re-arm (ShotReady) was sent after the shot completed.
        assert sc4.CMD_SHOT_READY in [p[1] for p in client.written]

    asyncio.run(scenario())


def test_driver_ignores_garbage_without_emitting():
    # A malformed/non-shot notification must not crash the driver or emit.
    async def scenario():
        client = _FakeSc4Client()
        emitted = []
        driver = Sc4ProDriver(
            client, log=None,
            on_shot=lambda idx, fields: emitted.append((idx, fields)))
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()
        client._push(b"\x00" * 20)                   # wrong magic byte
        client._push(_shot_packet(0, 9, bytes(13)))  # seq=9 -> parse_shot None
        for _ in range(50):
            await asyncio.sleep(0.01)
        assert emitted == []

    asyncio.run(scenario())


def test_connected_property_tracks_fake_client():
    fake = _FakeClient()
    lm = VoiceCaddieLM(client_factory=lambda addr, **kw: fake)
    # Ruling: the brief never attached the client to lm, so `connected`
    # (self._client and self._client.is_connected) could never turn True.
    # Attach the fake to exercise the property.
    assert lm.connected is False            # no client attached yet
    lm._client = fake
    assert lm.connected is False            # fake.is_connected starts False
    fake.is_connected = True
    assert lm.connected is True


def test_select_device_prefers_sc4pro_strongest_rssi():
    # PURE filtering (matches_device + strongest rssi, None rssi last) — no
    # async, no BLE, deterministic.
    from lm_probe import ScannedDevice
    lm = VoiceCaddieLM()
    devices = [
        ScannedDevice(address="aa:bb:cc:dd:ee:01", name="MyPhone", rssi=-60,
                      service_uuids=[], manufacturer_data={}, tx_power=None),
        ScannedDevice(address="e0:53:70:5e:20:e6", name="SC4PRO 2486", rssi=-40,
                      service_uuids=[], manufacturer_data={}, tx_power=None),
        ScannedDevice(address="e0:53:70:5e:20:e7", name="SC4PRO 1234", rssi=-70,
                      service_uuids=[], manufacturer_data={}, tx_power=None),
    ]
    dev = lm._select_device(devices)
    assert dev is not None and dev.address == "e0:53:70:5e:20:e6"


def test_select_device_returns_none_when_no_match():
    from lm_probe import ScannedDevice
    lm = VoiceCaddieLM()
    devices = [ScannedDevice(address="aa:bb", name="Phone", rssi=-50,
                             service_uuids=[], manufacturer_data={}, tx_power=None)]
    assert lm._select_device(devices) is None


def test_is_held_error_detects_busy():
    # Review Focus #3: a connect that fails because another central holds the
    # device must be recognized so the client logs the phone-app hint and
    # retries instead of crashing.
    lm = VoiceCaddieLM()
    assert lm._is_held_error(RuntimeError("device is already connected")) is True
    assert lm._is_held_error(RuntimeError("busy")) is True
    assert lm._is_held_error(RuntimeError("connection failed")) is False


def test_start_spawn_and_stop_joins_thread(monkeypatch):
    # start() spawns the daemon thread; stop() interrupts its idle/reconnect
    # wait and joins. scan_devices is monkeypatched to return [] instantly so
    # no real BLE scan runs and the client just idles until stopped.
    import voicecaddie_lm

    async def fast_scan(timeout):
        return []

    monkeypatch.setattr(voicecaddie_lm, "scan_devices", fast_scan)
    lm = VoiceCaddieLM(scan_timeout=0.1,
                       client_factory=lambda addr, **kw: _FakeClient())
    lm.start()
    t = lm._thread
    assert t is not None and t.daemon
    lm.stop()
    assert not t.is_alive()


def test_set_club_sends_ds1_with_new_club():
    # set_club marshals onto the loop and pushes the same club-only
    # DeviceSetting1 the handshake sends; the device then reports the club in
    # seq=1 metadata.
    async def scenario():
        client = _FakeSc4Client()
        driver = Sc4ProDriver(client, club=sc4.ClubType.W5)
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()
        driver.set_club(sc4.ClubType.W1)
        for _ in range(300):
            if any(p[1] == sc4.CMD_DS1 and p[15] == int(sc4.ClubType.W1)
                   for p in client.written):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("set_club did not push the new club")
        assert driver._club == int(sc4.ClubType.W1)

    asyncio.run(scenario())


def test_set_club_rearms_with_shot_ready_after_ds1():
    # The reference client re-arms after every club change: SetClubAsync sends
    # DeviceSetting1(club) then ShotReady, and the SC4 Pro only detects shots
    # while armed. Without the re-arm, a club change -- including the one
    # _run_session applies right after the handshake -- leaves the device
    # disarmed, so it recognizes no shots at all.
    async def scenario():
        client = _FakeSc4Client()
        driver = Sc4ProDriver(client, club=sc4.ClubType.W5)
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()
        mark = len(client.written)          # commands already sent by handshake
        driver.set_club(sc4.ClubType.W1)
        # Wait for the club change to land, then require the ShotReady re-arm.
        for _ in range(300):
            tail = [p[1] for p in client.written[mark:]]
            if sc4.CMD_DS1 in tail and sc4.CMD_SHOT_READY in tail:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("set_club did not re-arm with ShotReady")
        tail = [p[1] for p in client.written[mark:]]
        # The club change must be exactly DS1(club) followed by the re-arm.
        assert tail == [sc4.CMD_DS1, sc4.CMD_SHOT_READY], tail

    asyncio.run(scenario())


def test_set_club_write_failure_is_logged_not_raised():
    # A dropped write must not raise out of the fire-and-forget scheduled
    # coroutine; the failure is logged (wire-level by _send, club-level here).
    async def scenario():
        client = _FakeSc4Client()
        events = []

        class _Log:
            def write(self, event, **fields):
                events.append((event, fields))

        driver = Sc4ProDriver(client, log=_Log(), club=sc4.ClubType.W5)
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()

        async def fail_write(char, packet, response=False):
            raise RuntimeError("ble write failed")

        client.write_gatt_char = fail_write
        driver.set_club(sc4.ClubType.W1)
        for _ in range(300):
            if any(event == "sc4_club_update_failed" for event, _fields in events):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("write failure was not logged")
        assert driver._club == int(sc4.ClubType.W1)

    asyncio.run(scenario())


def test_club_defaults_to_driver():
    lm = VoiceCaddieLM()
    assert lm.club == int(sc4.ClubType.W1)


def test_club_param_overrides_default():
    lm = VoiceCaddieLM(club=sc4.ClubType.PW)
    assert lm.club == int(sc4.ClubType.PW)


def test_set_club_without_session_updates_choice_only():
    # No armed session: the choice is stored, nothing is pushed, no crash.
    lm = VoiceCaddieLM()
    lm.set_club(sc4.ClubType.I7)
    assert lm.club == int(sc4.ClubType.I7)
    assert lm._driver is None


def test_set_club_choice_applies_at_next_connect():
    # The design's claim: a choice made while disconnected is carried into
    # the next session's handshake (the driver is built with club=self._club).
    async def scenario():
        client = _FakeSc4Client()
        lm = VoiceCaddieLM()
        lm.set_club(sc4.ClubType.I7)
        lm._stop.set()                 # the poll loop exits immediately
        await lm._run_session(client)
        await asyncio.sleep(0.05)      # let the post-arm re-apply coroutine run
        ds1 = [p for p in client.written if p[1] == sc4.CMD_DS1]
        assert ds1, "handshake did not send DeviceSetting1"
        assert ds1[0][15] == int(sc4.ClubType.I7)

    asyncio.run(scenario())


def test_club_chosen_during_handshake_is_reapplied(monkeypatch):
    # Builder refinement: a selection made while the driver ref is not yet
    # published (handshake window) must not be lost — _run_session re-applies
    # the stored club after arming.
    async def scenario():
        client = _FakeSc4Client()
        lm = VoiceCaddieLM()
        original_start = Sc4ProDriver.start

        async def start_then_switch(driver, *args, **kwargs):
            lm.set_club(sc4.ClubType.PW)   # user picks during the handshake
            return await original_start(driver, *args, **kwargs)

        monkeypatch.setattr(Sc4ProDriver, "start", start_then_switch)
        lm._stop.set()
        await lm._run_session(client)
        await asyncio.sleep(0.05)
        club_bytes = [p[15] for p in client.written if p[1] == sc4.CMD_DS1]
        assert int(sc4.ClubType.PW) in club_bytes, \
            "handshake-window choice was not re-applied after arming"

    asyncio.run(scenario())


def test_set_club_forwards_to_published_driver_during_session():
    # The headline mid-session flow: with a session armed (driver published),
    # lm.set_club must forward to driver.set_club so the choice reaches the
    # device. No other club test exercises this branch — they cover storage
    # only (no session), connect-time carry, and post-arm re-apply.
    async def scenario():
        client = _FakeSc4Client()
        lm = VoiceCaddieLM()
        lm._stop.clear()                 # keep the poll loop alive
        task = asyncio.create_task(lm._run_session(client))
        for _ in range(300):             # wait for the post-arm driver publish
            if lm._driver is not None:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("driver was never published")
        lm.set_club(sc4.ClubType.PW)     # user picks mid-session
        for _ in range(300):             # let the forwarded write land
            if any(p[1] == sc4.CMD_DS1 and p[15] == int(sc4.ClubType.PW)
                   for p in client.written):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("mid-session set_club never reached the device")
        lm._stop.set()
        await task

    asyncio.run(scenario())