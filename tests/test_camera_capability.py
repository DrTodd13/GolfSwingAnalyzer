# tests/test_camera_capability.py
import itertools
import threading
import time
from collections import deque

import numpy as np
import pytest

import golf_swing_analyzer as gsa
from swing_detection import SwingDetector
from test_swing_detection import _FakeCam, _synthetic_frames


def _bare_analyzer():
    """__new__-built instance holding only what _adopt_measured_capabilities touches."""
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    ana.buffer_seconds = 3
    ana.post_swing_seconds = 2
    ana.cooldown_seconds = 5
    ana.fps = 30
    ana.buffer1 = deque(maxlen=90)
    ana.buffer2 = deque(maxlen=90)
    ana.detector = SwingDetector(fps=30)
    return ana


def test_adopt_recomputes_everything_fps_derives():
    # Option B: fps = the FASTER measured rate; every fps-derived value
    # follows it. (The old min-adoption strategy would give 14.8 here.)
    ana = _bare_analyzer()
    ana._adopt_measured_capabilities([14.8, 30.1])
    assert ana.fps == pytest.approx(30.1)
    assert ana.buffer1.maxlen == int(3 * 30.1)  # 90
    assert ana.buffer2.maxlen == 90
    assert ana.post_motion_frames == int(2 * 30.1)  # 60
    assert ana.detector._fps == pytest.approx(30.1)


def test_adopt_ignores_zero_rates_and_keeps_config_when_none():
    ana = _bare_analyzer()
    ana._adopt_measured_capabilities([0.0, 15.0])
    assert ana.fps == pytest.approx(15.0)

    ana2 = _bare_analyzer()
    ana2._adopt_measured_capabilities([0.0, 0.0])
    assert ana2.fps == 30  # nothing measured: keep the config target


def test_best_probe_prefers_fps_over_largest_frame():
    results = [((640, 480), 20.0), ((1280, 720), 30.1)]
    assert gsa._best_probe(results) == ((1280, 720), 30.1)
    # Tie -> larger frame (more detection detail for the same rate).
    tie = [((640, 480), 15.0), ((1280, 720), 15.0)]
    assert gsa._best_probe(tie) == ((1280, 720), 15.0)


def test_measure_sustained_fps_uses_wall_clock(monkeypatch):
    # Fake perf_counter advancing 1/30 s per call: a cap that yields frames
    # instantly is paced like a 30 fps camera. Implementations returning the
    # CAP_PROP_FPS readback (1000) or a raw frame count (330) land outside
    # the range; a correct wall-clock implementation lands near 30.
    ticks = itertools.count()
    monkeypatch.setattr(gsa.time, "perf_counter", lambda: next(ticks) * (1 / 30))
    cap = _FakeCam(_synthetic_frames(np.random.default_rng(7)))
    fps = gsa._measure_sustained_fps(cap, duration_s=1.0)
    assert 20.0 < fps < 40.0


def test_slow_camera_thread_parks_latest_frame():
    # Option B mechanism: the background thread owns the slow camera and
    # parks each frame in the lock-guarded slot, so the run loop never
    # blocks on it. _FakeCam yields instantly, so this mostly checks the
    # thread fills the slot, honours the stop Event, and exits cleanly.
    ana = _bare_analyzer()
    ana._slow_stop = threading.Event()
    ana._slow_ready = threading.Event()
    ana._slow_frame = None
    ana._slow_lock = threading.Lock()
    ana._slow_thread = None
    cap = _FakeCam(_synthetic_frames(np.random.default_rng(3)))
    ana._slow_thread = threading.Thread(
        target=ana._slow_camera_loop, args=(cap,), daemon=True)
    ana._slow_thread.start()
    assert ana._slow_ready.wait(timeout=2.0), "thread never parked a frame"
    ana._slow_stop.set()
    ana._slow_thread.join(timeout=2.0)
    assert not ana._slow_thread.is_alive()
    with ana._slow_lock:
        assert ana._slow_frame is not None