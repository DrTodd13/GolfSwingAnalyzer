# Manual Swing Capture Tool — Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add a keypress-driven capture mode that saves 5 s clips (2 s pre + 3 s post) labeled good/bad into a per-session directory, with a per-frame motion sidecar, so the user can build a labeled swing/non-swing dataset.

**Architecture:** Capture is a new mode on the existing `GolfSwingAnalyzer` (no new class), reusing `initialize_cameras`, `combine_frames_side_by_side`, `buffer1/2`, `cleanup`, and the `_make_batch_dir`/`_begin`/`_advance`/save pattern. `process_frame()` gains a backward-compatible `detect=False` seam so capture reuses its ingest+motion+metrics path without the detector. The label is the keypress; no detection runs.

**Tech Stack:** Python 3, OpenCV (cv2), numpy, pytest. Existing modules: `golf_swing_analyzer.py`, `swing_detection.py` (MotionAnalyzer), `metrics_writer.py` (MetricsWriter), `run_analyzer.py` (argparse CLI), `config.py` (read-only).

**Spec:** `docs/superpowers/specs/2026-12-26-manual-capture-tool-design.md`

## Global Constraints

- **No vision / headless verification.** Verify numerically with fake cameras; never run a full batch or open GUI windows over SSH. Real-hardware `--capture` runs happen on the laptop (the user runs it).
- **`config.py` is laptop-owned.** Never modify or sync it. Read its values (`BUFFER_SECONDS=3`, `FPS=30`, `OUTPUT_DIR="output"`) but do not change them.
- **No calibration, no club/ball tracking.** Camera position shifts between sessions; the club head may be invisible. Capture raw video + front-camera motion only.
- **Commit scope.** Never commit untracked `runs/`, `docs/superpowers/plans/`, `.superpowers/`, `output/`. Commit only via the eval `commit` namespace (`d = await commit.draft()`; `await d.only(*globs)`; `await d.commit(subject, [body])`), then `git push` separately. Never `git add`/`git commit` directly.
- **Commit subject.** This is a capture feature (not a detection change): use `capture: <imperative>`.
- **Window is fixed.** 2 s pre + 3 s post = 5 s. Constants, not CLI flags, for v1.

## Review Focus

Failure modes the spec implies that no single happy-path test exercises:

