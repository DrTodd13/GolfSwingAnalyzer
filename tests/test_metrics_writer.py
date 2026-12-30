# tests/test_metrics_writer.py
"""Tests for the JSONL metrics writer and its analyzer integration hooks.

The writer is the only thing standing between a headless/SSH run and a
usable experiment log: records must be schema-stable, flushed per line
(durable across disconnects), and wired to the right analyzer seam.
"""
import json
import math
from collections import deque

import numpy as np

from golf_swing_analyzer import GolfSwingAnalyzer
from swing_detection import MotionAnalyzer, SwingDetector, SwingEvent
from metrics_writer import MetricsWriter
# Reuse the fake-camera harness from the end-to-end test rather than
# duplicating it: tests/ is not a package, so pytest puts it on sys.path.
from test_swing_detection import _FakeCam, _synthetic_frames


def _read_jsonl(path):
    """Parse a metrics JSONL file back into a list of records."""
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def _make_analyzer(tmp_path, writer=None, frames_seed=3):
    """Analyzer instance built via __new__ (skips camera/GUI init) with the
    attribute set process_frame/run need, mirroring the end-to-end test."""
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.buffer1 = deque(maxlen=150)
    ana.buffer2 = deque(maxlen=150)
    ana.is_recording = False
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.post_roll_remaining = 0
    ana.post_motion_frames = 60
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.fps = 30
    # run() prints the camera ids right after initialize_cameras(), which the
    # duration test monkeypatches to a no-op, so set them here explicitly.
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)  # ints: combine_frames draws it directly
    ana.screen_width = 1280
    ana.frame_count = 0
    ana.metrics_writer = writer
    return ana


def test_heartbeat_and_event_records(tmp_path):
    """Record fields match the design §4 schema exactly (pinning the wire
    format readers of runs/*.jsonl depend on)."""
    path = tmp_path / "metrics.jsonl"
    w = MetricsWriter(str(path))
    w.write_heartbeat(1000.0, 29.7, 42, False)
    ev = SwingEvent(start_frame=200, end_frame=242, peak_frame=230,
                    confidence=0.84)
    w.write_event(ev, emit_index=0)
    w.close()
    recs = _read_jsonl(path)
    assert recs[0] == {"type": "heartbeat", "t": 1000.0, "fps": 29.7,
                       "frame_count": 42, "is_recording": False}
    assert recs[1] == {"type": "event", "start_frame": 200, "peak_frame": 230,
                       "end_frame": 242, "confidence": 0.84, "emit_index": 0,
                       "source": "video"}


def test_frame_spread_is_centroid_displacement(tmp_path):
    """spread = px displacement from the last valid centroid: None on warm
    start, the delta on the next frame, and preserved (not reset) across a
    frame whose centroid extraction failed."""
    path = tmp_path / "frames.jsonl"
    w = MetricsWriter(str(path), frames=True)
    w.write_frame(0, 1.0, (300, 200))  # no previous -> spread None
    w.write_frame(1, 2.0, (300, 202))  # dy=2 -> spread 2.0
    w.write_frame(2, 0.5, None)        # extraction failed: spread None...
    w.write_frame(3, 0.5, (300, 204))  # ...but measured from (300,202) -> 2.0
    w.close()
    recs = [r for r in _read_jsonl(path) if r["type"] == "frame"]
    assert recs[0] == {"type": "frame", "index": 0, "energy": 1.0,
                       "centroid": [300, 200], "spread": None}
    assert recs[1]["spread"] == 2.0
    assert recs[2]["centroid"] is None
    assert recs[2]["spread"] is None
    assert recs[3]["spread"] == 2.0  # 2.0 not None: gap did not reset history


