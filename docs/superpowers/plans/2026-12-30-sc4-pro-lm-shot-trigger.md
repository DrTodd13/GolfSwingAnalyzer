# SC4 Pro Launch-Monitor Shot Trigger — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make the VoiceCaddie SC4 Pro the sole shot trigger: when a ball-struck
LM shot arrives over BLE, save one swing clip from the pre-swing ring buffer —
with every packet metric logged to JSONL and overlaid on the clip.

**Architecture:** A `VoiceCaddieLM` client runs bleak in a daemon thread (its
own asyncio loop), pushes decoded `ShotInfo` events onto a `queue.Queue`, and
`GolfSwingAnalyzer.process_frame` drains that queue each iteration, synthesizing
a `SwingEvent` through the existing `_begin_swing_recording` → post-roll →
`save_swing_video` path. Video motion detection is not run as a clip trigger in
LM mode. The client architecture (thread + queue + seam) is stable regardless of
the unknown packet layout; the concrete shot decode is a separate task gated on
real probe logs.

**Tech Stack:** Python 3.12, bleak >=3.0 (WinRT on Windows, BlueZ on Linux),
OpenCV, numpy, pytest.

**Spec:** `docs/superpowers/specs/2026-12-29-sc4-pro-launch-monitor-design.md`

## Global Constraints

- Python 3.12 venv in repo root. **No pip/ensurepip in the venv** — install with
  `uv pip install --python venv/bin/python <pkg>`. Run tests with
  `venv/bin/python -m pytest`.
- `bleak>=3.0` already in `requirements.txt`. bleak 3.x API:
  `read_gatt_char` (not `read_char`); `BleakScanner.discover(timeout=...,
  return_adv=True)`; `AdvertisementData` carries rssi/name/uuids (not on
  `BLEDevice`).
- Reuse `lm_probe.py` primitives, do not duplicate: `scan_devices`,
  `matches_device`, `ScannedDevice`, `format_value`, `NAME_RE`,
  `HINT_SERVICE_UUIDS`.
- Runs on the Windows garage laptop (`drtod@192.168.1.13`,
  `C:\Users\drtod\Documents\github\GolfSwingAnalyzer`) **and** Linux. Same code
  path; bleak picks the backend. Verify on Windows after syncing.
- `--lm` mode: the LM is the **sole** clip trigger; **no video fallback**; the
  program runs (cameras, buffer, display, heartbeats) but records nothing until
  an LM shot arrives. Video motion detection is not a clip trigger in LM mode.
- Ball-struck gating: clips fire only on ball-struck shots, if the protocol
  distinguishes them; otherwise fire on the monitor's shot report.
- Log **all** decoded metrics into the JSONL (additive `lm_metrics` dict) and
  draw them as a clip overlay (both required by the user).
- `config.py` is **not** synced to Windows (the laptop owns its copy). Edit it
  locally; `scripts/push_to_win.sh` syncs an explicit file list — add
  `voicecaddie_lm.py` to it.
- Tests live in `tests/` (not a package); pytest puts the repo root on
  `sys.path`; import root modules directly (`from voicecaddie_lm import ...`).
  No `conftest.py`/`pytest.ini`.
- Full suite must stay green: `venv/bin/python -m pytest -q` (was 61 passing
  before this feature).

## Review Focus

The five failure modes most likely to bite a user, with the test that pins each
to its owning task:

1. **Several BLE notifications fire for one physical shot** (a device commonly
   pushes updates per characteristic) → exactly one clip, not one per
   notification. *Pinned:* Task 1 (`test_dedup_*`) and Task 7 (decode dedup).
2. **A shot is drained while `save_swing_video` blocks the loop** (encode is
   ~1–2 s; the buffer only advances inside `process_frame`) → the stale-shot
   policy discards-with-log rather than saving a clip that missed the swing.
   *Pinned:* Task 4 (`test_stale_shot_discarded`).
3. **The monitor is held by another central** (phone/Voice Caddie S app open) →
   a clear hint plus background retry; no crash, no silent hang. *Pinned:*
   Task 2 (`test_is_held_error_detects_busy`).
4. **A malformed or empty shot packet** arrives → decode returns `None`; no
   clip, no crash, no poison on the next packet. *Pinned:* Task 7
   (`test_decode_malformed_returns_none`).
