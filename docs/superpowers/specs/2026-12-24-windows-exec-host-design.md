# Design: Windows Laptop as Remote Execution Host

**Date:** 2026-12-24 · **Status:** approved (2026-12-24) · **Approach:** A (on-demand sync over SSH)

## Intent

The harness (Linux box, where the model runs) stays the brain: code editing,
analysis, improvement. The Windows laptop becomes an execution host I can
drive over SSH for live-camera experiments. Per-iteration git push/pull to
GitHub disappears; manual "collect info and transfer it" disappears.

## Goals

- Run the analyzer on the Windows laptop from Linux and read results, with
  no human git or file-transfer steps.
- Iteration loop: edit on Linux → sync code → run headless on Windows →
  pull metrics/logs → analyze on Linux. No git inside the loop.
- Offline tuning (recorded clips) stays entirely on Linux; Windows is only
  needed for live-camera behavior (real-webcam FPS/resolution, detection
  quality).

## Non-goals

- No continuous sync daemon (mutagen/Syncthing) — revisit if explicit sync
  gets annoying.
- No WSL on the laptop; no remote GUI viewing (user watches the laptop screen
  locally).
- No CI on Windows.

## Constraints (verified in repo, 2026-12-24)

- `tkinter` import already degrades (`golf_swing_analyzer.py` L13–19,
  `tk = None`); `run(display=False)` skips every GUI call — headless works
  today.
- `run()` has no duration cap; loops until Ctrl-C / camera failure — SSH runs
  need auto-stop.
- `config.py` is tracked and machine-specific (camera IDs, resolution) —
  Windows must own its own copy; excluded from Linux→Windows sync.
- `requirements.txt` = opencv-python + numpy only (pytest installed separately).
- SSH sessions on Windows have no interactive desktop — tkinter windows can
  never appear for remote runs.

## Design

### 1. Transport — one-time setup (user runs once, admin PowerShell)

```powershell
Add-WindowsCapability -Online -Name OpenSSH.Server~~~~0.0.1.0
Set-Service sshd -StartupType Automatic; Start-Service sshd
```

- Same LAN → plain ssh, no tunnel.
- Key-only auth: my Linux public key into
  `C:\Users\<user>\.ssh\authorized_keys` (default OpenSSH setup restricts
  admin-group users; a non-admin user account works too).
- sshd firewall rule is created by the feature.

### 2. Windows repo layout

`C:\dev\GolfSwingAnalyzer\` receives code via sync and owns its own:
`config.py` (laptop camera IDs/resolution), `venv\`, `output\`, `runs\`.
One-time: `py -m venv venv` +
`venv\Scripts\pip install -r requirements.txt pytest`.

### 3. Sync (Linux → Windows, on demand)

- Code-only push; excludes `config.py`, `output/`, `*.mp4`, `venv/`,
  `__pycache__`, `.pytest_cache`, `.git`.
- Mechanism: `tar czf - <changed files> | ssh user@win "tar xzf -"` —
  zero extra installs on Windows (Win 10+ ships `tar.exe`; OpenSSH provides
  the pipe). Optional upgrade to cwRsync for true incremental sync if it
  becomes tedious.
- Results flow back the same way: `ssh win "cat runs\<file>.jsonl"`; tar of
  `output\` when swing clips are needed for analysis.

### 4. Program changes — the only code work

- `run_analyzer.py`: argparse — `--no-display`, `--duration SEC`,
  `--metrics PATH`, optional `--metrics-frames`.
- `GolfSwingAnalyzer.run(display=True, duration=None)`: break when elapsed
  wall-clock ≥ duration. `cleanup()` in the `finally` already flushes an
  in-progress recording (M2 fix), so a swing detected near the deadline is
  still saved.
- Metrics: JSONL, line-buffered + flushed per line (survives SSH disconnect):
  - `heartbeat` (1 s): fps, frame_count, is_recording
  - `event`: start/peak/end frame, confidence, emit index
  - `frame` (only with `--metrics-frames`): index, energy, centroid, spread —
    the per-frame data detector-constant tuning needs

### 5. Iteration loop (my workflow, to be documented in README)

```
edit on Linux
  → tar push changed files to win
  → ssh win "cd C:\dev\GolfSwingAnalyzer && venv\Scripts\python run_analyzer.py
       --no-display --duration 120 --metrics runs\exp1.jsonl"
  → ssh win "cat runs\exp1.jsonl"   (+ tar output\ when clips needed)
  → analyze on Linux → repeat
```

Milestones only: normal `git push` to GitHub.

## Left to the builder (plan phase)

- Exact argparse surface and where the metrics hook attaches inside
  `process_frame` / the event-emission path.
- JSONL schema field names; heartbeat cadence (1 s default).
- Whether to also push `tests/` to Windows for parity checks — recommend yes
  (cheap, catches platform drift).

## Rejected alternatives

- **B — mutagen continuous sync:** extra daemon + conflict surface; I drive
  every iteration explicitly anyway, so continuous sync buys little.
- **C — git over LAN:** still push/pull every step — exactly the ritual being
  removed. Git stays for GitHub milestones.
- **WSL2 + usbipd on the laptop:** turns the laptop into a Linux host; USB
  camera passthrough is flaky and it contradicts "run the program on
  Windows".