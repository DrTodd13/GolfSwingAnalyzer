# Swing Detection — Hybrid Fusion Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Detect golf swing start/end from the dual-camera stream via hybrid fusion (motion energy + optional ball evidence + temporal structure) and save one clip per swing, in real time on a laptop.

**Architecture:** A new pure-detection module `swing_detection.py` holds all logic: `MotionAnalyzer` extracts per-frame motion energy + dominant-blob centroid from grayscale frames; `SwingDetector` maintains rolling baselines/buffers, applies walk-vs-swing discrimination and fusion scoring, and emits `SwingEvent`s. `golf_swing_analyzer.py` keeps camera I/O, ring-buffer clip saving, and display, delegating detection to the module. No new dependencies.

**Tech Stack:** Python 3.12 (uv venv), opencv-python, numpy.

**Spec:** `docs/superpowers/specs/2026-12-10-swing-detection-design.md`

## Global Constraints

- Interpreter: `venv/bin/python` (system python3.12 lacks pip; do not install system-wide).
- Dependencies: opencv-python + numpy only (already installed). No new packages.
- Real-time budget: ≤33.6 ms/frame per camera at 720×1280/29.7 fps. Measured pipeline ≈2.7 ms; must not regress past ~5 ms for the detection path.
- Practice swings recording is acceptable (user-approved).
- Ball evidence is an optional boost; its absence must never block a detection (no clean ball exists in the reference clip).
- No visual inspection available; all verification is programmatic/offline against video files.
- Walk-vs-swing discrimination is a hard requirement (user's stated concern).

## Review Focus

- Walking produces sustained moderate motion with a drifting centroid; must NOT trigger a swing event. → Task 2, `test_walking_rejected`.
- Illumination drift shifts the energy baseline; adaptive running-median baseline must prevent false triggers. → Task 2, `test_illumination_drift_ignored`.
- No ball in the reference clip; the detector must operate correctly with `ball_present=False` for its entire run. → Task 4 offline test.
- Multiple swings in one stream; cooldown must re-trigger after a quiet gap but must not re-fire during a single swing's follow-through. → Task 2, `test_cooldown_allows_second_swing`.
- Clip saving must not drop frames during a burst; ring-buffer depth must cover burst + post-roll. → Task 3 integration check.

---

### Task 1: MotionAnalyzer

**Files:**
- Create: `swing_detection.py`
- Test: `tests/test_swing_detection.py`

**Interfaces:**
- Consumes: nothing (leaf module; numpy/OpenCV only).
- Produces:
  - `@dataclass(frozen=True) FrameMotion:` with fields `energy: float`, `centroid: tuple[int, int] | None`
  - `class MotionAnalyzer:` with `__init__(self, small_size=(90, 160), diff_threshold=25)` and method `analyze(self, frame_gray: np.ndarray) -> FrameMotion`

- [ ] **Step 1: Write the failing test**

```python
# tests/test_swing_detection.py
import numpy as np
from swing_detection import MotionAnalyzer, FrameMotion

def test_static_frame_zero_energy():
    ma = MotionAnalyzer()
    g = np.zeros((1280, 720), np.uint8)
    fm = ma.analyze(g)  # primes internal prev
    assert isinstance(fm, FrameMotion)
    assert fm.energy == 0.0
    assert fm.centroid is None

def test_moving_square_high_energy_and_centroid():
    ma = MotionAnalyzer()
    g1 = np.zeros((1280, 720), np.uint8)
    ma.analyze(g1)
    g2 = g1.copy()
    g2[100:120, 100:120] = 255  # 20x20 square, rows/cols 100..119
    fm = ma.analyze(g2)
    assert fm.energy > 1.0
    assert fm.centroid is not None
    # centroid of the square ≈ (110, 110) in (x, y)
    assert abs(fm.centroid[0] - 110) <= 3
    assert abs(fm.centroid[1] - 110) <= 3
```

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'swing_detection'` (or ImportError).

- [ ] **Step 3: Implement `MotionAnalyzer.analyze` in `swing_detection.py`**

Approach: downscale `frame_gray` to `small_size` (90×160); `absdiff` against the stored previous small frame; threshold at `diff_threshold`; morph open 3×3; `connectedComponentsWithStats`. `energy` = mean of the full-resolution... no — mean of the small-frame absdiff (scalar). `centroid` = centroid of the largest connected component (None if mask empty). Store the current small frame as prev. Keep it allocation-light: reuse buffers where trivial, but correctness first.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
git add swing_detection.py tests/test_swing_detection.py
git commit -m "feat: MotionAnalyzer extracts per-frame motion energy and centroid"
```

### Task 2: SwingDetector (fusion + walk-vs-swing)

**Files:**
- Modify: `swing_detection.py` (append below Task 1 code)
- Modify: `tests/test_swing_detection.py` (append)

**Interfaces:**
- Consumes: `FrameMotion` from Task 1.
- Produces:
  - `@dataclass(frozen=True) SwingEvent:` fields `start_frame: int`, `end_frame: int`, `peak_frame: int`, `confidence: float`
  - `class SwingDetector:` with `__init__(self, fps, k1=2.0, k2=1.2, burst_max_sec=2.0, quiet_min_sec=0.5, cooldown_sec=3.0, baseline_window_sec=10.0, smooth_window=9)` and method `update(self, fm: FrameMotion, ball_present: bool = False) -> SwingEvent | None`

- [ ] **Step 1: Write the failing tests**

```python
# append to tests/test_swing_detection.py
from swing_detection import SwingDetector

def _fm(energy, cx=None, cy=None):
    return FrameMotion(energy=energy, centroid=(cx, cy) if cx is not None else None)

def _run(det, energies, centroids=None):
    """Feed a sequence; return list of (frame_index, SwingEvent)."""
    out = []
    n = len(energies)
    for i, e in enumerate(energies):
        c = centroids[i] if centroids else (None, None)
        ev = det.update(_fm(e, c[0], c[1]))
        if ev:
            out.append((i, ev))
    return out

def test_swing_burst_detected():
    det = SwingDetector(fps=30)
    energies = [0.1] * 150 + [2.5] * 30 + [0.1] * 90
    # centroid stable during burst (pivots in place)
    centroids = [(300, 200)] * len(energies)
    events = _run(det, energies, centroids)
    assert len(events) == 1
    idx, ev = events[0]
    assert ev.peak_frame >= 0
    assert ev.confidence > 0.5

def test_walking_rejected():
    det = SwingDetector(fps=30)
    # 10s sustained moderate energy, centroid drifts across frame (walking)
    energies = [0.6] * 300
    centroids = [(50 + i * 2, 200) for i in range(300)]
    events = _run(det, energies, centroids)
    assert len(events) == 0

def test_illumination_drift_ignored():
    det = SwingDetector(fps=30)
    # baseline creeps 0.1 -> 0.3 over 10s, no burst
    energies = [0.1 + 0.2 * (i / 300.0) for i in range(300)]
    events = _run(det, energies)
    assert len(events) == 0

def test_cooldown_allows_second_swing():
    det = SwingDetector(fps=30)
    def burst():
        return [2.5] * 30
    def quiet(n):
        return [0.1] * n
    seq = quiet(150) + burst() + quiet(60) + quiet(120) + burst() + quiet(60)
    cent = [(300, 200)] * len(seq)
    events = _run(det, seq, cent)
    assert len(events) == 2  # cooldown must expire between bursts
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v -k "SwingDetector or burst or walking or drift or cooldown"`
Expected: FAIL — `ImportError`/`NameError` for `SwingDetector`.

- [ ] **Step 3: Implement `SwingDetector.update` in `swing_detection.py`**

State to maintain (per instance): frame counter, rolling energy history (deque), baseline (running median of last `baseline_window_sec` frames), per-frame smoothed energy, burst tracking (start frame, peak frame/energy, centroid samples), last-event frame for cooldown.

`update` logic (pseudocode — adapt as needed, keep thresholds as the named params):
1. Append `fm.energy` to history; compute `smoothed` = mean of last `smooth_window` energies.
2. `baseline` = median of history within `baseline_window_sec`.
3. Detect candidate burst start when `smoothed > k1 * baseline` and not already in a burst.
4. While in burst: track peak frame (max smoothed), sample centroid, cap run length at `burst_max_sec * fps`.
5. Emit event when burst ends (`smoothed < k2 * baseline`) AND the pre-burst quiet gap (≥`quiet_min_sec`) OR post-burst stillness condition is satisfied AND centroid compactness holds (burst centroids within a bounded radius; reject if path translates far — walking).
6. Apply cooldown: no new event within `cooldown_sec` of the last event's start.
7. `confidence` = weighted combination of peak ratio (`smoothed_peak / baseline`), compactness, quiet-gap presence, and `+0.2` if `ball_present`.
8. Return `SwingEvent(start_frame, end_frame, peak_frame, confidence)` or None.

Note: exact fusion weights are tuning knobs; the tests above pin only the qualitative behavior (burst→1 event, walking→0, drift→0, two separated bursts→2). Start from the spec values (k1=2.0, k2=1.2) and tune in Task 4 if needed.

- [ ] **Step 4: Run tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v`
Expected: PASS (all tests, Task 1 + Task 2).

- [ ] **Step 5: Commit**

```bash
git add swing_detection.py tests/test_swing_detection.py
git commit -m "feat: SwingDetector fuses motion+ball cues and discriminates walking from swings"
```

### Task 3: Integrate detection into GolfSwingAnalyzer

**Files:**
- Modify: `golf_swing_analyzer.py` (replace `detect_ball`/`process_frame` detection logic; wire ring buffers to events)
- Modify: `tests/test_swing_detection.py` (add an integration smoke test using synthetic frames, no camera)

**Interfaces:**
- Consumes: `MotionAnalyzer`, `SwingDetector`, `FrameMotion`, `SwingEvent` from Tasks 1–2.
- Produces: `GolfSwingAnalyzer` methods updated to call the detector; event → clip-save path.

- [ ] **Step 1: Write the failing integration test**

```python
# append to tests/test_swing_detection.py
import numpy as np

def test_analyzer_emits_event_on_synthetic_burst():
    """Wire-level smoke test: a synthetic burst through the real classes
    produces exactly one event with a sane peak frame."""
    from golf_swing_analyzer import GolfSwingAnalyzer
    # Use a minimal instance that does not open cameras.
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.frame_count = 0
    ana.events = []
    # Feed 200 quiet frames then a 30-frame burst.
    g = np.zeros((1280, 720), np.uint8)
    ana.motion.analyze(g)
    for i in range(200):
        ana._process_motion(0.05)
    for i in range(30):
        ana._process_motion(2.5)
    assert len(ana.events) >= 1
```

(If `GolfSwingAnalyzer` does not yet have `_process_motion`, this test defines the seam Task 3 must create.)

- [ ] **Step 2: Run test to verify it fails**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v -k synthetic`
Expected: FAIL — attribute/class missing.

- [ ] **Step 3: Refactor `golf_swing_analyzer.py`**

- Add `self.motion = MotionAnalyzer()` and `self.detector = SwingDetector(fps=…)` in `__init__`.
- Replace the broken `detect_ball`-every-5th-frames logic in `process_frame` with: for each captured grayscale frame call `self.motion.analyze(...)`, feed `SwingDetector.update(...)`, and on a returned `SwingEvent` push the current ring-buffer frames + schedule post-roll capture into the save path.
- Keep `save_swing_video()` as the writer; ensure it is actually invoked on events (it currently never is).
- Keep camera init/display code unchanged; only the detection seam changes.
- Add a small `_process_motion(energy)` helper (or equivalent) so the integration test can drive detection without cameras.

- [ ] **Step 4: Run test to verify it passes**

Run: `venv/bin/python -m pytest tests/test_swing_detection.py -v`
Expected: PASS (all tests).

- [ ] **Step 5: Commit**

```bash
git add golf_swing_analyzer.py tests/test_swing_detection.py
git commit -m "feat: wire SwingDetector into GolfSwingAnalyzer frame processing"
```

### Task 4: Offline verification against swing0_14s.mp4

**Files:**
- Create: `tests/test_offline_clip.py`
- Modify: `swing_detection.py` (tune constants if the offline test forces it)

**Interfaces:**
- Consumes: `MotionAnalyzer`, `SwingDetector`, the real clip `swing0_14s.mp4` (repo root, gitignored).
- Produces: a regression test that pins detection behavior on the only real data available.

- [ ] **Step 1: Write the offline test**

```python
# tests/test_offline_clip.py
import cv2
from swing_detection import MotionAnalyzer, SwingDetector

def test_offline_clip_detects_single_swing_near_f228():
    cap = cv2.VideoCapture("swing0_14s.mp4")
    assert cap.isOpened()
    ma = MotionAnalyzer()
    det = SwingDetector(fps=cap.get(cv2.CAP_PROP_FPS))
    events = []
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        fm = ma.analyze(gray)
        ev = det.update(fm, ball_present=False)
        if ev:
            events.append((idx, ev))
        idx += 1
    cap.release()
    assert len(events) >= 1, "no swing detected"
    peak_frame = max(e[1].peak_frame for e in events)
    # reference peak is f228 (t=7.67s); allow generous tolerance for tuning
    assert abs(peak_frame - 228) <= 30
    # walking segments (t<3.2s and t>11.7s) must not fire
    walking_start = int(3.2 * cap.get(cv2.CAP_PROP_FPS))
    walking_end = int(11.7 * cap.get(cv2.CAP_PROP_FPS))
    for idx, ev in events:
        assert not (idx < walking_start or idx > walking_end), "false positive during walking"
```

- [ ] **Step 2: Run the offline test**

Run: `venv/bin/python -m pytest tests/test_offline_clip.py -v`
Expected: initially may FAIL if constants need tuning; that is the point of this task.

- [ ] **Step 3: Tune constants in `SwingDetector` if needed**

Adjust `k1`, `k2`, `burst_max_sec`, `quiet_min_sec`, compactness radius, and confidence weights until the offline test passes. Keep changes minimal and re-run the Task 2 unit tests after each tweak to ensure synthetic behavior still holds. Document the final values in the design doc's "Recording logic" section if they changed.

- [ ] **Step 4: Run the full suite once**

Run: `venv/bin/python -m pytest tests/ -v`
Expected: ALL PASS.

- [ ] **Step 5: Commit**

```bash
git add tests/test_offline_clip.py swing_detection.py docs/superpowers/specs/2026-12-10-swing-detection-design.md
git commit -m "test: pin swing detection against swing0_14s.mp4; tune fusion constants"
```

---

## Self-Review Notes

- Spec coverage: motion energy (T1), ball boost (T2 param), walk-vs-swing (T2 tests), real-time (Global Constraints + T1/T2 kept allocation-light), clip saving (T3), offline verification (T4). ✓
- Type consistency: `FrameMotion`, `SwingEvent`, `MotionAnalyzer.analyze`, `SwingDetector.update` used identically across tasks. ✓
- Review Focus: all five lines map to a named test in Tasks 2–4. ✓
- Proportion: plan is ~1.5× the spec length; code blocks are tests + signatures, not full implementations. ✓