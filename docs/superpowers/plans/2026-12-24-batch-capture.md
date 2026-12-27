# Batch Capture Mode — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** Add `--batch N` capture mode: N swings recorded into a per-session directory (`output/batch_<timestamp>/swing_01.mp4 …`), on-screen `SWINGS n/N` status, console + `paths.txt` summary at session end. Plus a fix that makes every fps-derived setting follow the cameras' *measured* delivery rate instead of the config target — with the slower camera backgrounded on a thread so the faster camera is never rate-limited (Option B, user choice 2026-12-24).

**Architecture:** Thin additions to the existing loop — no new run loop. Batch state lives on `GolfSwingAnalyzer`; `save_swing_video()` is the single hook where the counter commits (only after a file is fully written); `run()` gains batch end-condition checks and a final-frame render. Camera capability is adopted in `initialize_cameras()` via a timed read-loop measurement (`time.perf_counter`), then `self.fps` — the FASTER camera's rate — and everything derived from it (buffer lengths, post-roll frames, detector) are recomputed in one place. When the two rates differ, the SLOWER camera runs on a background thread that parks its latest frame in a lock-guarded slot; the run loop reads the fast camera blocking and takes the slow camera's frame from the slot, so it is never rate-limited by the slow stream. Thread start/stop is owned by `initialize_cameras()`/`cleanup()`.

**Tech Stack:** Python 3.12, OpenCV (laptop: opencv-python 5.1.0; requirements floor 4.8.1.78), numpy, pytest. No new dependencies. Windows execution host: cmd.exe over ssh (`drtod@192.168.1.13`, BatchMode).

**Spec:** `docs/superpowers/specs/2026-12-24-batch-capture-design.md` (read fully before implementing; this plan implements it).

**Probed laptop capabilities (spec precondition, satisfied 2026-12-24, opencv 5.1.0):**

| Camera | Index | View | Measured sustained fps |
|---|---|---|---|
| cam 0 | 0 | back | 14.8 @ 640×480; 14.7 @ 1280×720 (≈15 at any res) |
| cam 1 | 1 | front | 20.0 @ 640×480 (driver quirk); 30.1 @ 1280×720; 29.6 @ 1080p |

Expected on this hardware (Option B, user choice 2026-12-24): composite written at the front cam's **30.1 fps** (real-time full rate); the back cam is threaded and its pane updates at ~14.8 fps (stutters but stays real-time). `CAP_PROP_FPS` readback is useless (returns 1000 after `set(..., 1000)`) — measurement, not readback, is the only truth.

## Global Constraints

- Work in place on `main`; no worktrees.
- Commit ONLY via the eval `commit` namespace: `d = await commit.draft()` → `await d.only(<paths>)` → `await d.commit(subject, ["- body"])`. Never `git add`/`git commit` directly.
- Never commit: `runs/`, `output/`, `docs/superpowers/plans/`, `.superpowers/`, `__pycache__/`.
- `config.py` is laptop-owned and NOT in the sync list (see `scripts/push_to_win.sh` header comment). Do not sync or modify it for this feature.
- Remote host is Windows cmd.exe via ssh: `&`/`&&` separate commands; `cd /d <win-path>` BEFORE tar/scp relative paths; quote Windows paths.
- `--batch N` is OPTIONAL (`None` = unlimited legacy monitoring). The spec's "default 5" is carried by `run_batch.bat` (Task 4), not by a default on the flag — making batch the default would silently change existing unlimited-monitoring and `--no-display` behavior. Explicit decision; reviewer may override.
- Idle backstop is 15 minutes (spec decision), overridable via the instance attribute `self.idle_timeout_s`.
- FPS precedence over resolution. The composite writer runs at the FASTER camera's measured rate; the slower camera is threaded so the loop is never rate-limited by it (Option B, user choice 2026-12-24 — the better camera at its highest fps; the slower pane updates at its own rate).
- Verification command (Linux): `PYTHONPATH=. venv/bin/python -m pytest tests -q`. Baseline (measured): 16 collected, 0 skipped — the offline clip `swing0_14s.mp4` lives in the repo root and exists on Linux. It is gitignored and absent on the laptop, so the Windows parity baseline is 15 passed + 1 skipped. Final targets: Linux 30 passed + 0 skipped; Windows 29 passed + 1 skipped.
- Comments explain WHY, not WHAT; non-obvious code (fps math, counter commit point) gets docstrings.

## Review Focus

Likely-to-bite failure modes; each is pinned by a named test in its owning task.

1. **Stale fps-derived state.** Today `initialize_cameras()` never updates `self.fps`; buffers (L83-85), post-roll frames (L103) and the detector (L100) are all frozen at the config fps at construction. Adopting a measured rate without recomputing all four leaves clips with wrong pre-roll/post-roll durations and wrong playback speed. Pinned: Task 1 `test_adopt_recomputes_everything_fps_derives`.
2. **Probe picks the largest frame instead of the best rate.** The old code takes driver maxima (L148-149); the laptop front cam negotiates 3840×2160, which would mean a ~5120-wide side-by-side window and often lower fps than 720p. Pinned: Task 1 `test_best_probe_prefers_fps_over_largest_frame`.
3. **Counter counts events, not fully saved clips.** If the counter ticks in `_process_motion`/`_begin_swing_recording`, an early stop (q / Ctrl-C / idle) while a clip is still in post-roll claims a swing that was never written. The counter must commit only inside `save_swing_video()`, after `out.release()`. Pinned: Task 2 `test_counter_not_incremented_by_unsaved_event`.
4. **Idle clock resets on the wrong event.** Resetting on *saved clips* instead of every *detection event* would time out a user who keeps swinging while clips drop. Spec: reset on every detection event. Pinned: Task 3 `test_idle_clock_resets_on_detection_event` + `test_batch_stop_reason`.
5. **`--batch` + `--no-display` silently degrades.** A headless batch run has no on-screen status and nobody to see the final count; the combination must be rejected by the CLI, not tolerated. Pinned: Task 2 `test_batch_rejects_no_display`.

## File Structure

