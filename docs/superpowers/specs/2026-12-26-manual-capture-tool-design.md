# Manual Swing Capture Tool — Design (2026-12-26)

## Goal
Manually capture and label many golf-swing clips and non-swing clips from the
dual-camera stream, building a labeled dataset for a better swing / non-swing
classifier. The current centroid-spread detector rejects **all** real swings
(see `DETECTION_FAILED_TECHNIQUES.md`), so threshold retuning cannot fix it —
the dataset is the path forward.

## Constraints (user, 2026-12-26)
1. The laptop moves in and out of the garage; **camera position is not fixed**
   between sessions. The tool captures raw video — no calibration. Features must
   tolerate position shifts; that is exactly what the dataset is for.
2. The **club head may or may not be visible** at any point in the swing. No
   club/ball tracking. Raw video + motion features only.

## Chosen approach
**Live keypress labeling.** Show the live side-by-side feed; the user presses
`s` on a swing, `n` on a non-swing (walk, practice motion, address, near-miss),
`q` to quit. Each `s`/`n` press saves a **5 s clip — 2 s before + 3 s after** the
press — labeled good/bad. Chosen over offline "record everything, label later"
because marking as you go fits the in-garage workflow and beats reviewing hours
of footage.

## Reuse (no duplication)
| Piece | Existing code | Used for |
|---|---|---|
| Camera init | `initialize_cameras()` | probe res/fps, thread the slow camera |
| Display | `combine_frames_side_by_side()` | ROI rect, side-by-side, screen-scaled |
| Pre-roll | `buffer1`/`buffer2` ring buffers | last 2 s before the press (BUFFER_SECONDS=3 ≥ 2 s) |
| Clip write | `save_swing_video()` VideoWriter core | combine frames → mp4 |
| Cleanup | `cleanup()` | stop slow-camera thread, release caps |
| Feature log | `MetricsWriter(frames=True)` | per-frame energy/centroid/spread JSONL |
| Session dir | `_make_batch_dir()` pattern | `output/capture_<ts>/` |

## New capture machinery (added to `GolfSwingAnalyzer`)
- Constants `CAPTURE_PRE_ROLL_SECONDS = 2`, `CAPTURE_POST_ROLL_SECONDS = 3`.
- `run_capture()` — dedicated keypress-driven loop; **no SwingDetector**.
- `_make_capture_dir()` → `output/capture_<ts>/`, unique on collision.
- `_capture_key_action(key)` → `'good' | 'bad' | 'quit' | None`. Pure function;
  the testable seam that decouples labeling from `cv2.waitKey`.
- `_capture_begin(label)` — snapshot 2 s pre-roll from the buffers, arm a 3 s
  post-roll countdown (mirrors `_begin_swing_recording`).
- `_capture_advance()` — append the current frame each iteration; save when the
  tail ends (mirrors `_advance_swing_recording`).
- `_save_capture_clip()` — write the mp4 (`good_NN.mp4`/`bad_NN.mp4`) and append
  one line to `labels.jsonl`.

## Loop (`run_capture`)
1. `capture_dir = _make_capture_dir()`; `initialize_cameras()`; force display.
2. Per iteration: read frames → append to buffers → `MotionAnalyzer.analyze(front)`
   → log the feature → display → `waitKey`.
3. Key `s` → `_capture_begin('good')`; `n` → `_capture_begin('bad')`; `q` → quit.
4. While `is_capturing`, keep calling `_capture_advance()` so the post-roll fills.
5. `finally`: `cleanup()`; print the session summary.

## Output
```
output/capture_YYYYMMDD_HHMMSS/
  good_01.mp4      # 5 s side-by-side swing clip
  bad_01.mp4       # 5 s non-swing clip
  labels.jsonl     # one line per clip
  features.jsonl   # per-frame energy/centroid/spread (MetricsWriter)
```

`labels.jsonl`, one line per clip:
```json
{"file": "good_01.mp4", "label": "good", "t_press": 41.13, "pre_roll_s": 2.0,
 "post_roll_s": 3.0, "frames": 150, "fps": 30.0,
 "start_frame": 1234, "end_frame": 1384}
```
`start_frame`/`end_frame` are global frame indices into `features.jsonl`, so a
clip's motion features join by range.

## No detection
`SwingDetector` is not constructed or run in capture mode. `MotionAnalyzer` runs
(~1.5 ms/frame) for the feature sidecar only. The keypress is the label.

## CLI
`run_analyzer.py --capture` forces display (like `--batch`) and calls
`run_capture()`. Pre/post roll are module constants (2 s / 3 s), not flags, for
v1.

## Testability & verification
- `_capture_key_action` is pure → unit-test the `s`/`n`/`q` mapping without cv2.
- `_capture_clip` path writes a real clip + label with fake cameras → headless
  end-to-end (mirrors `test_swing_clip_saved_end_to_end`).
- Verification: fake cameras → simulate `s`/`n` → assert `good_NN.mp4`/`bad_NN.mp4`
  exist, are ~5 s, labeled in `labels.jsonl`, and `features.jsonl` has per-frame
  rows. Real-hardware check on the laptop (`--capture`).