5. **The LM is absent at startup** → the program runs (cameras, buffer,
   display) and records nothing; no crash. *Pinned:* Task 4
   (`test_lm_mode_records_nothing_without_shots`).

## File Structure

- **Create `voicecaddie_lm.py`** — LM client: `ShotInfo`, `ShotDeduper`,
  `VoiceCaddieLM` (scan → connect → subscribe/poll → decode → emit on queue).
  One responsibility: turn BLE traffic into `ShotInfo` events.
- **Modify `golf_swing_analyzer.py`** — seam integration: `__init__(lm_client)`,
  `process_frame` LM drain, `_record_swing_event` refactor, stale-shot policy,
  client start/stop in `run`/`cleanup`, overlay in `save_swing_video`.
- **Modify `metrics_writer.py`** — `write_event` gains `source` + `lm_metrics`.
- **Modify `run_analyzer.py`** — `--lm` / `--lm-address` flags; construct client.
- **Modify `config.py`** — LM buffer-sizing comment (local-only, not synced).
- **Modify `scripts/push_to_win.sh`** — sync `voicecaddie_lm.py`.
- **Modify `README.md`** — LM feature section.
- **Create `tests/test_voicecaddie_lm.py`** — client unit tests.
- **Create `tests/test_lm_integration.py`** — seam/integration tests.
- **Modify `tests/test_metrics_writer.py`** — extend for `source`/`lm_metrics`.

---

### Task 1: `ShotInfo` + dedup (pure client core)

**Files:**
- Create: `voicecaddie_lm.py`
- Test: `tests/test_voicecaddie_lm.py`

