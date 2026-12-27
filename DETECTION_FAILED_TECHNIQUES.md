# Swing Detection — Failed Techniques (do not retry)

> **Why this file exists.** To stop re-inventing detection approaches that were
> already tried and found not to work. If project context is lost, read this
> before proposing a new technique. The current (imperfect) approach lives in
> `swing_detection.py`; its known weaknesses are at the bottom — that section is
> **not** a dead end, it's the live code with a documented flaw.

## Dead ends — do not retry

| # | Technique | Why it failed | Evidence |
|---|-----------|---------------|----------|
| 1 | **Ball detection via HoughCircles** (`detect_ball`) | No clean ball found in the reference clip at *any* threshold; struck ball is likely <15 px radius and/or occluded. Also opened a GUI window (`cv2.imshow`) — broken headless. | Deleted (Task 3, 2026-12-10); spec §"Why motion is the primary signal" |
| 2 | **HSV white/yellow blob scan** (ball evidence, 0.93 ms/frame) | No clean ball in the reference clip; the scan found nothing usable. | Deleted together with `detect_ball` |
| 3 | **Motion-only detection** (no ball / scene context) | Walking and swinging both produce motion energy; amplitude alone can't separate them. | Rejected at design (2026-12-10); fusion design chosen instead |
| 4 | **Optical flow** | Adds cost and instability; not needed for this discrimination task. | Rejected at design |
| 5 | **Absolute centroid-spread cap** (fixed px, e.g. 305) | Doesn't scale with camera resolution — a cap tuned at one res breaks at another. | Replaced by resolution-relative `MAX_CENTROID_SPREAD_FRAC` (× frame diagonal) |
| 6 | **`MOTION_THRESHOLD` / `MIN_MOTION_DURATION` config knobs** | Dead code: accepted by `GolfSwingAnalyzer.__init__` but never read by `SwingDetector`. Adjusting them changes nothing. | grep: appear only in constructor signature/docstring |

## Rejected tuning values (within the current approach)

These are parameter choices inside the *current* rule-based detector — the
approach itself is still live, but these specific values were measured and
rejected. Don't re-try them:

| Value | Why rejected |
|-------|--------------|
| `k2 = 2.0` (quiet threshold) | Approach ramp merges into a premature false-positive burst (f162–181) via baseline contamination (B 0.271→0.31). Kept `k2 = 1.9`. |
| `burst_max_sec = 2.0` (60 fr) | Reference swing burst is 53 fr — no headroom for a slightly slower swing. Kept 2.5 s (75 fr). |
| `quiet_min_sec = 0.5` (15 fr) | Exceeds the quiet credit available on the reference clip; blocks every candidate burst. Kept 0.15 s (4 fr). |
| spread cap = 350 px | Lets the walking burst fire. Kept the resolution-relative cap (~203 px at current res). |

Source for all four: the 288-combination parameter sweep, Task 4 (2026-12-10).

## Current approach — unreliable, NOT a dead end

`swing_detection.py` = motion energy + burst structure + centroid-spread gates.
**The centroid-spread feature is the live gate but is known-unreliable for the
user's real setup.** Do not assume re-tuning thresholds will fix it:

- The centroid (largest moving blob on the side-by-side composite) **jumps
  between two spatially separated regions** when the camera moves or when the
  club/body compete for the largest blob. Measured 2026-12-26 on 10 labeled
  clips: centroid oscillates between x≈300 and x≈850 frame-to-frame.
- Real-swing centroid spreads measure **380–440 px** against a ~203 px cap →
  **all 8 real swings rejected** (8/8 FN); one bad clip accepted (FP).
- The garage-tuned band **[141, 209] px does not cover the user's actual
  swings** (380–440 px ≈ 2× the garage reference swings of 174–199 px).
- Detection is **baseline/history-dependent**: the same clip passes or fails
  depending on what motion preceded it. Replay with a synthetic quiet prefix
  rejected 100% of real swings, yet ~50% were recorded at capture time.

**Implication:** threshold retuning alone will not fix detection. The feature
itself needs rethinking (e.g. per-camera-view centroid, trajectory shape, or an
energy-profile match). A labeled capture dataset is being built to drive that
redesign — see the capture tool and `output/capture_*` sessions.

## User constraints (2026-12-26) — relevant to any new feature

- The laptop moves in and out of the garage; **camera position is not fixed**
  between sessions. Any feature must tolerate position shifts.
- The **club head may or may not be visible** at any point in the swing. Do not
  rely on club or ball tracking.

## Sources

- `docs/superpowers/specs/2026-12-10-swing-detection-design.md`
- `.superpowers/sdd/2026-12-10-swing-detection/progress.md`
- 2026-12-26 replay of 10 labeled clips (laptop `output\batch_20261226_*`).