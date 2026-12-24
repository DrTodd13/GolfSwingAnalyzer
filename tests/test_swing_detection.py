# tests/test_swing_detection.py
import cv2
from collections import deque

import numpy as np

from swing_detection import MotionAnalyzer, FrameMotion


def test_static_frame_zero_energy():
    ma = MotionAnalyzer()
    g = np.zeros((1280, 720), np.uint8)
    fm = ma.analyze(g)  # primes internal prev
    assert isinstance(fm, FrameMotion)
    assert fm.energy == 0.0
    assert fm.centroid is None


def test_moving_square_high_energy_and_centroid():
    ma = MotionAnalyzer()
    g1 = np.zeros((1280, 720), np.uint8)
    ma.analyze(g1)
    g2 = g1.copy()
    # 200x200 white square centered at (110, 110) in (x, y).
    # The plan's original fixture (20x20 @ rows/cols 100:120) cannot satisfy
    # `energy > 1.0` under the design-doc metric E = mean|diff_small|: the
    # 720x1280 -> 90x160 downscale is 8x per axis, diluting a 20x20 patch to
    # a mean of ~0.11 (255 * 400 / 921600). A 200x200 patch centered on the
    # same point gives E = 255 * 40000 / 921600 = 11.07 > 1.0 with margin,
    # and keeps the centroid exactly (109.5, 109.5) ~= (110, 110).
    g2[10:210, 10:210] = 255
    fm = ma.analyze(g2)
    assert fm.energy > 1.0
    assert fm.centroid is not None
    # centroid of the square ≈ (110, 110) in (x, y)
    assert abs(fm.centroid[0] - 110) <= 3
    assert abs(fm.centroid[1] - 110) <= 3


# --- Task 2: SwingDetector (fusion + walk-vs-swing discrimination) --------
from swing_detection import SwingDetector

def _fm(energy, cx=None, cy=None):
    return FrameMotion(energy=energy, centroid=(cx, cy) if cx is not None else None)

def _run(det, energies, centroids=None):
    """Feed a sequence; return list of (frame_index, SwingEvent)."""
    out = []
    n = len(energies)
    for i, e in enumerate(energies):
        c = centroids[i] if centroids else (None, None)
        ev = det.update(_fm(e, c[0], c[1]))
        if ev:
            out.append((i, ev))
    return out

def test_swing_burst_detected():
    det = SwingDetector(fps=30)
    energies = [0.1] * 150 + [2.5] * 30 + [0.1] * 90
    # centroid stable during burst (pivots in place)
    centroids = [(300, 200)] * len(energies)
    events = _run(det, energies, centroids)
    assert len(events) == 1
    idx, ev = events[0]
    assert ev.peak_frame >= 0
    assert ev.confidence > 0.5

def test_walking_rejected():
    det = SwingDetector(fps=30)
    # 10s sustained moderate energy, centroid drifts across frame (walking)
    energies = [0.6] * 300
    centroids = [(50 + i * 2, 200) for i in range(300)]
    events = _run(det, energies, centroids)
    assert len(events) == 0

def test_illumination_drift_ignored():
    det = SwingDetector(fps=30)
    # baseline creeps 0.1 -> 0.3 over 10s, no burst
    energies = [0.1 + 0.2 * (i / 300.0) for i in range(300)]
    events = _run(det, energies)
    assert len(events) == 0

def test_cooldown_allows_second_swing():
    det = SwingDetector(fps=30)
    def burst():
        return [2.5] * 30
    def quiet(n):
        return [0.1] * n
    seq = quiet(150) + burst() + quiet(60) + quiet(120) + burst() + quiet(60)
    cent = [(300, 200)] * len(seq)
    events = _run(det, seq, cent)
    assert len(events) == 2  # cooldown must expire between bursts


# --- Task 3: integration smoke test (GolfSwingAnalyzer wiring) -----------

