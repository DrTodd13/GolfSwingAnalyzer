"""VoiceCaddie SC4 Pro launch-monitor client.

This module turns BLE traffic from the SC4 Pro into typed shot events. The
pure core (``ShotInfo``, ``ShotDeduper``) lands first; the BLE lifecycle client
(``VoiceCaddieLM``) is Task 2; shot decoding (``_decode_shot``) is a Task 7
stub until the garage probe reveals the packet layout.

The client architecture (thread + queue + detection-seam integration) is
stable regardless of the unknown packet layout, so the pure parts are built
and tested before the decode is known.
"""
import asyncio
import queue
import threading
from dataclasses import dataclass

from lm_probe import matches_device, scan_devices, ScannedDevice

try:
    from bleak import BleakClient
except ImportError:  # bleak is a hard dep; keep import safe if absent
    BleakClient = None


@dataclass(frozen=True)
class ShotInfo:
    """One decoded ball-hit report from the launch monitor.

    ``ball_hit`` gates the clip trigger: only ball-struck shots emit (spec
    decision #2). ``arrival`` is monotonic seconds stamped at decode time and
    lets ``ShotDeduper`` collapse notification bursts. ``metrics`` carries
    every decoded key/value pair — logged additively to the JSONL and overlaid
    on the saved clip (spec decision #4). ``shot_id`` is optional; firmware may
    not carry one, so dedup falls back to the arrival window.
    """

    ball_hit: bool
    arrival: float
    metrics: dict
    shot_id: str | None = None
    confidence: float = 1.0


class ShotDeduper:
    """Collapse repeated notifications for one physical shot into one trigger.

    The SC4 Pro commonly pushes several characteristic updates per event, so a
    single swing can arrive as multiple packets; non-shot changes (battery,
    connection state) also notify. ``should_accept`` rejects a shot when a
    previously accepted shot exists and the new packet is either the same shot
    ID or has no ID (arrival-window fallback) and lands within ``window_sec``.

    The ID-vs-arrival-window mechanism is finalized in Task 7, once the decode
    confirms whether the firmware carries a shot ID; keep this signature stable
    so the seam (Task 4) does not have to change.
    """

    def __init__(self, window_sec: float = 1.5):
        self.window_sec = window_sec
        self._last: ShotInfo | None = None

    def should_accept(self, shot: ShotInfo) -> bool:
        last = self._last
        if (
            last is not None
            and (shot.shot_id == last.shot_id or shot.shot_id is None)
            and shot.arrival - last.arrival < self.window_sec
        ):
            return False
        self._last = shot
        return True


