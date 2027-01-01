"""VoiceCaddie SC4 Pro launch-monitor client.

This module turns BLE traffic from the SC4 Pro into typed shot events. The
BLE lifecycle client (``VoiceCaddieLM``) scans -> connects -> subscribes, then
drives the device's active command protocol through the shared ``Sc4ProDriver``
(handshake + ShotReady arming, per-shot pull of sub-packets 2..6, re-arm). Each
complete shot arrives via the driver's on_shot callback and is published on
``shot_queue`` as a ``ShotInfo`` for the analyzer to drain.

The pure core (``ShotInfo``, ``ShotDeduper``) is independent of the wire
format; the driver + ``sc4pro_protocol`` own the decode.
"""
import asyncio
import os
import queue
import threading
import time
from dataclasses import dataclass

from lm_probe import JsonlLog, matches_device, scan_devices, ScannedDevice
from sc4pro_driver import Sc4ProDriver
import sc4pro_protocol as sc4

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

    The driver (``Sc4ProDriver``) owns the wire protocol: it arms the device,
    pulls each shot's sub-packets, and emits a complete shot through
    ``_on_driver_shot``, which builds a ``ShotInfo`` and queues it.
    """

    def __init__(self, scan_timeout=8.0, connect_timeout=10.0, poll_interval=0.5,
                 address=None, client_factory=None, club=None):
        self.scan_timeout = scan_timeout
        self.connect_timeout = connect_timeout
        self.poll_interval = poll_interval
        self.address = address
        self.shot_queue = queue.Queue()
        self._deduper = ShotDeduper()
        self.hints = []
        self._stop = threading.Event()
        self._thread = None
        self._client = None
        self._driver = None
        self._log = None
        self._client_factory = client_factory or self._default_client_factory
        # Club selection defaults to the driver (W1). The analyzer's menu
        # overrides it mid-session via set_club; a choice made while
        # disconnected is carried into the next session's handshake because
        # the driver is constructed with club=self._club.
        self._club = int(club) if club is not None else int(sc4.ClubType.W1)

    @staticmethod
    def _default_client_factory(addr, timeout):
        # Deferred here so the pure core (and unit tests) never touch bleak at
        # import time; only a real connect constructs a BleakClient.
        return BleakClient(addr, timeout=timeout)

    @property
    def connected(self):
        return bool(self._client and self._client.is_connected)

    @property
    def club(self):
        """Selected club byte (the analyzer's status overlay reads this)."""
        return self._club

    def set_club(self, club):
        """Select a club; called from the analyzer's main thread (tkinter).

        The choice is stored immediately. When a session is armed, the new
        club is pushed to the device through the driver (thread-safe). When
        no session is armed, the choice applies at the next connect: the
        driver is constructed with club=self._club.
        """
        self._club = int(club)
        driver = self._driver
        if driver is not None:
            driver.set_club(self._club)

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

    # ---- shot emission (from the driver) ----

    def _on_driver_shot(self, index, fields):
        """Turn one complete decoded shot into a queued ShotInfo.

        Called by the driver (on the client's event-loop thread) after it has
        pulled sub-packets 2..6 and merged in the seq=1 metadata. The SC4 Pro
        pushes only on a ball-struck detection (the protocol carries no
        practice/air-swing flag), so ball_hit is True for every report; the
        shot index is the dedup key.
        """
        shot = ShotInfo(ball_hit=True, arrival=time.monotonic(),
                        metrics=fields, shot_id=str(index))
        if self._deduper.should_accept(shot):
            self.shot_queue.put(shot)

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

    def _get_log(self):
        """Lazily open the diagnostic JSONL log for this client's SC4 Pro wire
        traffic, reused across reconnects.

        The driver logs every command, ack, and shot sub-packet here so a test
        session can be inspected offline afterwards (file-based diagnostics,
        per the user's request -- not the console). One timestamped file per
        client run under runs/ (created on demand)."""
        if self._log is None:
            os.makedirs("runs", exist_ok=True)
            path = f"runs/lm_session_{time.strftime('%Y%m%d_%H%M%S')}.jsonl"
            self._log = JsonlLog(path)
            self._log.write("lm_session_start", club=self._club)
        return self._log

    async def _run_session(self, client):
        """One connection lifetime: subscribe to the device's notify
        characteristics, run the SC4 Pro handshake (arming), and route
        notifications through the driver until disconnect or stop.

        The driver pulls sub-packets 2..6 and re-arms after each shot, emitting
        complete shots via _on_driver_shot. Disconnects in the finally block so
        the client cleans up when the loop exits.
        """
        self._client = client
        driver = Sc4ProDriver(client, log=self._get_log(),
                              on_shot=self._on_driver_shot, club=self._club)
        driver.bind(asyncio.get_running_loop())
        try:
            for service in client.services:
                for char in service.characteristics:
                    props = {str(p).lower() for p in char.properties}
                    if props & {"notify", "indicate"}:
                        await client.start_notify(char, driver.on_notify)
            # Arm the device (handshake + ShotReady). Raises if no writable TX
            # characteristic exists; _async_main catches it and reconnects.
            await driver.start()
            # Publish the driver, then re-apply the stored club: a selection
            # made during the connect/handshake window (while _driver was
            # still None) never reached the driver, and the handshake sent the
            # construction-time club. One extra club-only DS1 keeps the device
            # in sync.
            self._driver = driver
            driver.set_club(self._club)
            print("[lm] SC4 Pro armed (handshake + ShotReady done).")
            while client.is_connected and not self._stop.is_set():
                await asyncio.sleep(self.poll_interval)
        finally:
            self._driver = None
            if client.is_connected:
                try:
                    await client.disconnect()
                except Exception:
                    pass

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            # _run_session's finally disconnects the client as the loop unwinds;
            # stop() only needs to signal and join.
            self._thread.join(timeout=3.0)
            if self._thread.is_alive():
                print("[lm] warning: client thread did not stop within 3s")