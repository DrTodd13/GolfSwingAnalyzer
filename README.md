# Golf Swing Analyzer

A Python application that uses OpenCV to monitor two cameras (one facing a golfer and another behind the golfer) and automatically creates side-by-side video clips of detected golf swings.

## Features

- **Dual Camera Monitoring**: Simultaneously captures video from two cameras
- **Automatic Swing Detection**: fuses per-frame motion energy with temporal context (quiet gaps, centroid compactness) to distinguish real swings from walking
- **Pre-Swing Buffer**: Captures video from before the swing starts (configurable buffer)
- **Side-by-Side Output**: Combines both camera feeds into a single video with front and back views
- **Automatic Clipping**: Saves only the swing portion, from start to finish
- **Live Preview**: Optional live display of camera feeds with recording status
- **Configurable Settings**: Adjust sensitivity, timing, resolution, and more

## Requirements

- Python 3.7 or higher
- Two cameras (built-in webcam + USB camera, or two USB cameras)
- OpenCV and NumPy

## Installation

1. Clone the repository:
```bash
git clone https://github.com/DrTodd13/GolfSwingAnalyzer.git
cd GolfSwingAnalyzer
```

2. Install dependencies:
```bash
pip install -r requirements.txt
```

## Usage

### Quick Start

Run the analyzer with default settings:
```bash
python golf_swing_analyzer.py
```

### Using Custom Configuration

1. Edit the `config.py` file to match your camera setup and preferences
2. Run the analyzer:
```bash
python run_analyzer.py
```

### Configuration Options

Edit `config.py` to customize:

- **Camera IDs**: Set which cameras to use (typically 0 and 1)
- **Detection Sensitivity**: Tuned via constants in `swing_detection.py` (see design doc); `MOTION_THRESHOLD`/`MIN_MOTION_DURATION` in config.py are accepted but currently unused
- **Buffer Duration**: How many seconds before the swing to include
- **Cooldown Period**: Time to wait between detecting swings
- **Video Resolution**: Camera capture resolution (can be set independently for each camera)
- **FPS**: Frames per second for capture and output

### Controls

- Press `q` to quit the application
- Videos are automatically saved to the `output/` directory

### Batch Capture Mode

On the Windows laptop, double-click `run_batch.bat`. It captures 5 swings into
`output\batch_<YYYYMMDD_HHMMSS>\swing_01.mp4`, `swing_02.mp4`, …:

- The on-screen window shows `SWINGS n/5`
- At session end: a console summary plus `paths.txt` listing every clip path
- Stop early with `q` or Ctrl-C — an in-progress clip is still saved
- A 15-minute no-swing idle backstop ends an idle session automatically

### Launch Monitor (SC4 Pro) Shot Trigger

With `--lm`, the VoiceCaddie SC4 Pro launch monitor becomes the **sole** shot
trigger. Each ball-struck shot reported over BLE saves one swing clip from the
pre-swing ring buffer; every decoded packet metric is logged to JSONL as
`lm_metrics` and overlaid on the clip. Video motion detection is not a trigger
in this mode.

```bash
python run_analyzer.py --lm                          # scan for the monitor
python run_analyzer.py --lm --lm-address E0:53:70:5E:20:E6   # connect directly
```

- **One BLE central at a time.** The monitor can only be held by one central.
  Close the Voice Caddie S phone app (and any other device connected to it)
  before running `--lm`, or the connect fails with a "device is already
  connected" hint and the client retries in the background.
- **Ball-struck gating.** Only ball-struck shots start a clip; non-hit
  notifications are logged and skipped.
- **Stale shots are dropped.** A shot drained while the loop is busy (e.g.
  encoding) is older than the buffer and discarded with a log rather than
  saved as a clip that missed the swing.
- **Capture the protocol.** Run `lm_probe.py` to log raw BLE notifications to
  `lm_probe_*.jsonl`; the shot decode is finalized from those logs (design:
  `docs/superpowers/specs/2026-12-29-sc4-pro-launch-monitor-design.md`).
- **Buffer sizing.** In LM mode `BUFFER_SECONDS` must cover notification
  latency plus swing duration plus margin. The SC4 Pro notification latency
  measured ~5.2 s (probe, 2026-12-31 garage log), so ~8 s is a safe start.

## Running on the Windows Execution Host

The Linux repo is the single source of truth; the Windows laptop
(`drtod@192.168.1.13`, repo at `C:\Users\drtod\Documents\github\GolfSwingAnalyzer`) is the execution
host for live-camera experiments. Code syncs on demand — no git inside the
iteration loop. See `docs/superpowers/specs/2026-12-24-windows-exec-host-design.md`.

