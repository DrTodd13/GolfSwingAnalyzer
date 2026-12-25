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


class _RecordingCap:
    """Stand-in for cv2.VideoCapture that records opens and treats a
    resolution change on an already-streaming capture as the crash it is.

    Measured on the laptop (diag6): MSMF permanently breaks a capture when
    set() reconfigures it after streaming started -- the next read() dies
    with a Mat step assertion and no settle/retry repairs it. Any
    set-after-read therefore raises cv2.error, so an implementation that
    reconfigures a live capture fails loudly here instead of silently
    corrupting the run on real hardware.
    """

    def __init__(self, camera_id, opens, fail_first_read=False):
        self.camera_id = camera_id
        self._w = None
        self._h = None
        self._streamed = False
        self._fail_first_read = fail_first_read
        self._failed = False
        opens.append(self)

    def isOpened(self):
        return True

    def set(self, prop, value):
        if prop == gsa.cv2.CAP_PROP_FRAME_WIDTH:
            self._w = value
        elif prop == gsa.cv2.CAP_PROP_FRAME_HEIGHT:
            self._h = value
        if self._streamed:
            raise gsa.cv2.error("set() on a streaming capture")

    def read(self):
        if self._fail_first_read and not self._failed:
            self._failed = True
            raise gsa.cv2.error("simulated refused mode")
        self._streamed = True
        return True, None

    def release(self):
        pass


def _install_fake_capture(monkeypatch, opens, fail_first=False):
    """Point gsa.cv2.VideoCapture at _RecordingCap and count opens."""
    def _factory(camera_id):
        return _RecordingCap(camera_id, opens, fail_first_read=fail_first and len(opens) == 0)
    monkeypatch.setattr(gsa.cv2, "VideoCapture", _factory)


def test_probe_reopens_fresh_capture_per_candidate(monkeypatch):
    # Regression (laptop-measured): the old single-capture probe reconfigured
    # the live capture for the 720p candidate AFTER it had streamed frames,
    # which MSMF turns into a permanent read crash. The probe must test every
    # candidate on a FRESH capture. Constant 30 fps on every mode: the fps tie
    # breaks to the larger frame (1280x720, the last candidate probed), so the
    # live capture is returned directly -- exactly two opens, no re-set.
    opens = []
    _install_fake_capture(monkeypatch, opens)
    monkeypatch.setattr(gsa, "_measure_sustained_fps", lambda cap, duration_s=1.0: 30.0)

    cap, best = gsa._probe_resolution_fps(1, (640, 480))

    assert best == ((1280, 720), 30.0)
    assert len(opens) == 2, "each candidate must be probed on a fresh capture"
    assert [(c._w, c._h) for c in opens] == [(640, 480), (1280, 720)]
    # The returned capture is the winning candidate's own live stream.
    assert cap is opens[1]
    assert cap._w == 1280 and cap._h == 720
    assert cap._streamed


def test_probe_reopens_at_winning_mode_when_it_was_not_last(monkeypatch):
    # 640x480 delivers 30 fps but 1280x720 only 20, so the winner is the FIRST
    # candidate while the live capture is from the LAST. The probe must reopen
    # a fresh capture at the winning mode rather than reconfigure the streaming
    # 720p one (which MSMF crashes) -- three opens, no set-after-read.
    opens = []
    _install_fake_capture(monkeypatch, opens)

    def _fps_by_mode(cap, duration_s=1.0):
        return 30.0 if (cap._w, cap._h) == (640, 480) else 20.0

    monkeypatch.setattr(gsa, "_measure_sustained_fps", _fps_by_mode)

    cap, best = gsa._probe_resolution_fps(1, (640, 480))

    assert best == ((640, 480), 30.0)
    assert len(opens) == 3, "two candidates + one reopen at the winning mode"
    assert cap._w == 640 and cap._h == 480
    assert cap._streamed, "reopened capture must be verified with a real read"


def test_probe_skips_candidate_whose_read_raises(monkeypatch):
    # A driver that refuses a mode can make the verification read raise
    # cv2.error (what the failed stream selection looks like from here). The
    # probe must treat it as a rejected candidate and continue on a fresh
    # capture instead of crashing the whole run. Only 720p applies here, so
    # it is both the winner and the last candidate: returned live, two opens.
    opens = []
    _install_fake_capture(monkeypatch, opens, fail_first=True)
    monkeypatch.setattr(gsa, "_measure_sustained_fps", lambda cap, duration_s=1.0: 30.0)

    cap, best = gsa._probe_resolution_fps(1, (640, 480))

    assert best == ((1280, 720), 30.0)
    assert len(opens) == 2
    assert cap is opens[1]
    assert not opens[0]._streamed, "the failing candidate must never have streamed"