# Batch Capture Mode — Design

Date: 2026-12-24 · Status: pending approval · Size: small change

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
- Python environment: venvs embed absolute paths, so if the repo moved (an
  earlier location was `C:\dev\GolfSwingAnalyzer`), the venv may need to be
  recreated on the laptop. The launcher must use a working interpreter;
  verify during implementation.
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

## Builder's remaining work

- Counter mechanism (callback vs. return-value check in the save path) —
  implementation detail.
- Idle-timeout implementation; the 15-minute value is my call, overridable.
- Whether `run_batch.bat` is committed to the repo or created only on the
  laptop — I lean toward committing it (lives in the repo, documents the entry
  point) using relative paths so it survives moves.