### One-time setup (Windows)

1. Python 3.12: `winget install -e --id Python.Python.3.12 --scope user --silent`
2. In `C:\Users\drtod\Documents\github\GolfSwingAnalyzer`: `python -m venv venv`, then
   `venv\Scripts\pip install -r requirements.txt pytest`
3. The laptop owns its own `config.py` (camera IDs may differ from the dev
   machine) — sync never overwrites it.
4. `mkdir runs` — `MetricsWriter` does not create parent directories, so
   `runs\` must exist before the first metrics run.

### Iteration loop (from Linux)

```bash
# 1. Edit on Linux, then push code (tests included, config.py excluded):
scripts/push_to_win.sh

# 2. Run headless on Windows; auto-stops after --duration seconds:
ssh drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && venv\Scripts\python run_analyzer.py --no-display --duration 60 --metrics runs\exp1.jsonl"

# 3. Pull results back — Windows cmd.exe has no `cat`, use `type`:
ssh drtod@192.168.1.13 "type C:\Users\drtod\Documents\github\GolfSwingAnalyzer\runs\exp1.jsonl"

# 4. Analyze on Linux, repeat. Swing clips land in output\ on the laptop;
#    tar them back when needed:
ssh drtod@192.168.1.13 "cd /d C:\Users\drtod\Documents\github\GolfSwingAnalyzer && tar cf - output" | tar xf -
```

### Metrics format

JSONL, one record per line, flushed per line (survives SSH disconnects):

- `heartbeat` (~1 s): `fps`, `frame_count`, `is_recording`
- `event`: swing start/peak/end frames, `confidence`, `emit_index`
- `frame` (only with `--metrics-frames`): `index`, `energy`, `centroid`,
  `spread`

`frame.spread` is the centroid's displacement from the last *valid* centroid
(a None centroid never overwrites the remembered one) — a per-frame proxy for
burst spread, since the detector only knows the true burst spread at event
close.

## How It Works

1. **Continuous Monitoring**: The system continuously monitors both cameras
2. **Circular Buffer**: Maintains a rolling buffer of recent frames (default 3 seconds)
3. **Motion Energy**: mean absolute difference on a small grayscale thumbnail, smoothed over a ~9-frame window and compared against a running-median baseline
4. **Swing Identification**: a burst qualifies when energy exceeds ~2× baseline, is bounded by a quiet gap, and its motion centroid stays compact — swings pivot in place, walking translates
5. **Automatic Recording**: recording starts on detection (with a pre-swing buffer) and continues a couple of seconds past the motion
6. **Video Creation**: Combines frames from both cameras side-by-side
7. **Save Output**: Exports the clip with a timestamp filename

## Output

Videos are saved in the `output/` directory with filenames like:
- `swing_20231226_143022.mp4`

Each video contains:
- Frames from before the swing started (from buffer)
- The entire swing motion
- A few seconds after the swing completes
- Both camera views side-by-side

## Troubleshooting

### Camera Not Found
- Check camera IDs with your system (may need to try 0, 1, 2, etc.)
- Ensure cameras are connected and not in use by another application
- On Linux, you may need appropriate permissions for `/dev/video*`

### No Swings Detected
- Detection sensitivity lives in `swing_detection.py` constants, not config.py — `MOTION_THRESHOLD` and `MIN_MOTION_DURATION` are accepted but unused. Tune `k1`/`k2`, `quiet_min_sec`, `burst_max_sec`, or `MAX_CENTROID_SPREAD_FRAC` there; measured values and rationale are in `docs/superpowers/specs/2026-12-10-swing-detection-design.md`
- Ensure adequate lighting and camera positioning

### Poor Performance
- Reduce `RESOLUTION` in config.py
- Lower `FPS` setting
- Close other applications using the camera

## Project Structure

```
GolfSwingAnalyzer/
├── golf_swing_analyzer.py  # Main application class
├── config.py               # Configuration settings
├── run_analyzer.py         # Example runner script
├── run_batch.bat           # Batch capture launcher (Windows, 5 swings)
├── requirements.txt        # Python dependencies
├── README.md              # This file
└── output/                # Generated video clips (created automatically)
```

## Technical Details

- **Motion Detection**: thumbnail mean|diff| energy plus largest-blob centroid from a full-resolution thresholded difference with morphological opening
- **Video Format**: MP4 container (OpenCV `mp4v` codec)
- **Frame Synchronization**: Ensures both cameras are synchronized frame-by-frame
- **Buffer Management**: Efficient circular buffer using Python deque

## License

This project is open source. See LICENSE file for details.

## Contributing

Contributions are welcome! Please feel free to submit issues or pull requests.