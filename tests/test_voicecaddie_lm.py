# tests/test_voicecaddie_lm.py
import queue
import threading
import time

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


def _decode_to_shot(char_uuid, payload):
    return ShotInfo(ball_hit=True, arrival=0.0, metrics={"ball_speed": 142.0},
                    shot_id="X")


def test_handle_packet_decodes_and_queues():
    # decode_fn is injected; _handle_packet must call it, dedup, and queue.
    lm = VoiceCaddieLM(decode_fn=_decode_to_shot)
    lm._handle_packet("0000fffe", b"\x01\x02")
    assert lm.shot_queue.qsize() == 1
    shot = lm.shot_queue.get()
    assert shot.ball_hit is True
    assert shot.metrics["ball_speed"] == 142.0


def test_handle_packet_decode_none_does_not_queue():
    lm = VoiceCaddieLM(decode_fn=lambda char_uuid, payload: None)
    lm._handle_packet("0000fffe", b"\x00\x01")
    assert lm.shot_queue.qsize() == 0


def test_connected_property_tracks_fake_client():
    fake = _FakeClient()
    lm = VoiceCaddieLM(decode_fn=_decode_to_shot,
                       client_factory=lambda addr, **kw: fake)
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