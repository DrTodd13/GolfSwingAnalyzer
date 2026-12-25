# Batch Capture Mode — Design

Date: 2026-12-24 · Status: approved (amended same day: canonical path, camera capability, per-camera fps with the slower camera threaded) · Size: small change

## Intent

Garage test session. The user brings the laptop to the garage, starts one
command locally, and the analyzer captures 5 golf swings as video clips on the
laptop. At the end the user knows exactly where the clips are and watches them
over ssh-fs from the Linux machine. No transfer, no remote display involved.

## Why batch mode

Chosen over a live-coached mode: the laptop does everything locally, the user
is physically in front of the screen, and this sidesteps SSH latency and
Windows Session-0 GUI isolation (the reason remote runs are headless)
entirely.

## Goals

- One launcher in the laptop repo root starts the session; live status is
  visible on the laptop screen.
- Capture exactly 5 swing clips; each detection saves one clip using the
  existing pre-roll/post-roll logic.
- Clips land in a per-session directory with sequential names; paths are
  reported at session end (console, window, `paths.txt`).

## Non-goals

- No video transfer or pull-back to Linux.
- No auto-play of clips on the laptop (the user watches via ssh-fs).
- No changes to the detection algorithm, thresholds, or clip contents —
  status text is live-window only; saved clips stay clean.
- No remote/coached session mode.

## Constraints

- Laptop repo: `C:\Users\drtod\Documents\github\GolfSwingAnalyzer` (stated by
  the user 2026-12-24).
- Reuse the existing `GolfSwingAnalyzer` run loop, detection, recording, and
  save logic; do not duplicate it.
- The cv2 display window requires an interactive user session; batch mode is
  user-launched locally by design.
- Canonical laptop path is `C:\Users\drtod\Documents\github\GolfSwingAnalyzer`
  (user, 2026-12-24: "Never use `C:\dev\GolfSwingAnalyzer` again"). The old
  location is deprecated: it held the synced working tree (not a git repo), a
  venv, and test artifacts (`runs/`, two e2e swing clips in `output/`).
- Migration (2026-12-24): the new checkout (was 7 commits behind `main`)
  fast-forwarded from GitHub `origin/main`; artifacts moved from `C:\dev`;
  venv recreated at the new location (venvs embed absolute paths — never move
  one); `C:\dev\GolfSwingAnalyzer` removed after verification. `scripts/
  push_to_win.sh` and README paths updated to the new location.
- Garage detection confidence may differ from the e2e run (0.75–0.76 on the
  laptop webcam). The existing 5 s cooldown plus re-swing is the tolerance
  mechanism; no threshold tuning in this design.

## Approaches

**Chosen:** extend `run_analyzer.py` with a `--batch N` flag backed by a thin
batch wrapper around the existing run loop. One entry point, no duplication.

**Rejected:** a separate `run_batch.py` script — duplicates the CLI wiring for
no benefit. A live-coached mode — conflicts with the headless-SSH reality and
with the user's choice of local batch.

## Design

- `--batch N` (default 5) enables batch mode; forces display on (the status is
  on-screen); incompatible with `--no-display`. Compatible with `--metrics`.
- Live window status line: `SWINGS <n>/<N>  MONITORING` / `... RECORDING`
  (replaces the current status text).
- The counter increments each time a clip is fully saved (hook into the save
  path).
- Output: `output/batch_YYYYMMDD_HHMMSS/` containing `swing_01.mp4` …
  `swing_NN.mp4`.
- End conditions:
  1. N clips saved → auto-stop + summary.
  2. `q` / Ctrl-C → early stop; an in-progress clip is still saved by the
     existing cleanup; the summary lists what was captured.
  3. Idle backstop (my call): no detection event for 15 minutes → stop +
     summary. The clock resets on every detection event, so a user actively
     swinging (even with a missed clip) is never timed out.
- End-of-session summary: console prints the session directory plus each clip
  path; the window shows the final count; `paths.txt` (one path per line) is
  written into the session directory.
- Launcher: `run_batch.bat` in the laptop repo root — `cd` to the repo,
  prefer `%~dp0venv\Scripts\python.exe`, fall back to `python` on PATH, run
  `run_analyzer.py --batch 5`. Created and verified on the laptop during
  implementation.

## Camera capability (amended 2026-12-24, per user instruction; fps strategy revised same day: Option B)

The user replaced the wrong webcam with the correct one and wants the program
to use it to its utmost, preferring higher frame rates. The current
`initialize_cameras()` already probes (sets `CAP_PROP_FRAME_WIDTH/HEIGHT` to
10000 and `CAP_PROP_FPS` to 1000, reads the negotiated values back) but keeps
`self.fps` at the config value (30). Consequence seen in the e2e run: frames
arrive at the camera's negotiated rate while `cv2.VideoWriter` and the
headless pacing sleep are driven by 30 → clip playback speed is wrong
(~12.7 fps actual vs 30 configured).

Amendment:

- After probing, adopt the measured capabilities per camera. The side-by-side
  writer uses one rate, and the user wants the better (front) camera at its
  highest fps (2026-12-24, "Option B"): `self.fps` = the FASTER camera's
  measured rate; the SLOWER camera runs on a background thread (started in
  `initialize_cameras()`, stopped + joined in `cleanup()` before either cap is
  released) so the run loop is never rate-limited by it. The composite plays
  at real speed: the fast view is full-rate, the slow view updates at its own
  rate — each frame shown until replaced (slight stutter, not slow motion).
  Equal measured rates → no thread; the loop reads both cameras blocking, as
  today. Detection constants run at the loop rate (the faster camera's fps).
- Frame rate takes precedence over resolution (user's emphasis): if the
  driver's max resolution caps FPS below the configured target, probe the
  resolution×FPS tradeoff and pick the highest sustained FPS at a sane
  resolution rather than the largest frame.
- Print measured capabilities (resolution + FPS per camera) at startup so the
  session log records what the hardware actually gave.
- Detection constants are seconds-based (buffer, cooldown, post-roll) and
  stay FPS-independent; the pre-roll ring buffer grows with FPS
  (frames = fps × seconds), which is acceptable.
- Camera mapping (confirmed with the user 2026-12-24): the code's front slot
  is `camera2_id` = index 1 — the better 30.1 fps camera, placed front-facing;
  the back slot is `camera1_id` = index 0 — the 14.8 fps laptop camera viewing
  the user's right side in line with the ball's flight path. The physical
  setup already matches the code mapping; no remap needed. (`config.py`'s
  inline front/back comments are stale.)
- Buffer memory under Option B: each ring buffer holds `buffer_seconds ×
  self.fps` frames (~90 frames at 3 s): ~250 MB for the 720p front slot,
  ~83 MB for the 480p back slot. `list(buffer)` snapshots at record start are
  references, not copies; post-roll appends are copies. Peak ~400 MB —
  acceptable.
- `config.py`'s `FPS`/`RESOLUTION_*` become targets/fallbacks that probing
  overrides. `config.py` is laptop-owned (deliberately not synced).

## Builder's remaining work

- Counter mechanism (callback vs. return-value check in the save path) —
  implementation detail.
- Idle-timeout implementation; the 15-minute value is my call, overridable.
- Whether `run_batch.bat` is committed to the repo or created only on the
  laptop — I lean toward committing it (lives in the repo, documents the entry
  point) using relative paths so it survives moves.
- Camera-capability amendment: DONE — probe run 2026-12-24 (numbers in the
  plan's probed-capabilities table); fps strategy settled as Option B
  (per-camera adoption, slower camera threaded) per the user's 2026-12-24
  choice.