1. **Keypress before the pre-roll buffer is full** (user labels early in the session, buffer holds < 2 s). Expect: the clip saves with whatever pre-roll exists — no crash, no empty-file error. → pinned in Task 2 (`test_capture_begin_trims_partial_buffer`).
2. **A second keypress lands while a post-roll is already capturing** (user double-taps). Expect: the guard ignores it; one clip, no interleaved frames. → pinned in Task 2 (`test_capture_begin_ignored_while_capturing`).
3. **The stream ends mid post-roll** (camera drop, Ctrl-C, `q`). Expect: the partial clip is still written and labeled (mirrors batch's cleanup-saves-partial behavior), so a near-miss press isn't lost. → pinned in Task 3 (`test_run_capture_saves_partial_clip_on_stream_end`).
4. **`--capture` combined with `--no-display`.** Labeling needs the live feed. Expect: the CLI rejects it (exit 2), like `--batch --no-display`. → pinned in Task 3 (`test_capture_rejects_no_display`).
5. **Multiple clips in one session.** Expect: independent `good_NN`/`bad_NN` counters and one valid JSON line per clip in `labels.jsonl`. → pinned in Task 2 (`test_save_capture_clip_counts_and_labels`).

---

### Task 1: Capture constants + key-action mapping

**Files:**
- Modify: `golf_swing_analyzer.py` (module constants near the top; one new method on `GolfSwingAnalyzer`)
- Test: `tests/test_capture.py` (create)

**Interfaces:**
- Consumes: nothing.
- Produces:
  - `CAPTURE_PRE_ROLL_SECONDS = 2`, `CAPTURE_POST_ROLL_SECONDS = 3` (module-level in `golf_swing_analyzer`).
  - `GolfSwingAnalyzer._capture_key_action(key: int) -> str | None` — maps the `waitKey() & 0xFF` ord value: `ord('s')→'good'`, `ord('n')→'bad'`, `ord('q')→'quit'`, anything else `→ None`. Pure; no cv2/buffer access.

- [ ] **Step 1: Write the failing test**

```python
# tests/test_capture.py
import golf_swing_analyzer as gsa

def test_capture_key_action_maps_s_n_q():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(ord('s')) == 'good'
    assert ana._capture_key_action(ord('n')) == 'bad'
    assert ana._capture_key_action(ord('q')) == 'quit'

def test_capture_key_action_ignores_other_keys():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(27) is None   # ESC
    assert ana._capture_key_action(ord('x')) is None
    assert ana._capture_key_action(-1) is None   # no key (waitKey returns -1)
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/test_capture.py -v`
Expected: FAIL — `AttributeError: 'GolfSwingAnalyzer' object has no attribute '_capture_key_action'`.

- [ ] **Step 3: Implement**

In `golf_swing_analyzer.py`: add the two module constants right after the imports/existing constants. Add `_capture_key_action(self, key)` as a small dict-or-if mapping returning `'good'`/`'bad'`/`'quit'`/`None`. No side effects; do not touch buffers or cv2.

- [ ] **Step 4: Run test to verify it passes**

Run: `pytest tests/test_capture.py -v`
Expected: PASS (2 tests).

- [ ] **Step 5: Commit**

```bash
# via eval commit namespace
d.only("golf_swing_analyzer.py", "tests/test_capture.py")
d.commit("capture: add key-action mapping and roll constants", ["- 2s pre / 3s post constants", "- _capture_key_action maps s/n/q"])
```

---

### Task 2: Capture clip lifecycle (dir, begin, advance, save, labels)

**Files:**
- Modify: `golf_swing_analyzer.py` (`__init__` capture state; four new methods)
- Test: `tests/test_capture.py` (extend)

**Interfaces:**
- Consumes: Task 1's `_capture_key_action` (not called here, but same class); existing `buffer1/buffer2`, `current_frame1/2`, `recording_frames1/2`, `combine_frames_side_by_side`, `fps`, `output_dir`, `roi_box`, `screen_width`.
- Produces (all on `GolfSwingAnalyzer`):
  - `__init__` sets: `capture_dir = None`, `capture_good = 0`, `capture_bad = 0`, `is_capturing = False`, `capture_label = None`, `capture_post_remaining = 0`, `_capture_start_frame = None`, `_capture_end_frame = None`.
  - `_make_capture_dir() -> str` — creates `output/capture_YYYYMMDD_HHMMSS/`, uniquified on collision (mirror `_make_batch_dir`). Returns the path.
  - `_capture_begin(label: str) -> None` — if `is_capturing`: return (ignore). Snapshot pre-roll: `recording_frames1 = list(self.buffer1)[-pre:]`, same for 2, where `pre = int(CAPTURE_PRE_ROLL_SECONDS * self.fps)`. Set `is_capturing = True`, `capture_label = label`, `capture_post_remaining = int(CAPTURE_POST_ROLL_SECONDS * self.fps)`. Record `self._capture_start_frame = max(0, self.frame_count - pre)` — the global index of the clip's first frame; `max(0,·)` clamps a buffer that has not yet filled 2 s.
  - `_capture_advance() -> None` — append `current_frame1.copy()`/`current_frame2.copy()` to `recording_frames1/2`; decrement `capture_post_remaining`; when `<= 0`: call `_save_capture_clip()` and set `is_capturing = False`.
  - `_save_capture_clip() -> None` — write `recording_frames1/2` (combined, via `combine_frames_side_by_side` + `cv2.VideoWriter` mp4v) to `capture_dir/good_NN.mp4` or `bad_NN.mp4` (counter per `capture_label`, incremented only after the write, like `save_swing_video`). Compute `frames = len(self.recording_frames1)` and `end_frame = self._capture_start_frame + frames - 1` so a stream that ends mid post-roll reports its true length. Append one JSON line to `capture_dir/labels.jsonl`. Reset `recording_frames1/2 = []`.

**labels.jsonl line schema** (one per clip):
```json
{"file": "good_01.mp4", "label": "good", "t_press": 41.13, "pre_roll_s": 2.0,
 "post_roll_s": 3.0, "frames": 150, "fps": 30.0,
 "start_frame": 1174, "end_frame": 1323}
```
`start_frame`/`end_frame` are global indices into `features.jsonl` (Task 3), so a clip's motion features join by `[start_frame, end_frame]`.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_capture.py (append)
import json, os
from collections import deque
import numpy as np
import golf_swing_analyzer as gsa

def _capture_analyzer(tmp_path, **attrs):
    """__new__-built instance with the capture state the methods need."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.fps = 30
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)
    ana.screen_width = 1280
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.frame_count = 0
    ana.capture_dir = None
    ana.capture_good = 0
    ana.capture_bad = 0
    ana.is_capturing = False
    ana.capture_label = None
    ana.capture_post_remaining = 0
    ana._capture_start_frame = None
    ana._capture_end_frame = None
    for k, v in attrs.items():
        setattr(ana, k, v)
    return ana

def test_make_capture_dir_unique_on_collision(tmp_path):
    ana = _capture_analyzer(tmp_path)
    d1 = ana._make_capture_dir()
    assert os.path.basename(d1).startswith("capture_")
    d2 = ana._make_capture_dir()  # same second: must differ
    assert d2 != d1 and os.path.isdir(d2)

def test_capture_begin_trims_partial_buffer(tmp_path):
    # Buffer holds only 30 frames (< the 60-frame 2s pre-roll): the clip
    # saves what exists instead of crashing or writing empty.
    ana = _capture_analyzer(tmp_path)
    sess = ana._make_capture_dir()
    ana.capture_dir = sess
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.buffer1 = deque([frame] * 30, maxlen=90)
    ana.buffer2 = deque([frame] * 30, maxlen=90)
    ana.frame_count = 30
    ana._capture_begin("good")
    assert ana.is_capturing
    assert len(ana.recording_frames1) == 30  # all available pre-roll

def test_capture_begin_ignored_while_capturing(tmp_path):
    ana = _capture_analyzer(tmp_path)
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.buffer1 = deque([frame] * 60, maxlen=90)
    ana.buffer2 = deque([frame] * 60, maxlen=90)
    ana._capture_begin("good")
    first = list(ana.recording_frames1)
    ana._capture_begin("bad")  # double-tap during post-roll
    assert ana.capture_label == "good"  # still the first label
    assert ana.recording_frames1 == first  # no second snapshot

def test_save_capture_clip_counts_and_labels(tmp_path):
    ana = _capture_analyzer(tmp_path)
    sess = ana._make_capture_dir()
    ana.capture_dir = sess
    frame = np.full((480, 640, 3), 100, np.uint8)
    ana.recording_frames1 = [frame] * 150
    ana.recording_frames2 = [frame] * 150
    ana.capture_label = "good"
    ana._save_capture_clip()
    ana.capture_label = "bad"
    ana._save_capture_clip()
    ana.capture_label = "good"
    ana._save_capture_clip()
    assert sorted(os.path.basename(p) for p in os.listdir(sess) if p.endswith(".mp4")) \
        == ["bad_01.mp4", "good_01.mp4", "good_02.mp4"]
    lines = [json.loads(l) for l in open(os.path.join(sess, "labels.jsonl"))]
    assert [r["label"] for r in lines] == ["good", "bad", "good"]
    assert [r["file"] for r in lines] == ["good_01.mp4", "bad_01.mp4", "good_02.mp4"]
    assert all(r["frames"] == 150 for r in lines)
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_capture.py -v -k "make_capture_dir or capture_begin or save_capture_clip"`
Expected: FAIL — missing methods.

- [ ] **Step 3: Implement**

Add the `__init__` capture-state assignments and the four methods. `_make_capture_dir` copies `_make_batch_dir`'s uniquify loop with the `capture_` prefix. `_capture_begin`/`_capture_advance` mirror `_begin_swing_recording`/`_advance_swing_recording` (copy current frames so the display path's in-place rectangle drawing can't corrupt the clip). `_save_capture_clip` mirrors `save_swing_video`'s VideoWriter block but names `good_NN`/`bad_NN` from per-label counters and appends the labels.jsonl line; commit the counter only after `out.release()` succeeds.

- [ ] **Step 4: Run tests to verify they pass**

Run: `pytest tests/test_capture.py -v`
Expected: PASS (all tests, including Task 1's).

- [ ] **Step 5: Commit**

```bash
d.only("golf_swing_analyzer.py", "tests/test_capture.py")
d.commit("capture: add clip lifecycle with good/bad naming and labels.jsonl",
         ["- _make_capture_dir/_capture_begin/_capture_advance/_save_capture_clip",
          "- per-label counters; labels.jsonl one line per clip"])
```

---

### Task 3: `run_capture()` loop, `detect=False` seam, and `--capture` CLI

**Files:**
- Modify: `golf_swing_analyzer.py` (`process_frame` seam; `run_capture` method)
- Modify: `run_analyzer.py` (`--capture` flag)
- Test: `tests/test_capture.py` (extend); mirror `tests/test_batch_capture.py::test_run_auto_stops_after_n_clips`

**Interfaces:**
- Consumes: Task 1/2 methods; `process_frame(detect=True)` (new default-preserving param); `MotionAnalyzer`; `MetricsWriter`; `initialize_cameras`, `cleanup`, `combine_frames_side_by_side`, `_read_frame`.
- Produces:
  - `GolfSwingAnalyzer.process_frame(self, detect=True) -> bool` — when `detect=False`, skip `_process_motion` and the `_begin/_advance_swing_recording` calls; keep read/buffer/current_frame/motion-analyze/metrics-write. Existing callers (run) unaffected.
  - `GolfSwingAnalyzer.run_capture(self, duration=None) -> None` — the capture loop; forces display; creates `capture_dir` via `_make_capture_dir()`; opens `MetricsWriter(capture_dir/features.jsonl, frames=True)`; per iteration ingests via `process_frame(detect=False)`, displays, reads `waitKey`, dispatches via `_capture_key_action`; `finally` saves a partial clip if `is_capturing`, closes the writer, `cleanup()`.

**`run_capture` loop shape** (mirror `run()`, detection replaced by keypress):
```
self.capture_dir = self._make_capture_dir(); display forced True
self.metrics_writer = MetricsWriter(features_path, frames=True)
initialize_cameras()
while True:
    if not process_frame(detect=False): break
    frame_count += 1
    deadline check (if duration)
    display: combine + status overlay ("GOOD x  BAD y   s=swing n=non-swing q=quit") + imshow
    key = waitKey(1) & 0xFF; action = _capture_key_action(key)
    if action == 'quit': break
    if action in ('good','bad'): _capture_begin(action)   # do NOT advance this iteration
    elif is_capturing: _capture_advance()
finally:
    if is_capturing: _save_capture_clip()   # partial clip on early stop
    metrics_writer.close(); cleanup()
    print summary (good/bad counts, dir, labels.jsonl path)
```

Note the ordering that prevents a duplicated frame: `_capture_begin` snapshots the buffer *including* the current frame, and the iteration that begins capture does **not** call `_capture_advance`; post-roll starts the next iteration.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_capture.py (append)
import cv2
from test_swing_detection import _FakeCam, _synthetic_frames

def _scripted_waitkey(trigger_at, key=ord('s')):
    """waitKey stand-in: returns `key` on iteration `trigger_at`, else 0."""
    state = {"i": 0}
    def waitkey(*a):
        i = state["i"]; state["i"] += 1
        return key if i == trigger_at else 0
    return waitkey

def test_run_capture_saves_labeled_clips(tmp_path, monkeypatch):
    ana = _capture_analyzer(tmp_path)
    monkeypatch.setattr(ana, "initialize_cameras", lambda: None)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr(cv2, "waitKey", _scripted_waitkey(trigger_at=80))
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(7)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(8)))
    ana.run_capture()
    names = sorted(os.path.basename(p) for p in os.listdir(ana.capture_dir) if p.endswith(".mp4"))
    assert names == ["good_01.mp4"]
    rec = json.loads(open(os.path.join(ana.capture_dir, "labels.jsonl")).readline())
    assert rec["label"] == "good" and rec["frames"] == 150
    feats = [json.loads(l) for l in open(os.path.join(ana.capture_dir, "features.jsonl"))]
    assert feats and all("energy" in f for f in feats[:5])

def test_run_capture_saves_partial_clip_on_stream_end(tmp_path, monkeypatch):
    # Stream ends before the 3s post-roll completes: the partial clip must
    # still be written and labeled.
    ana = _capture_analyzer(tmp_path)
    monkeypatch.setattr(ana, "initialize_cameras", lambda: None)
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda: None)
    monkeypatch.setattr(cv2, "waitKey", _scripted_waitkey(trigger_at=80))
    short = list(_synthetic_frames(np.random.default_rng(9)))
    ana.cap1 = _FakeCam(iter(short[:100]))   # ends mid post-roll
    ana.cap2 = _FakeCam(iter(short[:100]))
    ana.run_capture()
    names = [p.name for p in os.listdir(ana.capture_dir) if p.endswith(".mp4")]
    assert len(names) == 1  # partial clip saved, not zero

def test_capture_rejects_no_display(monkeypatch):
    import sys, run_analyzer
    monkeypatch.setattr(sys, "argv", ["run_analyzer.py", "--capture", "--no-display"])
    with pytest.raises(SystemExit) as exc:
        run_analyzer.main()
    assert exc.value.code == 2
```

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/test_capture.py -v -k "run_capture or rejects_no_display"`
Expected: FAIL — `run_capture` undefined; CLI flag unknown.

- [ ] **Step 3: Implement the `detect=False` seam**

In `process_frame`, wrap the detection block (`_process_motion` + `_begin/_advance_swing_recording`) in `if detect:`. Default `detect=True` keeps `run()` identical. Motion analyze + metrics write stay outside the guard.

- [ ] **Step 4: Implement `run_capture()`**

Add the method per the loop shape above. Reuse `_read_frame` via `process_frame(detect=False)`. The status overlay shows good/bad counts and the key hints. `finally`: partial-clip save if `is_capturing`, close the metrics writer, `cleanup()`, print the summary.

- [ ] **Step 5: Implement the `--capture` CLI flag**

In `run_analyzer.py`: add `--capture` (store_true). Mirror the batch guard: if `--capture` and `--no-display`, print an error and `sys.exit(2)`. When `--capture`, force display and call `analyzer.run_capture()` instead of `analyzer.run()`.

- [ ] **Step 6: Run the capture tests + the affected existing tests**

Run: `pytest tests/test_capture.py tests/test_batch_capture.py tests/test_metrics_writer.py -v`
Expected: all PASS (the `detect` seam must not change batch/run behavior).

- [ ] **Step 7: Commit**

```bash
d.only("golf_swing_analyzer.py", "run_analyzer.py", "tests/test_capture.py")
d.commit("capture: add run_capture loop and --capture CLI flag",
         ["- process_frame(detect=False) reuse seam",
          "- run_capture with keypress labeling + features.jsonl sidecar",
          "--capture rejects --no-display"])
```

---

## Verification (after all tasks)

1. **Full suite:** `pytest -q` → all pass (36 existing + new capture tests).
2. **Headless end-to-end:** `test_run_capture_saves_labeled_clips` proves clips + labels + features are written with no real camera and no GUI.
3. **Lint/compile:** `python -m py_compile golf_swing_analyzer.py run_analyzer.py` (or the project's check script if one exists) → clean.
4. **Real-hardware (laptop, user runs):** `python run_analyzer.py --capture`, press `s`/`n` through swings, confirm `output/capture_<ts>/good_NN.mp4`/`bad_NN.mp4` ~5 s, `labels.jsonl`, `features.jsonl`. This step cannot run here (no cameras/GUI over SSH).