"""SC4 Pro active command-protocol driver (bleak-coupled BLE I/O).

Drives the SC4 Pro's proprietary command protocol against a connected bleak
client: the connect handshake + ShotReady arming, the per-shot pull of
sub-packets 2..6 via ShotDataRequest, and the post-shot re-arm. Each complete
shot is emitted through the optional ``on_shot(index, fields)`` callback (the
analyzer client turns that into a ShotInfo); the probe passes no callback and
logs decoded sub-packets to JSONL instead.

The wire format itself (packet framing, command builders, parsers) lives in
the pure, I/O-free ``sc4pro_protocol`` module; this driver is the shared
bleak+logging layer used by both ``lm_probe`` and ``voicecaddie_lm`` so the
two can never drift.
"""
import asyncio
import time

import sc4pro_protocol as sc4


class _NullLog:
    """No-op log sink so the driver runs without a JSONL log (analyzer client)."""
    def write(self, *args, **kwargs):
        pass


class Sc4ProDriver:
    """Drive the SC4 Pro's active command protocol over a connected client.

    The device will not emit shot data until the host handshakes + arms it
    with ShotReady, and it pushes only the seq=1 sub-packet on a ball hit;
    the rest (seq 2..6) must be pulled with ShotDataRequest, after which the
    device must be re-armed for the next shot. See sc4pro_protocol for the
    wire format and the exact handshake ordering.

    Inbound notifications are routed here from enumerate_and_subscribe's
    on_notify (active mode only). bleak may invoke that callback from a
    non-loop thread, so every asyncio state change is marshalled through
    loop.call_soon_threadsafe -- futures are only ever touched from the loop.
    """

    def __init__(self, client, log=None, on_shot=None, club=None, *,
                 ack_timeout=5.0, shot_timeout=2.0):
        self._client = client
        # log=None -> no-op sink: the analyzer client drives shots through the
        # on_shot callback and does not need a JSONL log.
        self._log = log if log is not None else _NullLog()
        self._on_shot = on_shot
        # Default club mirrors the reference client (Shinobi.Sc4Pro W5). The
        # per-shot metadata (seq=1) carries the club actually used, so this
        # is just a handshake default.
        self._club = int(club) if club is not None else int(sc4.ClubType.W5)
        self._ack_timeout = ack_timeout
        self._shot_timeout = shot_timeout
        self._tx = None            # writable characteristic (host -> device)
        self._use_response = True  # does the TX char support write-with-response
        self._pending_acks = {}    # cmd byte -> Future[bytes]
        self._pull_future = None   # Future[(seq, payload)] while pulling a shot
        self._loop = None

    # ── setup ──────────────────────────────────────────────────────────────

    def find_tx_char(self):
        """Return the characteristic the device accepts commands on, or None.

        Prefers the documented TX characteristic; falls back to any writable
        characteristic inside the SC4 service in case firmware varies."""
        for service in self._client.services:
            for char in service.characteristics:
                if str(char.uuid).lower() == sc4.TX_UUID.lower():
                    return char
        for service in self._client.services:
            if str(service.uuid).lower() == sc4.SERVICE_UUID.lower():
                for char in service.characteristics:
                    props = {str(p).lower() for p in char.properties}
                    if props & {"write", "write-no-response"}:
                        return char
        return None

    def bind(self, loop):
        self._loop = loop

    def set_club(self, club):
        """Switch the club setting mid-session; safe from any thread.

        The analyzer's tkinter menu callback runs on the main thread while
        the BLE session runs on the client's asyncio loop, so the
        DeviceSetting1 write is scheduled onto the bound loop with
        run_coroutine_threadsafe. Best-effort: a failed write is logged and
        swallowed (mirroring _send's tolerance of dropped writes); the new
        club also applies to the next handshake via self._club.

        Precondition: bind() has been called. VoiceCaddieLM binds before
        start() and only publishes the driver after start().
        """
        self._club = int(club)
        asyncio.run_coroutine_threadsafe(self._apply_club(), self._loop)

    async def _apply_club(self):
        """Push the current club to the device, then re-arm; on the event loop.

        The SC4 Pro only detects shots while armed, and a DeviceSetting1 club
        write leaves it disarmed -- the reference client's SetClubAsync sends
        DS1(club) followed by ShotReady for exactly this reason. Without the
        re-arm the device would ignore every subsequent swing (this is why a
        club pick, including the one _run_session applies right after the
        handshake, used to leave the monitor detecting nothing).

        _send already logs the wire-level failure (sc4_cmd_tx_failed) and
        re-raises; this wrapper logs the club-update failure and swallows it
        so the fire-and-forget scheduled future never holds an exception.
        """
        try:
            await self._send(sc4.CMD_DS1,
                             sc4.device_setting1(sc4.DS1_CLUB, club=self._club))
            await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        except Exception as exc:
            self._log.write("sc4_club_update_failed", error=str(exc))

    async def start(self):
        """Locate the TX characteristic, then run the handshake (arming)."""
        self._tx = self.find_tx_char()
        if self._tx is None:
            raise RuntimeError("SC4 Pro: no writable TX characteristic found")
        # write-with-response only if the characteristic advertises it;
        # otherwise the device accepts write-no-response.
        self._use_response = "write" in {str(p).lower()
                                         for p in self._tx.properties}
        await self._handshake()

    # ── inbound routing (from the BLE notify callback) ──────────────────────

    def on_notify(self, char, data):
        """Route an inbound packet. Only the RX characteristic carries the
        command acks + shot sub-packets; everything else is ignored here
        (the probe already logs it)."""
        if str(char.uuid).lower() != sc4.RX_UUID.lower():
            return
        self._loop.call_soon_threadsafe(self._dispatch, bytes(data))

    def _dispatch(self, data: bytes):
        """Route one inbound packet. Always runs on the event loop thread."""
        shot = sc4.parse_shot(data)
        if shot is not None:
            index, seq, payload = shot
            if seq == 1:
                # First sub-packet of a fresh shot: pull the rest + re-arm.
                # Pass the seq=1 payload so its metadata (club/loft/timestamp)
                # joins the merged fields emitted to on_shot.
                asyncio.create_task(self._handle_shot(index, payload))
            elif (self._pull_future is not None
                    and not self._pull_future.done()):
                self._pull_future.set_result((seq, payload))
            else:
                self._log.write("sc4_shot_unsolicited", index=index, seq=seq)
            return
        # Not a shot packet: an ack for a command we sent (byte[1] == cmd).
        fut = self._pending_acks.get(data[1])
        if fut is not None and not fut.done():
            fut.set_result(data)

    # ── outbound ────────────────────────────────────────────────────────────

    async def _write(self, packet: bytes):
        await self._client.write_gatt_char(self._tx, packet,
                                           response=self._use_response)

    async def _send(self, cmd: int, packet: bytes):
        """Send a config command and await the device ack (matched by cmd).

        Returns the ack packet, or None on timeout -- a single dropped write
        must not abort the whole handshake, so timeouts are tolerated."""
        fut = self._loop.create_future()
        self._pending_acks[cmd] = fut
        self._log.write("sc4_cmd_tx", cmd=cmd, hex=packet.hex())
        try:
            await self._write(packet)
        except Exception as exc:
            self._pending_acks.pop(cmd, None)
            self._log.write("sc4_cmd_tx_failed", cmd=cmd, error=str(exc))
            raise
        try:
            ack = await asyncio.wait_for(fut, self._ack_timeout)
            self._log.write("sc4_cmd_ack", cmd=cmd, hex=bytes(ack).hex())
            return ack
        except asyncio.TimeoutError:
            self._log.write("sc4_cmd_ack_timeout", cmd=cmd)
            return None
        finally:
            self._pending_acks.pop(cmd, None)

    async def _handshake(self):
        """Sync -> DS2 -> DS1 -> Eq -> DS2(active) -> DS2(idle) -> DS1(club)
        -> ShotReady x2. Mirrors Shinobi.Sc4Pro ConnectAsync ordering."""
        now = time.localtime()
        await self._send(sc4.CMD_SYNC, sc4.sync_packet(
            now.tm_year, now.tm_mon, now.tm_mday,
            now.tm_hour, now.tm_min, now.tm_sec))
        ds2_all = (sc4.DS2_LANGUAGE | sc4.DS2_VOLUME
                   | sc4.DS2_APP_INDEX | sc4.DS2_APP_INDEX_ONOFF)
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_IDLE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS1, sc4.device_setting1(
            sc4.DS1_MODE | sc4.DS1_UNIT | sc4.DS1_CLUB | sc4.DS1_CARRY_TOTAL,
            mode=sc4.MODE_NORMAL, club=self._club))
        await self._send(sc4.CMD_EQ, sc4.eq_setting_packet())
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_ACTIVE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS2, sc4.device_setting2(
            ds2_all, volume=3, app_index=sc4.APP_INDEX_IDLE,
            app_index_onoff=1))
        await self._send(sc4.CMD_DS1, sc4.device_setting1(
            sc4.DS1_CLUB, club=self._club))
        await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        self._log.write("sc4_armed", club=self._club)

    async def _handle_shot(self, index: int, seq1_payload=None):
        """Pull sub-packets 2..6 for one shot, emit them decoded, re-arm."""
        self._log.write("sc4_shot_seq1", index=index)
        # Merge every sub-packet's decoded fields (seq=1 metadata + seq 2..6)
        # so the on_shot callback receives one flat dict for the whole shot.
        merged = {}
        if seq1_payload is not None:
            try:
                merged.update(sc4.decode_shot(1, seq1_payload))
            except Exception:
                pass  # metadata is best-effort; the flight numbers matter more
        subpackets = []
        for req_seq in range(1, 7):
            # ShotDataRequest(N) makes the device send sub-packet N+1; the
            # request for N=6 is a no-op terminator with no response.
            self._pull_future = (self._loop.create_future()
                                 if req_seq < 6 else None)
            self._log.write("sc4_shot_request", index=index, seq=req_seq)
            try:
                await self._write(sc4.shot_data_request(index, req_seq))
            except Exception as exc:
                self._log.write("sc4_shot_request_failed", index=index,
                                seq=req_seq, error=str(exc))
                break
            if self._pull_future is None:
                continue  # terminator: nothing to await
            try:
                seq, payload = await asyncio.wait_for(
                    self._pull_future, self._shot_timeout)
            except asyncio.TimeoutError:
                self._log.write("sc4_shot_pull_timeout", index=index,
                                seq=req_seq)
                break
            self._pull_future = None
            subpackets.append(seq)
            try:
                fields = sc4.decode_shot(seq, payload)
            except Exception as exc:  # defensive: a malformed payload
                fields = {"decode_error": str(exc)}
            self._log.write("sc4_shot_subpacket", index=index, seq=seq,
                            **fields)
            merged.update(fields)
        # Emit the complete shot BEFORE re-arming: the shot trigger must not
        # wait on the re-arm ack (the device arms on receipt; the ack merely
        # confirms). on_shot lets the analyzer client enqueue a ShotInfo.
        if self._on_shot is not None:
            try:
                self._on_shot(index, merged)
            except Exception as exc:
                self._log.write("sc4_shot_callback_error", index=index,
                                error=str(exc))
        # The device disarms after each shot; re-arm for the next one.
        try:
            await self._send(sc4.CMD_SHOT_READY, sc4.shot_ready_packet())
        except Exception as exc:
            self._log.write("sc4_rearm_failed", error=str(exc))
        self._log.write("sc4_shot_complete", index=index,
                        subpackets=subpackets)