class VoiceCaddieLM:
    """BLE lifecycle client for the SC4 Pro launch monitor.

    Runs the scan -> connect -> subscribe/poll loop on a daemon thread and
    publishes decoded shots on ``shot_queue`` (drained by the analyzer in Task
    4). Every wait is stop-aware so ``stop()`` can join promptly instead of
    blocking on a long backoff or poll interval.

    The architecture is independent of the unknown shot-packet layout:
    ``_decode_shot`` is an interface stub (Task 7 fills it in) and ``decode_fn``
    lets tests inject a decoder without any BLE.
    """

    def __init__(self, scan_timeout=8.0, connect_timeout=10.0, poll_interval=0.5,
                 address=None, decode_fn=None, client_factory=None):
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.poll_interval = poll_interval
        self.address = address
        self._decode_fn = decode_fn
        self.shot_queue = queue.Queue()
        self._deduper = ShotDeduper()
        self.hints = []
        self._stop = threading.Event()
        self._thread = None
        self._client = None
        self._client_factory = client_factory or self._default_client_factory

    @staticmethod
    def _default_client_factory(addr, timeout):
        # Deferred here so the pure core (and unit tests) never touch bleak at
        # import time; only a real connect constructs a BleakClient.
        return BleakClient(addr, timeout=timeout)

    @property
    def connected(self):
        return bool(self._client and self._client.is_connected)

    # ---- pure helpers: no async, no BLE, directly unit-testable ----

    def _select_device(self, devices):
        """Keep SC4 Pro-like devices and return the strongest signal.

        A None RSSI sorts last (-999) so an unknown-signal device is only picked
        when nothing better is present.
        """
        matches = [d for d in devices if matches_device(d.name, d.service_uuids)]
        if not matches:
            return None
        return max(matches, key=lambda d: d.rssi if d.rssi is not None else -999)

    def _is_held_error(self, exc):
        """True when the failure means another central (e.g. the phone app) is
        holding the device, so we surface the hint and retry rather than crash."""
        text = str(exc).lower()
        return any(k in text for k in ("already connected", "busy", "held"))

    def _note_hint(self, hint):
        self.hints.append(hint)
        print(f"[lm] hint: {hint}")

    # ---- packet handling ----

    def _handle_packet(self, char_uuid, payload):
        """Decode one GATT value, dedup, and queue on an accepted shot.

        A decode error is logged and swallowed: one malformed characteristic
        must not kill the client thread.
        """
        decode = self._decode_fn or self._decode_shot
        try:
            shot = decode(char_uuid, payload)
        except Exception as exc:
            print(f"[lm] decode error on {char_uuid}: {exc}")
            return
        if shot is not None and self._deduper.should_accept(shot):
            self.shot_queue.put(shot)

    def _decode_shot(self, char_uuid, payload):
        """Interface only: the default decode returns None. Task 7 replaces this
        with the real SC4 Pro packet decode."""
        return None

    # ---- lifecycle ----

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        asyncio.run(self._async_main())

    async def _async_main(self):
        backoff = 1.0
        while not self._stop.is_set():
            addr = self.address
            if addr is None:
                try:
                    devices = await scan_devices(self.scan_timeout)
                except Exception as exc:
                    print(f"[lm] scan failed: {exc}")
                    devices = []
                dev = self._select_device(devices)
                addr = dev.address if dev else None
            if addr is None:
                await self._idle_wait(backoff)
                continue
            try:
                client = self._client_factory(addr, timeout=self.connect_timeout)
                await client.connect()
                await self._run_session(client)
            except Exception as exc:
                if self._is_held_error(exc):
                    self._note_hint(
                        "held by another central - close the Voice Caddie S app "
                        "on your phone"
                    )
                print(f"[lm] session error: {exc}")
            finally:
                self._client = None
            if self._stop.is_set():
                break
            await self._idle_wait(backoff)
            backoff = min(backoff * 2, 16.0)

    async def _idle_wait(self, backoff):
        """Sleep up to ``backoff`` in 0.1s slices, bailing out early when stop()
        is called, so shutdown never waits out a long backoff."""
        waited = 0.0
        while waited < backoff and not self._stop.is_set():
            await asyncio.sleep(0.1)
            waited += 0.1

    async def _run_session(self, client):
        """One connection lifetime: subscribe to every pushable characteristic,
        poll readable ones, and route changed values through _handle_packet.

        Disconnects in the finally block so the client cleans up when the loop
        exits on stop() or a dropped connection.
        """
        self._client = client
        readables = {}
        try:
            for service in client.services:
                for char in service.characteristics:
                    props = set(char.properties)
                    if "notify" in props or "indicate" in props:
                        await client.start_notify(char, self._on_notify)
                    elif "read" in props:
                        readables[str(char.uuid)] = None
            while client.is_connected and not self._stop.is_set():
                for service in client.services:
                    for char in service.characteristics:
                        uid = str(char.uuid)
                        if uid in readables:
                            try:
                                value = bytes(await client.read_gatt_char(char))
                            except Exception:
                                continue
                            if readables[uid] != value:
                                readables[uid] = value
                                self._handle_packet(uid, value)
                await asyncio.sleep(self.poll_interval)
        finally:
            if client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    def _on_notify(self, char, data):
        # bleak invokes notification callbacks as cb(char, data); data is bytes.
        self._handle_packet(str(char.uuid), bytes(data))

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            # _run_session's finally disconnects the client as the loop unwinds;
            # stop() only needs to signal and join.
            self._thread.join(timeout=3.0)
            if self._thread.is_alive():
                print("[lm] warning: client thread did not stop within 3s")