def test_analyzer_emits_event_on_synthetic_burst():
    """Wire-level smoke test: a synthetic burst through the real classes
    produces exactly one event."""
    from golf_swing_analyzer import GolfSwingAnalyzer
    # Use a minimal instance that does not open cameras.
    ana = GolfSwingAnalyzer.__new__(GolfSwingAnalyzer)
    ana.motion = MotionAnalyzer()
    ana.detector = SwingDetector(fps=30)
    ana.frame_count = 0
    ana.events = []
    # Feed 200 quiet frames, then a 30-frame burst, then quiet frames again.
    # The trailing quiet run is required: the detector's hysteresis trailing
    # edge closes a burst only when the smoothed energy drops back below
    # k2 * baseline, which never happens while the burst keeps feeding (the
    # plan's original sequence ended mid-burst and could not emit an event).
    for i in range(200):
        ana._process_motion(0.05)
    for i in range(30):
        ana._process_motion(2.5)
    for i in range(30):
        ana._process_motion(0.05)
    assert len(ana.events) == 1


# --- Task 3b: end-to-end clip saving through process_frame() --------------

class _FakeCam:
    """Stand-in for cv2.VideoCapture: yields pre-generated frames."""

    def __init__(self, frames):
        self._frames = frames

    def read(self):
        frame = next(self._frames, None)
        if frame is None:
            return False, None
        return True, frame

    def release(self):
        """No-op: cleanup() calls release() on every capture."""


def _synthetic_frames(rng):
    """330 frames of 640x480 BGR: quiet noise floor, then a 30-frame burst.

    Quiet frames carry per-pixel 0/1 noise so consecutive-frame energy is a
    small constant (~0.25 on the 160x90 thumbnail): the detector's baseline.
    The burst (frames 200-229) paints a 200x200 square whose brightness
    blinks 64 <-> 224 every frame: mean |diff| stays ~28 (>> k1*baseline)
    while the largest blob's centroid stays fixed at (300, 200), so the
    compactness gate sees a pivot-in-place, not a translate.
    """
    base = np.full((480, 640, 3), 100, np.int16)
    for i in range(330):
        frame = base + rng.integers(0, 2, (480, 640, 3), np.int16)
        if 200 <= i < 230:
            frame[100:300, 200:400] = 224 if i % 2 else 64
        yield frame.astype(np.uint8)


def test_swing_clip_saved_end_to_end(tmp_path):
    """process_frame() drives detection AND the clip-save path end to end.

    The offline test covers detection on the real clip; this guards the save
    wiring that nothing else touches: fake cameras feed real process_frame()
    frames, the detector emits, _begin/_advance snapshot and append, and
    save_swing_video writes the mp4. No VideoCapture writes, no tkinter.
    """
    from golf_swing_analyzer import GolfSwingAnalyzer

    # Build via __new__ to skip __init__ (which opens real cameras and
    # creates a GUI window); set only the attributes process_frame/save use.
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
    ana.post_motion_frames = 60  # int(fps * post_swing_seconds=2)
    ana.current_frame1 = None
    ana.current_frame2 = None
    ana.fps = 30
    ana.output_dir = str(tmp_path)
    ana.roi_box = (100, 100, 300, 200)  # ints: combine_frames draws it directly
    ana.screen_width = 1280  # resize no-op -> output is 1280x480

    rng = np.random.default_rng(20261211)
    ana.cap1 = _FakeCam(_synthetic_frames(rng))
    ana.cap2 = _FakeCam(_synthetic_frames(np.random.default_rng(20261212)))

    for _ in range(330):
        assert ana.process_frame()

    # One event; clip = 150-frame pre-roll (buffer) + 60 post-roll frames.
    assert len(ana.events) == 1
    ev = ana.events[0]
    assert ev.start_frame == 200  # first burst frame: smoothed already >> k1*baseline
    assert ev.start_frame <= ev.peak_frame <= ev.end_frame

    clips = sorted(tmp_path.glob("swing_*.mp4"))
    assert len(clips) == 1
    cap = cv2.VideoCapture(str(clips[0]))
    assert cap.isOpened()
    try:
        assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == 210
        assert int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) == 1280
        assert int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 480
    finally:
        cap.release()