def test_frames_flag_suppresses_frame_records(tmp_path):
    """frames=False: write_frame is a no-op (the --metrics-frames flag is the
    only thing that lets frame records reach disk)."""
    path = tmp_path / "no_frames.jsonl"
    w = MetricsWriter(str(path), frames=False)
    w.write_frame(0, 1.0, (300, 200))
    w.write_heartbeat(1.0, 30.0, 1, False)
    w.close()
    assert [r["type"] for r in _read_jsonl(path)] == ["heartbeat"]


def test_lines_are_flushed_per_write(tmp_path):
    """A reader sees each record before the writer closes: the file survives
    an SSH disconnect / crash mid-run."""
    path = tmp_path / "live.jsonl"
    w = MetricsWriter(str(path), frames=True)
    w.write_heartbeat(1000.0, 30.0, 0, False)
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()
    assert len(lines) == 1
    assert json.loads(lines[0])["type"] == "heartbeat"
    w.close()


def test_analyzer_event_hook(tmp_path):
    """_process_motion is the single detection seam: events it closes reach
    the JSONL with their position in analyzer.events."""
    path = tmp_path / "events.jsonl"
    ana = _make_analyzer(tmp_path, writer=MetricsWriter(str(path)))
    w = ana.metrics_writer
    try:
        # Quiet frames rest at (300, 200); the burst sweeps a 220 px-radius
        # arc so its centroid spread clears the compactness floor (190 px
        # fallback for shapeless feeds) -- an in-place pivot no longer counts
        # as a swing (see test_compact_motion_burst_rejected).
        for i in range(200):
            ana._process_motion(0.05, centroid=(300, 200))  # quiet baseline
        for j in range(30):
            a = j * 2 * math.pi / 30
            ana._process_motion(2.5, centroid=(300 + 220 * math.cos(a),
                                               200 + 220 * math.sin(a)))  # burst
        for i in range(30):
            ana._process_motion(0.05, centroid=(300, 200))  # trailing edge
    finally:
        w.close()
    recs = [r for r in _read_jsonl(path) if r["type"] == "event"]
    assert len(recs) == 1
    assert recs[0]["emit_index"] == 0
    assert recs[0]["start_frame"] <= recs[0]["peak_frame"] <= recs[0]["end_frame"]


def test_process_frame_writes_frame_records(tmp_path):
    """process_frame() hooks the writer: one frame record per consumed frame,
    indexed by run()'s frame counter (run() increments it after the call)."""
    path = tmp_path / "pf.jsonl"
    w = MetricsWriter(str(path), frames=True)
    ana = _make_analyzer(tmp_path, writer=w)
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(3)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(4)))
    try:
        for _ in range(10):
            assert ana.process_frame()
            ana.frame_count += 1  # run() owns the counter
    finally:
        w.close()
    recs = [r for r in _read_jsonl(path) if r["type"] == "frame"]
    assert len(recs) == 10
    assert [r["index"] for r in recs] == list(range(10))
    assert all(r["centroid"] is None or len(r["centroid"]) == 2
                for r in recs)


def test_run_stops_at_duration_and_heartbeats(tmp_path, monkeypatch):
    """Headless run() self-terminates at the deadline and emits ~1 Hz
    heartbeats. The fake cameras yield 330 frames (~13 s at 30 fps), so a
    missing deadline check would run to exhaustion instead of stopping."""
    path = tmp_path / "run.jsonl"
    w = MetricsWriter(str(path), frames=False)
    ana = _make_analyzer(tmp_path, writer=w)
    ana.cap1 = _FakeCam(_synthetic_frames(np.random.default_rng(5)))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(6)))
    monkeypatch.setattr(ana, "initialize_cameras", lambda: None)
    try:
        ana.run(display=False, duration=1.05)
    finally:
        w.close()
    # Stopped early: the stream alone would have produced 330 frames.
    assert 1 <= ana.frame_count <= 90
    hb = [r for r in _read_jsonl(path) if r["type"] == "heartbeat"]
    assert len(hb) >= 1
    assert hb[0]["frame_count"] >= 1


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