| File | Role in this change |
|---|---|
| `golf_swing_analyzer.py` | All analyzer changes. Task 1: module-level probe/adopt functions, slower-camera thread, `initialize_cameras()` rewrite, `process_frame()`/`run()`/`cleanup()` frame-source wiring. Task 2: `__init__` batch state, `save_swing_video()` hook, `_make_batch_dir`, `_finish_session`. Task 3: `_batch_stop_reason`, `_show_final_frame`, `run()` wiring, `_process_motion` clock reset. |
| `run_analyzer.py` | Task 2: `--batch N` flag, validation, pass-through. |
| `tests/test_camera_capability.py` | New (Task 1): probe/adopt unit tests, no camera needed. |
| `tests/test_batch_capture.py` | New (Tasks 2-3): batch state machine + run-loop integration. |
| `run_batch.bat` | New (Task 4): Windows launcher. |
| `scripts/push_to_win.sh` | Task 4: add `run_batch.bat` to the sync list. |
| `README.md` | Task 4: batch usage section. |

Existing test seams reused (do not modify): `_FakeCam`, `_synthetic_frames` in `tests/test_swing_detection.py`; `test_swing_clip_saved_end_to_end` is the legacy-path regression guard — it must keep passing unchanged (batch attrs default off via class-level defaults).

---

### Task 1: Camera capability — measure, adopt, recompute

**Files:**
- Modify: `golf_swing_analyzer.py` (module-level functions after imports; `__init__` L65-70; `initialize_cameras()` L125-175 rewrite; `process_frame()` cap reads; `run()` priming reads; `cleanup()`; class attrs L21-34 untouched)
- Create: `tests/test_camera_capability.py`
- Test: `tests/test_camera_capability.py`

**Interfaces:**
- Consumes: `cv2.VideoCapture.set/read`, config `resolution_camera1/2`, `buffer_seconds`, `post_swing_seconds`, `cooldown_seconds`.
- Produces:
  - `IDLE_TIMEOUT_SECONDS = 15 * 60` (module constant; Task 3 uses it — define it here to avoid churn)
  - `_measure_sustained_fps(capture: cv2.VideoCapture, duration_s: float = 1.0) -> float`
  - `_best_probe(results: list[tuple[tuple[int, int], float]]) -> tuple[tuple[int, int], float]`
  - `_probe_resolution_fps(capture: cv2.VideoCapture, target_resolution: tuple[int, int]) -> tuple[tuple[int, int], float] | None`
  - `GolfSwingAnalyzer._adopt_measured_capabilities(self, measured_rates: list[float]) -> None` — sets `self.fps` to the MAX of the measured rates (Option B).
  - `initialize_cameras()` now sets `self.resolution_camera1/2`, `self.fps`, buffer maxlens, `post_motion_frames`, `self.detector`; prints measured capabilities per camera; starts the slower camera's background thread when the rates differ.
  - `GolfSwingAnalyzer._slow_camera_loop(self, cap)` (thread target), `_read_frame(self, cap)` (slot-or-blocking read), thread state `_slow_thread/_slow_cap/_slow_frame/_slow_lock/_slow_stop/_slow_ready`; `cleanup()` stops + joins the thread before releasing caps.
  - `self.post_swing_seconds` stored in `__init__` (currently not stored; needed by adopt).

**Steps:**

- [ ] 1.1 Write `tests/test_camera_capability.py` with exactly these tests:

```python
# tests/test_camera_capability.py
import itertools
import threading
import time
from collections import deque

import numpy as np
import pytest

import golf_swing_analyzer as gsa
from swing_detection import SwingDetector
from test_swing_detection import _FakeCam, _synthetic_frames


def _bare_analyzer():
    """__new__-built instance holding only what _adopt_measured_capabilities touches."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.buffer_seconds = 3
    ana.post_swing_seconds = 2
    ana.cooldown_seconds = 5
    ana.fps = 30
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.detector = SwingDetector(fps=30)
    return ana


def test_adopt_recomputes_everything_fps_derives():
    # Option B: fps = the FASTER measured rate; every fps-derived value
    # follows it. (The old min-adoption strategy would give 14.8 here.)
    ana = _bare_analyzer()
    ana._adopt_measured_capabilities([14.8, 30.1])
    assert ana.fps == pytest.approx(30.1)
    assert ana.buffer1.maxlen == int(3 * 30.1)  # 90
    assert ana.buffer2.maxlen == 90
    assert ana.post_motion_frames == int(2 * 30.1)  # 60
    assert ana.detector._fps == pytest.approx(30.1)


def test_adopt_ignores_zero_rates_and_keeps_config_when_none():
    ana = _bare_analyzer()
    ana._adopt_measured_capabilities([0.0, 15.0])
    assert ana.fps == pytest.approx(15.0)

    ana2 = _bare_analyzer()
    ana2._adopt_measured_capabilities([0.0, 0.0])
    assert ana2.fps == 30  # nothing measured: keep the config target


def test_best_probe_prefers_fps_over_largest_frame():
    results = [((640, 480), 20.0), ((1280, 720), 30.1)]
    assert gsa._best_probe(results) == ((1280, 720), 30.1)
    # Tie -> larger frame (more detection detail for the same rate).
    tie = [((640, 480), 15.0), ((1280, 720), 15.0)]
    assert gsa._best_probe(tie) == ((1280, 720), 15.0)


def test_measure_sustained_fps_uses_wall_clock(monkeypatch):
    # Fake perf_counter advancing 1/30 s per call: a cap that yields frames
    # instantly is paced like a 30 fps camera. Implementations returning the
    # CAP_PROP_FPS readback (1000) or a raw frame count (330) land outside
    # the range; a correct wall-clock implementation lands near 30.
    ticks = itertools.count()
    monkeypatch.setattr(gsa.time, "perf_counter", lambda: next(ticks) * (1 / 30))
    cap = _FakeCam(_synthetic_frames(np.random.default_rng(7)))
    fps = gsa._measure_sustained_fps(cap, duration_s=1.0)
    assert 20.0 < fps < 40.0


def test_slow_camera_thread_parks_latest_frame():
    # Option B mechanism: the background thread owns the slow camera and
    # parks each frame in the lock-guarded slot, so the run loop never
    # blocks on it. _FakeCam yields instantly, so this mostly checks the
    # thread fills the slot, honours the stop Event, and exits cleanly.
    ana = _bare_analyzer()
    ana._slow_stop = threading.Event()
    ana._slow_ready = threading.Event()
    ana._slow_frame = None
    ana._slow_lock = threading.Lock()
    ana._slow_thread = None
    cap = _FakeCam(_synthetic_frames(np.random.default_rng(3)))
    ana._slow_thread = threading.Thread(
        target=ana._slow_camera_loop, args=(cap,), daemon=True)
    ana._slow_thread.start()
    assert ana._slow_ready.wait(timeout=2.0), "thread never parked a frame"
    ana._slow_stop.set()
    ana._slow_thread.join(timeout=2.0)
    assert not ana._slow_thread.is_alive()
    with ana._slow_lock:
        assert ana._slow_frame is not None
```

