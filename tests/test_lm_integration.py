# tests/test_lm_integration.py
"""Seam integration: the LM client is the sole clip trigger in LM mode.

These tests build the analyzer via __new__ (skipping camera/GUI init) and feed
a fake launch-monitor queue, mirroring the headless-test convention already
used in test_metrics_writer.py.
"""
import queue
import time
from collections import deque

import numpy as np

from golf_swing_analyzer import GolfSwingAnalyzer
from swing_detection import MotionAnalyzer, SwingDetector
from voicecaddie_lm import ShotInfo


class _FakeLM:
    """Stands in for VoiceCaddieLM: a queue the test feeds."""

    def __init__(self):
        self.shot_queue = queue.Queue()
        self.stopped = False

    def stop(self):
        # cleanup() calls this; the real client stops its BLE thread.
        self.stopped = True


class _OneFrameCam:
    """A cap that yields exactly one frame then reports end-of-stream."""

    def __init__(self, frame):
        self._f = frame

    def read(self):
        f = self._f
        self._f = None
        return (True, f) if f is not None else (False, None)

    def release(self):
        pass


def _analyzer(tmp_path, lm_client=None):
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.fps = 30
    ana.buffer_seconds = 3
    ana.output_dir = str(tmp_path)
    ana.recording_frames1 = []
    ana.recording_frames2 = []
    ana.is_recording = False
    ana.post_motion_frames = 60
    ana.post_roll_remaining = 0
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.events = []
    ana.metrics_writer = None
    ana._last_detection_time = None
    ana._last_centroid = None
    ana.frame_count = 0
    ana.lm_client = lm_client
    ana._pending_lm_metrics = None
    ana._pending_lm_source = "video"
    for _ in range(5):
        ana.buffer1.append(np.full((480, 640, 3), 100, np.uint8))
        ana.buffer2.append(np.full((480, 640, 3), 100, np.uint8))
    return ana


def _lm_shot(age_s=0.0):
    return ShotInfo(ball_hit=True, arrival=time.monotonic() - age_s,
                    metrics={"ball_speed": 142.0}, shot_id="S")


def test_lm_shot_triggers_recording(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot())
    started = ana._drain_lm_shots()
    assert started is True
    assert ana.is_recording is True
    assert len(ana.recording_frames1) == 5   # buffer snapshot as pre-roll
    assert ana.events and ana.events[-1].confidence == 1.0


def test_video_detector_not_run_in_lm_mode(tmp_path, monkeypatch):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    called = {"n": 0}
    orig = ana.detector.update
    ana.detector.update = lambda *a, **k: (called.__setitem__("n",
        called["n"] + 1), orig(*a, **k))[1]
    frame = np.full((480, 640, 3), 100, np.uint8)
    # Drive process_frame with the fake cap; only the LM branch should run.
    # Two SEPARATE cameras: sharing one instance would make the second read()
    # return (False, None), so process_frame bails before the detection seam
    # and the test would pass without exercising the LM branch at all.
    ana.cap1 = _OneFrameCam(frame)
    ana.cap2 = _OneFrameCam(frame)
    ana.process_frame(detect=True)
    assert called["n"] == 0   # video detector untouched in LM mode
    ana.cleanup()


def test_stale_shot_discarded(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    lm.shot_queue.put(_lm_shot(age_s=10.0))   # arrival 10 s ago > buffer 3 s
    started = ana._drain_lm_shots()
    assert started is False
    assert ana.is_recording is False
    assert ana.events == []


def test_lm_mode_records_nothing_without_shots(tmp_path):
    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    assert ana._drain_lm_shots() is False
    assert ana.is_recording is False