**Interfaces:**
- Consumes: nothing (pure).
- Produces:
  - `ShotInfo` — frozen dataclass: `ball_hit: bool`, `arrival: float`
    (monotonic seconds, set at decode time), `metrics: dict`,
    `shot_id: str | None = None`, `confidence: float = 1.0`.
  - `ShotDeduper(window_sec=1.5)` with `should_accept(shot: ShotInfo) -> bool`.
  - Module constants reused from `lm_probe` (import, don't redefine):
    `from lm_probe import matches_device, scan_devices, ScannedDevice, format_value`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_voicecaddie_lm.py
from voicecaddie_lm import ShotInfo, ShotDeduper
import time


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
    s = _shot()
    try:
        s.ball_hit = False
        assert False, "ShotInfo must be frozen"
    except Exception:
        pass
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'voicecaddie_lm'`.

- [ ] **Step 3: Implement `ShotInfo` and `ShotDeduper` in `voicecaddie_lm.py`**

`ShotInfo` is a `@dataclass(frozen=True)` with the fields/defaults above.
`ShotDeduper` keeps `self._last` (the last accepted shot) and `self._t0`
(wall time at first accept, or store arrival). `should_accept` rejects when a
previous accepted shot exists and (`shot.shot_id == last.shot_id` or
`shot.shot_id is None`) and `shot.arrival - last.arrival < window_sec`;
otherwise it accepts and updates `self._last`. Rationale for the id-or-arrival
rule: the SC4 Pro may or may not carry a shot ID; until the decode (Task 7)
confirms, the arrival window is the safe collapse for notification bursts. The
concrete mechanism is finalized in Task 7 — keep this method's signature stable.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -v`
Expected: 5 PASS.

- [ ] **Step 5: Commit**

```bash
git add voicecaddie_lm.py tests/test_voicecaddie_lm.py
git commit -m "feat(lm): ShotInfo + ShotDeduper pure client core"
```

---

### Task 2: `VoiceCaddieLM` client lifecycle

**Files:**
- Modify: `voicecaddie_lm.py`
- Test: `tests/test_voicecaddie_lm.py`

**Interfaces:**
- Consumes: `ShotInfo`, `ShotDeduper` (Task 1); `lm_probe.scan_devices`,
  `matches_device`, `ScannedDevice`, `format_value`.
- Produces:
  - `VoiceCaddieLM(scan_timeout=8.0, connect_timeout=10.0, poll_interval=0.5,
    address=None, decode_fn=None, client_factory=None)`.
  - `.shot_queue: queue.Queue` — drained by the analyzer (Task 4).
  - `.start()` / `.stop()` / `.connected` (bool property).
  - `._select_device(devices) -> ScannedDevice | None` — PURE filtering
    (matches_device + strongest rssi); tests call it directly, no async/BLE.
  - `._is_held_error(exc) -> bool` — PURE; `.hints: list[str]` records hints.
  - `._handle_packet(char_uuid, payload: bytes)` — decodes via
    `self._decode_fn or self._decode_shot`, dedups, queues.
  - `._decode_shot(char_uuid, payload: bytes) -> ShotInfo | None` — default
    returns `None` (interface only); Task 7 implements the real decode.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_voicecaddie_lm.py (append)
import queue
import threading
from voicecaddie_lm import VoiceCaddieLM, ShotInfo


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
    assert lm.connected is False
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
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -v`
Expected: FAIL — `VoiceCaddieLM` / `_select_device` / `_handle_packet` not defined.

- [ ] **Step 3: Implement `VoiceCaddieLM` in `voicecaddie_lm.py`**

Approach (the signature and tests leave these choices; write the bodies):
- `__init__` stores `scan_timeout/connect_timeout/poll_interval/address`, sets
  `self._decode_fn = decode_fn`, `self.shot_queue = queue.Queue()`,
  `self._deduper = ShotDeduper()`, `self.hints = []`,
  `self._stop = threading.Event()`, `self._thread = None`, `self._client = None`,
  and `self._client_factory = client_factory` (default
  `lambda addr, timeout: BleakClient(addr, timeout=timeout)`).
- `_select_device(self, devices) -> ScannedDevice | None` is PURE (no async, no
  BLE): keep devices where `matches_device(d.name, d.service_uuids)`, return the
  strongest (`max(..., key=lambda d: d.rssi if d.rssi is not None else -999)`;
  None rssi sorts last) or `None`. Tests call this directly.
- `start()` sets `self._thread = threading.Thread(target=self._run, daemon=True)`
  and starts it; `_run` does `asyncio.run(self._async_main())`.
- `_async_main()` loops until `self._stop.is_set()`: if `address` is given use
  it, else `await scan_devices(self.scan_timeout)` → `self._select_device(...)`.
  With no device, `await self._idle_wait(backoff)` (stop-aware sleep: loop
  `await asyncio.sleep(0.1)` checking `_stop`, capped backoff e.g. 1→2→4→8→16 s)
  and continue. Otherwise connect via
  `self._client_factory(address, timeout=self.connect_timeout)`, run
  `_run_session`, and on drop/reconnect with the same stop-aware backoff. Wrap
  the body in try/except so a stray exception logs and retries instead of
  killing the thread.
- On a connect failure, `if self._is_held_error(exc):` call
  `self._note_hint("held by another central — close the Voice Caddie S app on
  your phone")` (appends to `self.hints`, prints). `_is_held_error(exc) -> bool`
  is PURE: True when `str(exc)` lower-cased contains "already connected",
  "busy", or "held"; else False.
- `_run_session(client)`: set `self._client = client`; iterate `client.services`
  → `await client.start_notify(char, cb)` for every `notify`/`indicate`
  characteristic (`cb` calls `self._handle_packet`); also poll readable
  characteristics every `poll_interval`, feeding changed values through
  `_handle_packet`. Return when `client.is_connected` goes false.
- `_handle_packet(char_uuid, payload)`: `shot = (self._decode_fn or
  self._decode_shot)(char_uuid, payload)` inside try/except (log, return on
  error); if `shot is not None and self._deduper.should_accept(shot)`,
  `self.shot_queue.put(shot)`.
- `_decode_shot(self, char_uuid, payload)` default: `return None` (interface
  only); Task 7 overrides it with the real decode.
- `stop()` sets `self._stop`, asks `self._client` to disconnect if connected,
  joins `self._thread` with timeout=3.0, prints a warning if it survives.
- `connected` returns `bool(self._client and self._client.is_connected)`.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -v`
Expected: all Task 1 + Task 2 tests PASS.

- [ ] **Step 5: Commit**

```bash
git add voicecaddie_lm.py tests/test_voicecaddie_lm.py
git commit -m "feat(lm): VoiceCaddieLM scan/connect/subscribe/queue lifecycle"
```

---

### Task 3: `metrics_writer` — `source` + `lm_metrics`

**Files:**
- Modify: `metrics_writer.py:49-57` (`write_event`)
- Modify: `tests/test_metrics_writer.py`

**Interfaces:**
- Consumes: nothing new.
- Produces: `MetricsWriter.write_event(event, emit_index, source="video",
  lm_metrics=None)` — the `event` record gains `"source"` (always) and
  `"lm_metrics"` (only when not `None`).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_metrics_writer.py (append)
import json
from metrics_writer import MetricsWriter
from swing_detection import SwingEvent


def _event():
    return SwingEvent(start_frame=10, end_frame=40, peak_frame=25,
                      confidence=0.9)


def test_write_event_defaults_source_video(tmp_path):
    w = MetricsWriter(str(tmp_path / "m.jsonl"))
    w.write_event(_event(), emit_index=0)
    w.close()
    rec = json.loads((tmp_path / "m.jsonl").read_text().splitlines()[-1])
    assert rec["type"] == "event"
    assert rec["source"] == "video"
    assert "lm_metrics" not in rec


def test_write_event_lm_metrics_present(tmp_path):
    w = MetricsWriter(str(tmp_path / "m2.jsonl"))
    w.write_event(_event(), emit_index=1, source="lm",
                  lm_metrics={"ball_speed": 142.3, "carry": 250})
    w.close()
    rec = json.loads((tmp_path / "m2.jsonl").read_text().splitlines()[-1])
    assert rec["source"] == "lm"
    assert rec["lm_metrics"] == {"ball_speed": 142.3, "carry": 250}
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_metrics_writer.py -k source -v`
Expected: FAIL — `TypeError: write_event() got an unexpected keyword argument
'source'` or `rec["source"]` KeyError.

- [ ] **Step 3: Implement in `metrics_writer.py`**

Change the signature to `def write_event(self, event, emit_index, source="video",
lm_metrics=None):`. In the record dict add `"source": str(source)`, and
`if lm_metrics is not None: record["lm_metrics"] = dict(lm_metrics)`. Keep
flush-per-line. Update the module docstring's `event` schema line to show
`"source"` and optional `"lm_metrics"`.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_metrics_writer.py -v`
Expected: all PASS (old + new).

- [ ] **Step 5: Commit**

```bash
git add metrics_writer.py tests/test_metrics_writer.py
git commit -m "feat(metrics): event source tagging + additive lm_metrics"
```

---

### Task 4: Seam integration — LM drain, video disable, stale-shot

**Files:**
- Modify: `golf_swing_analyzer.py:13` (import), `:165-170` (`__init__`),
  `:523-572` (`process_frame`), `:572-603` (`_process_motion`),
  `:603-623` (`_begin_swing_recording`)
- Test: `tests/test_lm_integration.py`

**Interfaces:**
- Consumes: `VoiceCaddieLM.shot_queue`, `ShotInfo` (Tasks 1–2);
  `MetricsWriter.write_event(..., source, lm_metrics)` (Task 3);
  `SwingEvent` (import from `swing_detection`).
- Produces:
  - `GolfSwingAnalyzer.__init__(..., lm_client=None)` → `self.lm_client`.
  - `._record_swing_event(event, source, lm_metrics=None)` — the shared
    event-record path (`events.append`, `_last_detection_time`, `write_event`).
  - `._drain_lm_shots() -> bool` — True if a shot started a clip this frame.
  - `self._pending_lm_metrics: dict | None`, `self._pending_lm_source: str`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_lm_integration.py
import queue
import time
from collections import deque
import numpy as np
from golf_swing_analyzer import GolfSwingAnalyzer
from swing_detection import MotionAnalyzer, SwingDetector
from voicecaddie_lm import ShotInfo


class _FakeLM:
    """Stands in for VoiceCaddieLM: a queue the test feeds."""
    def __init__(self):
        self.shot_queue = queue.Queue()


def _analyzer(tmp_path, lm_client=None):
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.fps = 30
    ana.buffer_seconds = 3
    ana.output_dir = str(tmp_path)
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.is_recording = False
    ana.post_motion_frames = 60
    ana.post_roll_remaining = 0
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.metrics_writer = None
    ana._last_detection_time = None
    ana._last_centroid = None
    ana.frame_count = 0
    ana.lm_client = lm_client
    ana._pending_lm_metrics = None
    ana._pending_lm_source = "video"
    for i in range(5):
        ana.buffer1.append(np.full((480, 640, 3), 100, np.uint8))
        ana.buffer2.append(np.full((480, 640, 3), 100, np.uint8))
    return ana


def _lm_shot(age_s=0.0):
    return ShotInfo(ball_hit=True, arrival=time.monotonic() - age_s,
                    metrics={"ball_speed": 142.0}, shot_id="S")


def test_lm_shot_triggers_recording(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot())
    started = ana._drain_lm_shots()
    assert started is True
    assert ana.is_recording is True
    assert len(ana.recording_frames1) == 5   # buffer snapshot as pre-roll
    assert ana.events and ana.events[-1].confidence == 1.0


def test_video_detector_not_run_in_lm_mode(tmp_path, monkeypatch):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    called = {"n": 0}
    orig = ana.detector.update
    ana.detector.update = lambda *a, **k: (called.__setitem__("n",
        called["n"] + 1), orig(*a, **k))[1]
    frame = np.full((480, 640, 3), 100, np.uint8)
    # Drive process_frame with the fake cap; only the LM branch should run.
    ana.cap1 = ana.cap2 = _OneFrameCam(frame)
    ana.process_frame(detect=True)
    assert called["n"] == 0   # video detector untouched in LM mode
    ana.cleanup()


def test_stale_shot_discarded(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot(age_s=10.0))   # arrival 10 s ago > buffer 3 s
    started = ana._drain_lm_shots()
    assert started is False
    assert ana.is_recording is False
    assert ana.events == []


def test_lm_mode_records_nothing_without_shots(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    assert ana._drain_lm_shots() is False
    assert ana.is_recording is False
```

Add the `_OneFrameCam` helper (a `_FakeCam` that yields one frame then False):

```python
class _OneFrameCam:
    def __init__(self, frame):
        self._f = frame
    def read(self):
        f = self._f
        self._f = None
        return (True, f) if f is not None else (False, None)
    def release(self):
        pass
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -v`
Expected: FAIL — `_drain_lm_shots` not defined / `lm_client` attribute missing.

- [ ] **Step 3: Implement in `golf_swing_analyzer.py`**

- Add `SwingEvent` to the import on line 13:
  `from swing_detection import MotionAnalyzer, FrameMotion, SwingDetector, SwingEvent`.
- `__init__`: add keyword `lm_client=None` after `metrics_writer=None`; set
  `self.lm_client = lm_client`, `self._pending_lm_metrics = None`,
  `self._pending_lm_source = "video"`.
- Extract `_record_swing_event(self, event, source, lm_metrics=None)`:
  `self.events.append(event)`; `self._last_detection_time = time.monotonic()`;
  `if self.metrics_writer: self.metrics_writer.write_event(event,
  emit_index=len(self.events) - 1, source=source, lm_metrics=lm_metrics)`.
  Call it from `_process_motion` (with `source="video"`) so the video path keeps
  its behavior; `_process_motion` keeps its `_last_centroid` handling and just
  delegates the record.
- Add `_drain_lm_shots(self) -> bool`:
  - Loop `while True: try shot = self.lm_client.shot_queue.get_nowait() except
    queue.Empty: break`.
  - Stale policy: `if time.monotonic() - shot.arrival > self.buffer_seconds:
    print(f"LM shot stale ({...:.1f}s old); discarding"); continue`.
  - Only act on `shot.ball_hit` (user decision #2): skip shots with
    `ball_hit is False` (log at debug).
  - Synthesize `event = SwingEvent(start_frame=0, end_frame=self.frame_count,
    peak_frame=self.frame_count, confidence=shot.confidence)`.
  - `self._pending_lm_metrics = shot.metrics`;
    `self._pending_lm_source = "lm"`.
  - `self._record_swing_event(event, source="lm", lm_metrics=shot.metrics)`.
  - `if not self.is_recording: self._begin_swing_recording(event); started = True`.
  - Return `started`.
- `process_frame(detect=True)`: keep read/buffer/`motion.analyze`/`write_frame`
  unchanged (per-frame motion metrics still log in LM mode). Replace the
  detection block:
  ```python
  if detect:
      if self.lm_client is not None:
          started = self._drain_lm_shots()
          if self.is_recording and not started:
              self._advance_swing_recording()
      else:
          event = self._process_motion(fm.energy, fm.centroid, shape=fm.shape)
          if event is not None:
              self._begin_swing_recording(event)
          elif self.is_recording:
              self._advance_swing_recording()
  ```
  (Mirror the video path's "begin XOR advance on one frame" so the frame that
  starts recording isn't double-appended as post-roll frame 1.)
- `run()`: before the `while` loop, `if self.lm_client is not None:
  self.lm_client.start()`. `cleanup()`: after the slow-thread join and before
  releasing caps, `if self.lm_client is not None: self.lm_client.stop()`.
  Import `queue` at the top.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add golf_swing_analyzer.py tests/test_lm_integration.py
git commit -m "feat(lm): drain LM shot queue as sole trigger; video disabled in LM mode"
```

---

### Task 5: Clip overlay

**Files:**
- Modify: `golf_swing_analyzer.py:443-490` (`save_swing_video`)
- Test: `tests/test_lm_integration.py`

**Interfaces:**
- Consumes: `self._pending_lm_metrics` (Task 4).
- Produces: `._draw_lm_overlay(self, frame, metrics) -> frame` (in-place-style;
  returns the annotated frame).

- [ ] **Step 1: Write the failing test**

```python
# tests/test_lm_integration.py (append)
def test_draw_lm_overlay_changes_frame(tmp_path):
    ana = _analyzer(tmp_path)
    frame = np.zeros((480, 1280, 3), np.uint8)   # combined width
    metrics = {"ball_speed": 142.3, "carry": 250, "launch_angle": 12.5}
    out = ana._draw_lm_overlay(frame.copy(), metrics)
    assert out.shape == frame.shape and out.dtype == frame.dtype
    assert not np.array_equal(out, frame)        # text was drawn


def test_save_video_clears_pending_metrics(tmp_path):
    ana = _analyzer(tmp_path)
    ana._pending_lm_metrics = {"ball_speed": 142.0}
    ana.recording_frames1 = [np.full((480, 640, 3), 100, np.uint8)]
    ana.recording_frames2 = [np.full((480, 640, 3), 100, np.uint8)]
    ana.save_swing_video()
    assert ana._pending_lm_metrics is None       # consumed
    assert (ana.output_dir).glob("swing_*.mp4")  # clip written
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -k overlay or pending -v`
Expected: FAIL — `_draw_lm_overlay` not defined.

- [ ] **Step 3: Implement in `golf_swing_analyzer.py`**

- Add `_draw_lm_overlay(self, frame, metrics)`: draw each metric as
  `key: value` on a top-left text block using `cv2.putText` (white text,
  `FONT_HERSHEY_SIMPLEX`, scale ~0.6, thickness 2, a dark filled rect behind for
  legibility). Format floats to 1 decimal; skip non-float metrics or render via
  `str`. Return `frame`. Layout is my call: readable top-left, stacked lines.
- In `save_swing_video`, inside the write loop (or once on `sample_frame`), if
  `self._pending_lm_metrics` is truthy, annotate each combined frame before
  `out.write(combined)`. After the loop (or right after computing it), set
  `self._pending_lm_metrics = None` so a later video-mode clip isn't overlaid.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -v`
Expected: all PASS.

- [ ] **Step 5: Commit**

```bash
git add golf_swing_analyzer.py tests/test_lm_integration.py
git commit -m "feat(lm): draw shot metrics overlay on saved clips"
```

---

### Task 6: Entry point + packaging

**Files:**
- Modify: `run_analyzer.py`
- Modify: `scripts/push_to_win.sh:24-25`
- Modify: `config.py` (comment only)
- Modify: `README.md`
- Test: `tests/test_lm_integration.py` (CLI) or `tests/test_batch_capture.py` pattern

**Interfaces:**
- Consumes: `VoiceCaddieLM` (Task 2); `GolfSwingAnalyzer(lm_client=...)` (Task 4).
- Produces: CLI flags `--lm`, `--lm-address`.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_lm_integration.py (append)
import sys
import pytest
import run_analyzer


def test_lm_flag_accepted(monkeypatch):
    monkeypatch.setattr(sys, "argv",
                        ["run_analyzer.py", "--lm", "--no-display", "--duration", "0.1"])
    # argparse must accept --lm; a bad camera/short run should not SystemExit(2).
    try:
        run_analyzer.main()
    except SystemExit as e:
        assert e.code == 0 or e.code is None


def test_lm_address_accepted(monkeypatch):
    monkeypatch.setattr(sys, "argv",
                        ["run_analyzer.py", "--lm", "--lm-address", "e0:53:70:5e:20:e6",
                         "--no-display", "--duration", "0.1"])
    try:
        run_analyzer.main()
    except SystemExit as e:
        assert e.code == 0 or e.code is None
```

(If `main()` blocks on cameras in CI, instead assert on the parser: build the
parser via a helper and `parse_args(["--lm", "--lm-address", "X"])`. Prefer the
parser-level test if a live run is flaky — keep the flag acceptance identical.)

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -k lm_flag -v`
Expected: FAIL — `unrecognized arguments: --lm`.

- [ ] **Step 3: Implement**

- `run_analyzer.py`: add
  `parser.add_argument("--lm", action="store_true", help="use the SC4 Pro launch monitor as the sole shot trigger")`
  and
  `parser.add_argument("--lm-address", metavar="MAC", help="connect directly to this BLE address (skip scan)")`.
  After building `metrics_writer`, do:
  ```python
  lm_client = None
  if args.lm:
      from voicecaddie_lm import VoiceCaddieLM
      lm_client = VoiceCaddieLM(address=args.lm_address)
  ```
  and pass `lm_client=lm_client` into the `GolfSwingAnalyzer(...)` constructor.
  The analyzer's `run()`/`cleanup()` start/stop it (Task 4); nothing to do here.
- `scripts/push_to_win.sh`: add `voicecaddie_lm.py` to the `tar czf -` file list
  (line ~24).
- `config.py`: add a comment above `BUFFER_SECONDS` noting that in LM mode the
  buffer must cover notification latency + swing duration (measure with the
  probe; ~5 s recommended). No value change (laptop owns its copy).
- `README.md`: add a "Launch monitor (SC4 Pro) shot trigger" section: enable
  with `--lm`, one-BLE-central exclusivity (close the phone app), run
  `lm_probe.py` to capture the protocol, ball-struck gating, metrics overlay.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -k lm_flag -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add run_analyzer.py scripts/push_to_win.sh config.py README.md tests/test_lm_integration.py
git commit -m "feat(lm): --lm/--lm-address entry point; sync + docs"
```

---

### Task 7: Shot-packet decode  (COMPLETE — Task 7b, commit `4b01685`, 2026-12-31)

> **Scope revision (2026-12-30).** The SC4 Pro is **not push-only**: it
> requires a command protocol (handshake + `ShotReady` arming; on a ball hit it
> pushes only `seq=1`, the host pulls `seq 2–6` via `ShotDataRequest` and
> re-arms). Reverse-engineered into `sc4pro_protocol.py` (Task 7a, commit
> `ce14125`); `lm_probe.py` now arms the device automatically, so the garage
> probe will capture shot data. The packet layout is therefore **known** — the
> remaining discovery work is *validation* against the user's real device:
> field units (imperial vs metric), spin units, and the ball-struck-vs-practice
> distinction. Task 7 now = wire `sc4pro_protocol.decode_shot` into the client
> + validate against the garage log, rather than reverse-engineer from scratch.
>
> **COMPLETE (Task 7b, commit `4b01685`, 2026-12-31).** `voicecaddie_lm.py`
> wires `Sc4ProDriver` (shared `sc4pro_driver.py`) into `_run_session`;
> `_on_driver_shot` turns each decoded shot into a queued `ShotInfo`. Ball-struck
> gating: the device pushes only on ball-struck detection (no practice flag on
> the wire), so `ball_hit=True` for every report; the shot index is the dedup
> key. Validated against the garage log (`lm_probe_20261231_132229.jsonl`):
> decode yields plausible golf numbers; latency Enter→first-data ≈ 5.15 s
> (30 hits, 1 undetected, no outliers). Suite 107 passed.

**Files:**
- Modify: `voicecaddie_lm.py` (`_decode_shot`, dedup refinement)
- Test: `tests/test_voicecaddie_lm.py`

**Interfaces:**
- Consumes: real `lm_probe_*.jsonl` from the user's garage runs (the probe is
  already deployed). This is a **discovery dependency** — Tasks 1–6 are
  implementable without it; this task cannot be completed until the logs exist.
- Produces: a concrete `_decode_shot(char_uuid, payload) -> ShotInfo | None`
  that parses the SC4 Pro shot packet.

- [ ] **Step 1: Obtain the probe logs**

Ask the user to run `venv/bin/python lm_probe.py` in the garage (phone Bluetooth
OFF / Voice Caddie S app closed so the monitor is free), hit several balls,
press Enter after each hit, and send back the `lm_probe_*.jsonl`. Then identify:
- which characteristic UUID(s) carry shot data (notify and/or readable);
- the packet layout (hex/bytes → fields);
- whether ball-struck shots are distinguishable from air shots / practice
  swings (user decision #2);
- whether a shot ID or timestamp is present (dedup mechanism);
- the metric field names (ball speed, carry, launch angle, spin, club, ...).

- [ ] **Step 2: Write the failing test from a real captured packet**

```python
# tests/test_voicecaddie_lm.py (append; fill hex/values from the real log)
def test_decode_shot_packet():
    from voicecaddie_lm import VoiceCaddieLM
    lm = VoiceCaddieLM()
    shot = lm._decode_shot("<CHAR_UUID>", bytes.fromhex("<PACKET_HEX>"))
    assert shot is not None
    assert shot.ball_hit is True
    assert shot.metrics["ball_speed"] == pytest.approx(142.3)
    # ...carry, launch angle, etc. per the real packet


def test_decode_malformed_returns_none():
    from voicecaddie_lm import VoiceCaddieLM
    lm = VoiceCaddieLM()
    assert lm._decode_shot("<CHAR_UUID>", b"\x00\x01") is None
```

- [ ] **Step 3: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -k decode_shot -v`
Expected: FAIL — `_decode_shot` returns `None` (default stub).

- [ ] **Step 4: Implement `_decode_shot`**

Parse the packet per the discovered layout. Map to `ShotInfo(ball_hit=...,
arrival=time.monotonic(), metrics={...}, shot_id=..., confidence=...)`. Set
`ball_hit` per the discovered distinction; if the protocol cannot distinguish
ball-struck from practice/air shots, set `ball_hit=True` for any shot report
(design fallback). Refine `ShotDeduper` if the packet carries a shot ID (prefer
ID dedup over the arrival window). Return `None` for non-shot notifications
(battery, connection state) and for malformed payloads (wrap in try/except).

- [ ] **Step 5: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -v`
Expected: all PASS.

- [ ] **Step 6: Commit**

```bash
git add voicecaddie_lm.py tests/test_voicecaddie_lm.py
git commit -m "feat(lm): decode SC4 Pro shot packets from probe logs"
```

---

### Task 8: Final verification + Windows deploy

**Files:** none new (verification + deploy)

- [ ] **Step 1: Full suite green on Linux**

Run: `venv/bin/python -m pytest -q`
Expected: all tests pass (61 prior + the new LM tests). No regressions.

- [ ] **Step 2: Sync to Windows**

Run: `scripts/push_to_win.sh` (syncs the explicit list incl. `voicecaddie_lm.py`).
Install bleak on the laptop if needed:
`ssh drtod@192.168.1.13 "cd /d C:\\Users\\drtod\\Documents\\github\\GolfSwingAnalyzer && venv\\Scripts\\python -m pip install bleak"`.

- [ ] **Step 3: Smoke-test on Windows**

Run on the laptop: `venv\Scripts\python lm_probe.py --list` (confirm the SC4
Pro is visible) and `venv\Scripts\python run_analyzer.py --lm --no-display
--duration 10` (confirm it starts, scans, and records nothing until a shot —
no crash). Full garage test with real balls requires the user present.

- [ ] **Step 4: Commit any fixes**

```bash
git add -A
git commit -m "chore(lm): windows deploy verification"
```

---

## Notes for the executor

- Tasks 1–6 are implementable now and independently testable on Linux. Task 7
  is blocked on the garage probe logs — do it when the user provides them.
- The client architecture (thread + queue + seam + overlay) does not depend on
  the packet layout, so building Tasks 1–6 first is safe regardless of what the
  decode reveals.
- Keep `SwingEvent` construction keyword-only in the LM path to stay robust to
  field-order changes.
- The stale-shot drain must snapshot before any blocking encode; if
  `save_swing_video` is still on the main loop when a second shot arrives, the
  second shot is drained on a later frame and the stale check catches it.
- **Buffer re-tuning is a post-measurement follow-up, not a task:** once the
  garage probe measures notification latency (Enter-markers vs shot-packet
  timestamps in Task 7), raise `BUFFER_SECONDS` in the laptop's local `config.py`
  to `latency + swing_duration + margin` (design §3; ~5 s is the placeholder
  recommendation). The stale-shot window in `_drain_lm_shots` reads
  `self.buffer_seconds`, so it follows automatically.