- [ ] 1.2 Run the new tests and see them FAIL (AttributeError on `_adopt_measured_capabilities` / `_best_probe` / `_slow_camera_loop`): `PYTHONPATH=. venv/bin/python -m pytest tests/test_camera_capability.py -q`

- [ ] 1.3 Implement in `golf_swing_analyzer.py`:

  a. Add `import threading` to the module imports (the thread target and slot live on the class; nothing else needs it), then the module constant + module-level functions after the imports:

```python
# Garage backstop: stop a batch session that sees no detection event for
# this long. Spec decision: 15 minutes; overridable via self.idle_timeout_s.
IDLE_TIMEOUT_SECONDS = 15 * 60

# How long _read_frame waits for the threaded slow camera's FIRST frame
# before treating the read as failed. One frame period at the slowest
# supported rate is ~100 ms, so 2 s is generous, and the wait is paid at
# most once (after the first park the Event stays set).
_SLOW_FIRST_FRAME_TIMEOUT = 2.0


def _measure_sustained_fps(capture: cv2.VideoCapture, duration_s: float = 1.0) -> float:
    """Measure the camera's actual frame delivery rate.

    CAP_PROP_FPS readback is useless (returns 1000 after set(..., 1000)),
    so the only truth is the delivery rate: read() blocks until a frame is
    available, so counting frames over a perf_counter wall-clock window
    gives the rate the camera actually sustains.
    """
    t0 = time.perf_counter()
    count = 0
    while time.perf_counter() < t0 + duration_s:
        ok, _ = capture.read()
        if not ok:
            break
        count += 1
    elapsed = time.perf_counter() - t0
    return count / elapsed if elapsed > 0 else 0.0


def _best_probe(results: list[tuple[tuple[int, int], float]]) -> tuple[tuple[int, int], float]:
    """Highest sustained fps wins; tie -> larger frame (more detection detail)."""
    return max(results, key=lambda r: (r[1], r[0][0] * r[0][1]))


def _probe_resolution_fps(capture: cv2.VideoCapture,
                          target_resolution: tuple[int, int]) -> tuple[tuple[int, int], float] | None:
    """Probe `capture` for its best (resolution, sustained fps) mode.

    Tries the config target first, then 1280x720: frame rate takes
    precedence over resolution, and the alt exists because laptop webcams
    often deliver a lower fps at the config target (measured: front cam
    20.0 fps at 640x480 vs 30.1 at 1280x720). Candidates the driver
    refuses (first read after set fails) are skipped. Returns None if no
    candidate applied. The cap is left set to the chosen resolution so the
    delivered frames match what is reported.
    """
    candidates = [target_resolution]
    if (1280, 720) != target_resolution:
        candidates.append((1280, 720))
    results = []
    for w, h in candidates:
        capture.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        capture.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        ok, _ = capture.read()  # one frame applies the mode and verifies it
        if not ok:
            continue
        fps = _measure_sustained_fps(capture, duration_s=1.0)
        if fps > 0:
            results.append(((w, h), fps))
    if not results:
        return None
    best = _best_probe(results)
    capture.set(cv2.CAP_PROP_FRAME_WIDTH, best[0][0])
    capture.set(cv2.CAP_PROP_FRAME_HEIGHT, best[0][1])
    return best
```

  b. `__init__`: store `self.post_swing_seconds = post_swing_seconds` (after `self.cooldown_seconds = ...`; currently received but never stored — `_adopt_measured_capabilities` needs it). Do NOT add the `batch_count` parameter or any batch state here; that is Task 2.

  c. Replace `initialize_cameras()` (L125-175) with:

```python
    def initialize_cameras(self):
        """Open both cameras, probe the resolution x fps tradeoff, and adopt
        the measured capabilities.

        Everything fps-derived -- buffers, post-roll, the detector's frame
        gates -- is sized from the rate the hardware actually delivers, not
        the config target. Frame rate takes precedence over resolution. When
        the two rates differ, the slower camera is handed to a background
        thread (Option B) so the loop runs at the faster rate.
        """
        self.cap1 = cv2.VideoCapture(self.camera2_id)  # front view
        self.cap2 = cv2.VideoCapture(self.camera1_id)  # back view
        if not self.cap1.isOpened():
            raise RuntimeError(f"Cannot open camera {self.camera2_id}")
        if not self.cap2.isOpened():
            raise RuntimeError(f"Cannot open camera {self.camera1_id}")

        probe1 = _probe_resolution_fps(self.cap1, self.resolution_camera1)
        probe2 = _probe_resolution_fps(self.cap2, self.resolution_camera2)
        if probe1 is None or probe2 is None:
            raise RuntimeError("Camera probe found no usable resolution/FPS mode")
        self.resolution_camera1 = probe1[0]
        self.resolution_camera2 = probe2[0]
        print(f"Camera {self.camera2_id} (front): "
              f"{probe1[0][0]}x{probe1[0][1]} @ {probe1[1]:.1f} fps measured")
        print(f"Camera {self.camera1_id} (back): "
              f"{probe2[0][0]}x{probe2[0][1]} @ {probe2[1]:.1f} fps measured")
        self._adopt_measured_capabilities([probe1[1], probe2[1]])
        if probe1[1] != probe2[1]:
            # Option B: the SLOWER camera runs on a background thread so the
            # loop runs at the FASTER rate (the writer's fps too). Equal rates
            # → no thread; both cameras are read blocking, as before.
            slow_cap = self.cap2 if probe1[1] > probe2[1] else self.cap1
            self._slow_cap = slow_cap
            self._slow_stop = threading.Event()
            self._slow_ready = threading.Event()
            self._slow_frame = None
            self._slow_lock = threading.Lock()
            self._slow_thread = threading.Thread(
                target=self._slow_camera_loop, args=(slow_cap,), daemon=True)
            self._slow_thread.start()
            print(f"Composite fps: {self.fps:.1f} (faster camera); "
                  f"slower camera threaded @ {min(probe1[1], probe2[1]):.1f} fps")
        else:
            print(f"Adopted fps: {self.fps:.1f} (both cameras same rate)")

        # ROI box percentages -> pixels at the chosen resolutions. These
        # lines are verbatim from the old initialize_cameras() (L169-174);
        # the old do_max block and its duplicate mislabeled "Max resolution"
        # print are gone with this rewrite.
        center_x = int(self.resolution_camera1[0] * self.roi_box[0])
        center_y = int(self.resolution_camera1[1] * self.roi_box[1])
        self.roi_box = (center_x - int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y - int((self.resolution_camera1[1] * self.roi_box[3]) / 2),
                        center_x + int((self.resolution_camera1[0] * self.roi_box[2]) / 2),
                        center_y + int((self.resolution_camera1[1] * self.roi_box[3]) / 2))
        print(self.roi_box)
```

  d. Add `_adopt_measured_capabilities` method (place right after `initialize_cameras`):

```python
    def _adopt_measured_capabilities(self, measured_rates: list[float]) -> None:
        """Adopt the cameras' actual sustained rates so buffers, post-roll,
        detector gates and the clip writer all agree with the hardware.

        The composite writer runs at the FASTER camera's rate (Option B); the
        slower camera is threaded elsewhere (initialize_cameras) so the loop
        is never rate-limited by it. Zero measurements (camera died mid-probe)
        are ignored; if nothing measured positive, the config target is kept.
        """
        positives = [r for r in measured_rates if r > 0]
        if not positives:
            return
        self.fps = max(positives)
        buffer_size = int(self.buffer_seconds * self.fps)
        self.buffer1.maxlen = buffer_size
        self.buffer2.maxlen = buffer_size
        self.post_motion_frames = int(self.post_swing_seconds * self.fps)
        # Fresh detector at the adopted rate; no frames processed yet
        # (initialize_cameras runs before the loop), so nothing is lost.
        self.detector = SwingDetector(fps=self.fps, cooldown_sec=self.cooldown_seconds)
```

  e. Add the thread target + frame-source helper, and rewire the three read sites (`process_frame()`, `run()` priming reads, `cleanup()`):

```python
    def _slow_camera_loop(self, cap):
        """Background thread body: read `cap` as fast as it delivers and park
        each frame in the slot the run loop reads from.

        Only runs while _slow_stop is unset. read() blocks at the camera's own
        rate, so this thread paces itself and the main loop never waits on it.
        A dead camera breaks the thread; the slot keeps its last good frame, so
        the loop degrades (stale pane) instead of crashing.
        """
        while not self._slow_stop.is_set():
            try:
                ok, frame = cap.read()
            except Exception as e:  # cap released under us; keep the slot
                print(f"Slow camera thread stopped: {e}")
                break
            if not ok:
                break
            with self._slow_lock:
                self._slow_frame = frame.copy()
            self._slow_ready.set()

    def _read_frame(self, cap):
        """Read `cap`, or take the threaded slow camera's latest frame.

        The slow camera is owned by its background thread; the run loop must
        never read that cap directly (two readers on one capture race and drop
        frames). Legacy and __new__-built instances (which never call
        initialize_cameras) have no thread state, so the getattr defaults fall
        back to a blocking read -- that keeps the legacy e2e test working.

        If the thread has not parked a frame yet (startup race), wait up to
        _SLOW_FIRST_FRAME_TIMEOUT for its first frame rather than reporting a
        spurious failure: run()'s priming reads and the first process_frame
        call happen immediately after initialize_cameras starts the thread,
        and run() BREAKS the loop on a failed read -- one spurious (False,
        None) would end the session. After the first park the Event stays set,
        so the wait is never paid again.
        """
        thread = getattr(self, "_slow_thread", None)
        if (thread is not None and thread.is_alive()
                and getattr(self, "_slow_cap", None) is cap):
            if not self._slow_ready.wait(timeout=_SLOW_FIRST_FRAME_TIMEOUT):
                return (False, None)
            with self._slow_lock:
                frame = self._slow_frame
            return (frame is not None, frame.copy() if frame is not None else None)
        return cap.read()
```

  Then, in `process_frame()`, replace the two blocking reads:

```python
        # Read frames. The threaded slow camera is served from the background
        # thread's slot (_read_frame); the fast camera (or both, when no
        # thread runs) is read blocking, which paces the loop.
        ret1, frame1 = self._read_frame(self.cap1)
        ret2, frame2 = self._read_frame(self.cap2)
```

  In `run()`, replace the two priming reads (the ones whose results print
  "Camera N frame size"):

```python
            # Priming reads for the frame-size prints below. Under Option B
            # one cap is owned by its background thread; _read_frame waits
            # for that thread's first frame instead of racing it on the cap.
            ret1, frame1 = self._read_frame(self.cap1)
            ret2, frame2 = self._read_frame(self.cap2)
```

  And at the TOP of `cleanup()` (before the in-progress clip save), add:

```python
        # Stop the slower camera's thread BEFORE releasing any cap: a thread
        # blocked in cap.read() after release crashes the process. The thread
        # checks _slow_stop between reads, so the join takes at most one frame
        # period. The getattr default keeps __new__-built instances (no
        # thread) safe.
        thread = getattr(self, "_slow_thread", None)
        if thread is not None:
            self._slow_stop.set()
            thread.join(timeout=2.0)
            if thread.is_alive():
                print("Warning: slow camera thread did not stop before cap release")
```

- [ ] 1.4 Run the new tests and see them PASS, then the full suite (expect 21 passed, 0 skipped on Linux): `PYTHONPATH=. venv/bin/python -m pytest tests -q`

- [ ] 1.5 Commit via eval `commit` namespace — files: `golf_swing_analyzer.py`, `tests/test_camera_capability.py`. Subject: `feat: per-camera fps adoption; thread the slower camera; recompute fps-derived state`. Body: one line noting `CAP_PROP_FPS` readback is useless, the old do_max block/duplicate print are removed, and the slow camera's thread is stopped+joined before cap release.

- [ ] 1.6 Sync and verify on the laptop (headless; no display needed for `initialize_cameras`):
  - `scripts/push_to_win.sh`
  - `ssh -o BatchMode=yes drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && venv\Scripts\python run_analyzer.py --no-display --duration 3"`
  - Expected output contains: `Camera 1 (front): 1280x720 @ 30.x fps measured`, `Camera 0 (back): 640x480 @ 14.x fps measured`, `Composite fps: 30.x (faster camera); slower camera threaded @ 14.x fps`, and both frame-size prints (the priming reads wait for the threaded camera's first frame, so they still print). If the front cam instead picks 640×480, the thread line is missing, or the run hangs, stop and report — do not paper over.
  - Windows parity: `ssh -o BatchMode=yes drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && venv\Scripts\python -m pytest tests -q"` → expect 20 passed, 1 skipped.

---

### Task 2: Batch plumbing — CLI flag, session dir, save hook, counter, paths.txt

**Files:**
- Modify: `golf_swing_analyzer.py` (class attrs L21-34; `__init__` signature + body; `save_swing_video()` L210-239; new methods `_make_batch_dir`, `_finish_session`)
- Modify: `run_analyzer.py` (flags L17-23; validation L26-27; analyzer construction L40-52)
- Create: `tests/test_batch_capture.py`
- Test: `tests/test_batch_capture.py`

**Interfaces:**
- Consumes: `output_dir`; Task 1's adopted `self.fps`.
- Produces:
  - Class-level defaults (so `__new__`-built test instances keep working; matches the file's existing `_last_centroid`/`metrics_writer` convention): `batch_total = 0`, `batch_dir = None`, `swings_saved = 0`, `saved_paths = None`. Invariant: `batch_dir is not None` ⇒ `saved_paths` is a list (only `run()`/tests set both).
  - `GolfSwingAnalyzer.__init__(..., batch_count: int = 0)`; instance state `batch_total/swings_saved/saved_paths/batch_dir/idle_timeout_s=_last_detection_time = None`.
  - `save_swing_video()`: batch mode → `batch_dir/swing_{n:02d}.mp4`, counter commits after write; non-batch → unchanged timestamped names.
  - `_make_batch_dir() -> str`: creates `output_dir/batch_YYYYMMDD_HHMMSS/`, uniquified with `_2`, `_3`, … on collision.
  - `_finish_session() -> None`: console summary + `paths.txt` in the session dir; no-op when `batch_dir is None`.
  - CLI: `--batch N` (int, ≥1, incompatible with `--no-display` → `parser.error`); passed as `batch_count=args.batch if args.batch is not None else 0`.

**Steps:**

- [ ] 2.1 Write `tests/test_batch_capture.py` with exactly these tests:

```python
# tests/test_batch_capture.py
import os
import sys
from collections import deque

import cv2
import numpy as np
import pytest

import golf_swing_analyzer as gsa
import run_analyzer
from swing_detection import MotionAnalyzer, SwingDetector
from test_swing_detection import _FakeCam, _synthetic_frames


def _batch_analyzer(tmp_path, **attrs):
    """__new__-built instance with the batch state run()/save hooks need."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.fps = 30
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)
    ana.screen_width = 1280
    ana.batch_total = 0
    ana.batch_dir = None
    ana.swings_saved = 0
    ana.saved_paths = []
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.is_recording = False  # _begin_swing_recording reads it
    ana.post_roll_remaining = 0  # _begin sets it; _advance reads it
    ana.idle_timeout_s = 900.0  # spec backstop; tests may override
    for k, v in attrs.items():
        setattr(ana, k, v)
    return ana


def test_save_hook_names_sequentially_and_counts(tmp_path):
    sess = tmp_path / "batch_x"
    sess.mkdir()
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5)
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.recording_frames1 = [frame] * 3
    ana.recording_frames2 = [frame] * 3
    ana.save_swing_video()
    ana.save_swing_video()
    assert sorted(p.name for p in sess.glob("*.mp4")) == ["swing_01.mp4", "swing_02.mp4"]
    assert ana.swings_saved == 2
    assert ana.saved_paths == [str(sess / "swing_01.mp4"), str(sess / "swing_02.mp4")]


def test_counter_not_incremented_by_unsaved_event(tmp_path):
    # A burst fires an event, but the post-roll never completes inside the
    # stream: the counter must stay 0 and no file appear.
    sess = tmp_path / "batch_y"
    sess.mkdir()
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5,
                          post_motion_frames=100000)
    ana.buffer1 = deque(maxlen=150)
    ana.buffer2 = deque(maxlen=150)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.is_recording = False
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.frame_count = 0
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(1)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(2)))
    for _ in range(330):
        ana.process_frame()
    assert len(ana.events) == 1
    assert ana.swings_saved == 0
    assert list(sess.glob("*.mp4")) == []


def test_make_batch_dir_unique_on_collision(tmp_path):
    ana = _batch_analyzer(tmp_path)
    d1 = ana._make_batch_dir()
    assert os.path.basename(d1).startswith("batch_")
    d2 = ana._make_batch_dir()  # same second (or next): must differ
    assert d2 != d1
    assert os.path.isdir(d2)


def test_finish_session_writes_paths_txt(tmp_path, capsys):
    sess = tmp_path / "batch_z"
    sess.mkdir()
    paths = [str(sess / "swing_01.mp4"), str(sess / "swing_02.mp4")]
    ana = _batch_analyzer(tmp_path, batch_dir=str(sess), batch_total=5,
                          saved_paths=list(paths))
    ana._finish_session()
    out = capsys.readouterr().out
    assert "2/5 clips captured" in out
    assert (sess / "paths.txt").read_text().splitlines() == paths


def test_batch_rejects_no_display(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--batch", "5", "--no-display"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2


def test_batch_rejects_zero(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--batch", "0"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2
```

- [ ] 2.2 Run and see them FAIL (`_make_batch_dir`/`batch_count`/`--batch` unknown): `PYTHONPATH=. venv/bin/python -m pytest tests/test_batch_capture.py -q`

- [ ] 2.3 Implement in `golf_swing_analyzer.py`:
  - Class attrs after `metrics_writer = None`: `batch_total = 0`, `batch_dir = None`, `swings_saved = 0`, `saved_paths = None` with a comment explaining the `__new__`-seam convention and the `batch_dir ⇒ saved_paths` invariant.
  - `__init__`: add the `batch_count=0` parameter (after `post_swing_seconds=2` in the signature; Task 1 deferred it); set `self.batch_total = batch_count`, `self.swings_saved = 0`, `self.saved_paths = []`, `self.batch_dir = None`, `self.idle_timeout_s = IDLE_TIMEOUT_SECONDS`, `self._last_detection_time = None`.
  - Rewrite `save_swing_video()`:

```python
    def save_swing_video(self):
        """Save the recorded swing as a video file.

        Batch mode (batch_dir set): sequential names swing_01.mp4, ... in
        the session directory; the counter advances ONLY here, after the
        file is fully written, so an event whose clip never saved (early
        stop) is never counted. Non-batch: timestamped names in output_dir
        (unchanged legacy behavior).
        """
        if not self.recording_frames1 or not self.recording_frames2:
            print("No frames to save")
            return
        if self.batch_dir is not None:
            n = self.swings_saved + 1
            output_path = os.path.join(self.batch_dir, f"swing_{n:02d}.mp4")
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_path = os.path.join(self.output_dir, f"swing_{timestamp}.mp4")
        print(f"Saving swing video to: {output_path}")

        h, w, _ = self.recording_frames1[0].shape
        fourcc = cv2.VideoWriter_fourcc(*'mp4v')
        out = cv2.VideoWriter(output_path, fourcc, self.fps, (w, h))

        for f1, f2 in zip(self.recording_frames1, self.recording_frames2):
            frame = self.combine_frames_side_by_side(f1, f2)
            out.write(frame)
        out.release()

        duration = len(self.recording_frames1) / self.fps
        print(f"Saved swing video: {output_path} ({duration:.2f} seconds, "
              f"{len(self.recording_frames1)} frames)")
        if self.batch_dir is not None:
            # Counter commits after the write, not before: a failed or
            # truncated write must not claim a captured swing.
            self.swings_saved = n
            self.saved_paths.append(output_path)
            print(f"Swing {n}/{self.batch_total} saved")
```

  - Add `_make_batch_dir` and `_finish_session`:

```python
    def _make_batch_dir(self):
        """Create and return output/batch_YYYYMMDD_HHMMSS/ for this session.

        Uniquified on collision: two sessions started in the same second
        (crash, then immediate retry) would otherwise share one directory
        and overwrite each other's swing_NN.mp4.
        """
        base = os.path.join(self.output_dir,
                            f"batch_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        path, suffix = base, 2
        while os.path.exists(path):
            path = f"{base}_{suffix}"
            suffix += 1
        os.makedirs(path)
        return path

    def _finish_session(self):
        """Batch-mode end-of-session summary: console + paths.txt in the
        session directory. Called from run()'s finally, AFTER cleanup(), so
        a clip saved mid-stop is already counted in self.saved_paths."""
        if self.batch_dir is None:
            return
        captured = len(self.saved_paths)
        print(f"\nBatch session complete: {captured}/{self.batch_total} clips captured")
        print(f"Session directory: {self.batch_dir}")
        for p in self.saved_paths:
            print(f"  {p}")
        paths_file = os.path.join(self.batch_dir, "paths.txt")
        with open(paths_file, "w") as f:
            for p in self.saved_paths:
                f.write(p + "\n")
        print(f"Wrote {paths_file}")
```

- [ ] 2.4 Implement in `run_analyzer.py`: `--batch` flag (`type=int, metavar="N"`, help "capture N swings into a per-session directory (forces a display)"); after the `--metrics-frames` check add:

```python
    if args.batch is not None:
        if args.batch < 1:
            parser.error("--batch must be >= 1")
        if args.no_display:
            parser.error("--batch requires a display (status is on-screen)")
```

  and pass `batch_count=args.batch if args.batch is not None else 0` to the `GolfSwingAnalyzer(...)` construction. Batch is orthogonal to `--metrics` (the metrics logging inside `_process_motion` is untouched), so the spec's "compatible with `--metrics`" holds by construction — no interaction handling needed.

- [ ] 2.5 Run the new tests and see them PASS, then the full suite (expect 27 passed, 0 skipped on Linux; the legacy `test_swing_clip_saved_end_to_end` must pass UNCHANGED — batch attrs default off via class-level defaults): `PYTHONPATH=. venv/bin/python -m pytest tests -q`

- [ ] 2.6 Commit via eval `commit` namespace — files: `golf_swing_analyzer.py`, `run_analyzer.py`, `tests/test_batch_capture.py`. Subject: `feat: batch capture plumbing (CLI, session dir, save hook, paths.txt)`.

---

### Task 3: Batch run loop — status, auto-stop, idle backstop, final frame

**Files:**
- Modify: `golf_swing_analyzer.py` (`_process_motion` L281-306; `run()` L339-430; new methods `_batch_stop_reason`, `_show_final_frame` placed before `run()`)
- Test: `tests/test_batch_capture.py` (append)

**Interfaces:**
- Consumes: Task 2 state (`batch_total/swings_saved/saved_paths/batch_dir/idle_timeout_s/_last_detection_time`); `process_frame()` events.
- Produces:
  - `_batch_stop_reason() -> str | None` — `"complete"` (all saved), `"idle"` (no detection event for `idle_timeout_s`), `None` to keep going.
  - `_show_final_frame() -> None` — renders `SWINGS n/N COMPLETE` into the window for 2 s (visual only; not unit-tested).
  - `run()` wiring: forces `display=True` in batch mode, creates session dir, seeds `_last_detection_time`, checks `_batch_stop_reason()` each iteration, replaces the status text with `SWINGS n/N  <MODE>` in batch mode, renders the final frame after the loop, calls `_finish_session()` after `cleanup()` in the finally.
  - `_process_motion()` sets `self._last_detection_time = time.monotonic()` on every detection event.

**Steps:**

- [ ] 3.1 Append these tests to `tests/test_batch_capture.py`:

```python
def _pipeline_analyzer(tmp_path, **attrs):
    """Batch state + the detector/motion/buffer pieces the loop needs."""
    ana = _batch_analyzer(tmp_path, **attrs)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.buffer1 = deque(maxlen=150)
    ana.buffer2 = deque(maxlen=150)
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.frame_count = 0
    ana.last_epoch_frame_count = 0
    ana.metrics_writer = None
    return ana


def _three_burst_frames(seed):
    """660-frame 640x480 stream with bursts at frames 200-229, 400-429 and
    600-629. 170-frame gaps clear SwingDetector's 3 s default cooldown
    (90 frames at 30 fps)."""
    rng = np.random.default_rng(seed)
    base = (100 + rng.integers(0, 10, (480, 640, 3))).astype(np.uint8)
    for i in range(660):
        frame = base.copy()
        if 200 <= i < 230 or 400 <= i < 430 or 600 <= i < 630:
            frame[100:300, 200:400] = 64 if i % 2 == 0 else 224
        yield frame


def _clock(monkeypatch, start=0.0):
    """Deterministic monotonic clock; advance via clock['t']."""
    clock = {"t": float(start)}
    monkeypatch.setattr(gsa.time, "monotonic", lambda: clock["t"])
    return clock


def test_batch_stop_reason(monkeypatch, tmp_path):
    ana = _batch_analyzer(tmp_path, batch_total=5, idle_timeout_s=900.0)
    clock = _clock(monkeypatch)
    ana._last_detection_time = 0.0
    assert ana._batch_stop_reason() is None
    clock["t"] = 890.0
    assert ana._batch_stop_reason() is None
    clock["t"] = 901.0
    assert ana._batch_stop_reason() == "idle"
    ana.swings_saved = 5
    clock["t"] = 100000.0
    assert ana._batch_stop_reason() == "complete"  # complete wins over idle


def test_idle_clock_resets_on_detection_event(monkeypatch, tmp_path):
    # Spec: the idle clock resets on every detection event -- NOT on saved
    # clips -- so an actively swinging user is never timed out.
    ana = _pipeline_analyzer(tmp_path)
    clock = _clock(monkeypatch)
    ana._last_detection_time = None
    for _ in range(200):
        ana._process_motion(0.1)
    assert ana._last_detection_time is None  # no event yet
    clock["t"] = 100.0
    for _ in range(30):
        ana._process_motion(2.5)
    clock["t"] = 200.0
    for _ in range(30):
        ana._process_motion(0.1)  # burst closes -> event fires
    assert len(ana.events) == 1
    assert ana._last_detection_time == 200.0
```

(The 0.1/2.5 energy levels match `test_swing_burst_detected`'s proven burst pattern; `_last_centroid` stays at the class default (0, 0), a stable pivot-in-place.)

```python
def test_run_auto_stops_after_n_clips(monkeypatch, tmp_path):
    # Fake caps, patched GUI, no initialize_cameras: the REAL run() loop
    # must stop after batch_total clips even though the stream carries a
    # third burst (broken auto-stop would save three). duration=10 is a
    # no-hang backstop, not the expected exit.
    ana = _pipeline_analyzer(tmp_path)
    sess = tmp_path / "batch_run"
    sess.mkdir()
    ana.batch_total = 2
    ana.batch_dir = str(sess)
    ana.idle_timeout_s = 900.0
    ana.initialize_cameras = lambda: None
    ana._make_batch_dir = lambda: str(sess)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "waitKey", lambda *a: 0)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    ana.cap1 = _FakeCam(_three_burst_frames(3))
    ana.cap2 = _FakeCam(_three_burst_frames(4))
    ana.run(display=True, duration=10)
    assert sorted(p.name for p in sess.glob("*.mp4")) == ["swing_01.mp4", "swing_02.mp4"]
    assert (sess / "paths.txt").exists()
```

- [ ] 3.2 Run and see them FAIL (`_batch_stop_reason` missing; run() has no batch wiring): `PYTHONPATH=. venv/bin/python -m pytest tests/test_batch_capture.py -q`

- [ ] 3.3 Implement in `golf_swing_analyzer.py`:

  a. `_process_motion`: inside the `if event is not None:` branch, right after `self.events.append(event)`:

```python
            # Idle backstop clock: reset on every detection event -- NOT on
            # saved clips -- so a user who keeps swinging (even while clips
            # are dropping) is never timed out.
            self._last_detection_time = time.monotonic()
```

  b. Add `_batch_stop_reason` and `_show_final_frame` before `run()`:

```python
    def _batch_stop_reason(self):
        """Why should the batch loop stop? None to keep going.

        "complete": all batch_total clips saved. "idle": no detection event
        for idle_timeout_s (the garage backstop; resets on every event in
        _process_motion, not on saved clips).
        """
        if self.swings_saved >= self.batch_total:
            return "complete"
        idle_s = time.monotonic() - self._last_detection_time
        if idle_s > self.idle_timeout_s:
            return "idle"
        return None

    def _show_final_frame(self):
        """Show the final count in the window for 2 s before cleanup closes it."""
        if self.current_frame1 is None or self.current_frame2 is None:
            return
        frame = self.combine_frames_side_by_side(self.current_frame1.copy(),
                                                 self.current_frame2.copy())
        text = f"SWINGS {self.swings_saved}/{self.batch_total} COMPLETE"
        cv2.putText(frame, text, (10, 30), cv2.FONT_HERSHEY_SIMPLEX, 1,
                    (0, 255, 255), 2)
        cv2.imshow("Golf Swing Analyzer", frame)
        cv2.waitKey(2000)
```

  c. `run()` wiring:
  - After `hb_base_time = self.epoch_time` (before `try:`), add:

```python
        if self.batch_total > 0:
            # Spec: batch status is on-screen; run_analyzer.py already
            # rejects --batch with --no-display, so forcing display here is
            # belt-and-suspenders for direct API callers.
            display = True
            self.batch_dir = self._make_batch_dir()
            self._last_detection_time = time.monotonic()
            print(f"Batch mode: capturing {self.batch_total} swings -> {self.batch_dir}")
```

  - Inside the loop, immediately after the deadline break block:

```python
                # Batch end conditions (checked after the deadline so an
                # explicit duration still ends the session on its own terms).
                if self.batch_total > 0:
                    reason = self._batch_stop_reason()
                    if reason is not None:
                        print(f"Batch session {reason}; stopping.")
                        break
```

  - In the display branch, replace the status text computation:

```python
                        if self.batch_total > 0:
                            mode = "RECORDING" if self.is_recording else "MONITORING"
                            status = f"SWINGS {self.swings_saved}/{self.batch_total}  {mode}"
                        else:
                            status = "RECORDING" if self.is_recording else "MONITORING"
```

  - After the `while` loop (still inside `try:`), add:

```python
            if self.batch_total > 0 and display:
                self._show_final_frame()
```

  - Change the `finally:` block to:

```python
        finally:
            self.cleanup()
            # Summary AFTER cleanup so a clip saved mid-stop (q / Ctrl-C /
            # idle) is already counted in saved_paths.
            if self.batch_total > 0:
                self._finish_session()
```

- [ ] 3.4 Run the new tests and see them PASS, then the full suite (expect 30 passed, 0 skipped): `PYTHONPATH=. venv/bin/python -m pytest tests -q`

- [ ] 3.5 Commit via eval `commit` namespace — files: `golf_swing_analyzer.py`, `tests/test_batch_capture.py`. Subject: `feat: batch run loop (status, auto-stop, idle backstop, final frame)`.

---

### Task 4: Launcher, sync list, README

**Files:**
- Create: `run_batch.bat` (repo root)
- Modify: `scripts/push_to_win.sh` (sync list L22-25)
- Modify: `README.md` (Usage section; Project Structure tree)
- Test: none new (launcher is cmd glue; verified by sync + content check on the laptop; first real run is the garage session, which the user drives)

**Interfaces:**
- Consumes: `run_analyzer.py --batch 5`; `venv\Scripts\python.exe` (fallback: PATH `python`).
- Produces: double-clickable session launcher; `run_batch.bat` in the Windows sync list; README batch documentation.

**Steps:**

- [ ] 4.1 Create `run_batch.bat` (relative paths so it survives moves, per spec):

```bat
@echo off
rem Batch capture session: cd to this repo, prefer the local venv, capture
rem 5 swings, then report clip paths at session end. pause keeps the console
rem summary visible before the window closes.
cd /d "%~dp0"
set "PYTHON=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON%" set "PYTHON=python"
"%PYTHON%" run_analyzer.py --batch 5
pause
```

- [ ] 4.2 Add `run_batch.bat` to the sync list in `scripts/push_to_win.sh` (append to the file list in the `tar czf -` invocation, keeping the `__pycache__`/`*.pyc`/`.pytest_cache` excludes intact).

- [ ] 4.3 Add a `### Batch Capture Mode` subsection under Usage in `README.md`: double-click `run_batch.bat`; captures 5 swings into `output\batch_<timestamp>\swing_01.mp4 …`; on-screen `SWINGS n/5`; end summary on console + `paths.txt`; early stop via `q` or Ctrl-C (in-progress clip still saved); 15-minute idle backstop. Add `run_batch.bat` to the Project Structure tree.

- [ ] 4.4 Commit via eval `commit` namespace — files: `run_batch.bat`, `scripts/push_to_win.sh`, `README.md`. Subject: `feat: run_batch.bat launcher + sync list + README batch docs`.

- [ ] 4.5 Sync and verify on the laptop:
  - `scripts/push_to_win.sh`
  - `ssh -o BatchMode=yes drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && dir /b run_batch.bat && type run_batch.bat && if exist venv\Scripts\python.exe echo VENV_OK"`
  - Expect the file listed, its content echoed, `VENV_OK`.
  - Windows parity: `ssh -o BatchMode=yes drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && venv\Scripts\python -m pytest tests -q"` → expect 29 passed, 1 skipped.
  - Do NOT run `run_batch.bat` over ssh (display mode; Session 0 isolation). The first real run is the garage session, driven by the user — report this as the remaining manual acceptance step.

---

## Verification summary

- After Task 1: Linux 21 passed + 0 skipped; laptop headless run prints measured capabilities and `Composite fps: 30.x (faster camera); slower camera threaded @ 14.x fps`.
- After Task 2: Linux 27 passed + 0 skipped; legacy e2e test unchanged and passing.
- After Task 3: Linux 30 passed + 0 skipped; run-loop auto-stop proven with fake caps.
- After Task 4: Windows parity 29 passed + 1 skipped; `run_batch.bat` present and correct on the laptop; user smoke test at the garage session.

## Handoff

Resolved 2026-12-24:
- **Execution method: Native** (user: "native is fine") — all tasks implemented in this session; one fresh reviewer at the end.
- **fps strategy: Option B** (user choice) — per-camera adoption; composite at the faster camera's measured rate; slower camera backgrounded on a thread. This plan reflects Option B end-to-end.
- The garage session itself is the remaining manual acceptance step: the user drives `run_batch.bat` on the laptop.
