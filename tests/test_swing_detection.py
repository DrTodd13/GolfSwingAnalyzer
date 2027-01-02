# tests/test_swing_detection.py
import math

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
    # Centroids sweep a full 220 px-radius arc during the burst: a real swing
    # traces the club path, and the compactness floor rejects in-place
    # pivots (see test_compact_motion_burst_rejected). Spread 220 px clears
    # the 206 px fallback floor and stays under the 305 px fallback cap.
    centroids = [(300, 200)] * len(energies)
    for i in range(150, 180):
        a = (i - 150) * 2 * math.pi / 30
        centroids[i] = (300 + 220 * math.cos(a), 200 + 220 * math.sin(a))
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
    # Each burst sweeps a 220 px-radius arc (clears the 206 px fallback
    # floor); quiet frames rest at the arc center (300, 200).
    cent = [(300, 200)] * len(seq)
    for start in (150, 360):
        for i in range(start, start + 30):
            a = (i - start) * 2 * math.pi / 30
            cent[i] = (300 + 220 * math.cos(a), 200 + 220 * math.sin(a))
    events = _run(det, seq, cent)
    assert len(events) == 2  # cooldown must expire between bursts


def test_compact_motion_burst_rejected():
    """Garage regression: movement-then-pause bursts must not emit an event.

    Walking a few steps in a small garage, shifting weight or reaching
    produces short, compact bursts that clear the ratio, duration and
    spread-cap gates exactly like a swing does (garage batch 2026-12-25:
    clip 1 f81-90, ratio 2.25, spread 34 px, ~0.33 s, accepted as a swing).
    A real swing sweeps an arc, so burst centroids must also travel at
    least a minimum spread; compact in-place motion is rejected instead.
    """
    det = SwingDetector(fps=30)
    # Clip-1-like movement burst: quiet ~0.5, then 10 frames of ~1.5-1.9
    # (ratio ~2.3), then quiet. Centroid jitters on a small ring (radius
    # 34 px) around (158, 453) -- far below any spread cap or floor.
    energies = ([0.5] * 300
                + [1.66, 0.08, 1.57, 1.89, 0.07,
                   1.54, 1.48, 0.08, 1.39, 0.07]
                + [0.5] * 60)
    ring = [(158 + 34 * math.cos(k * 2 * math.pi / 10),
             453 + 34 * math.sin(k * 2 * math.pi / 10)) for k in range(10)]
    centroids = [(158, 453)] * 300 + ring + [(158, 453)] * 60
    events = _run(det, energies, centroids)
    assert len(events) == 0


def test_single_frame_flicker_dip_does_not_end_burst():
    """Garage regression: a 50 Hz flicker dip must not fragment a swing burst.

    Mains-powered lighting aliases to a ~10 Hz dip at 30 fps capture: every
    third frame's energy collapses to ~0.05, and the 9-frame smoothed value
    can drop just below k2*baseline on a dip frame mid-swing. In the
    2026-12-25 garage batch (clip 5), that single frame (f82: smoothed 0.92
    < k2*B 0.95) ended the burst on the trailing edge; the quiet-gap re-arm
    gate then blocked the remaining swing body (f83-102, smoothed 1.12-2.01,
    never above k1*B long enough to re-quiet) and the real swing was missed.
    Swing motion is continuous, so a burst may only end on a genuine pause:
    quiet_min_frames consecutive sub-k2 frames -- the same gap the re-arm
    gate already requires.
    """
    det = SwingDetector(fps=30)
    # Quiet baseline B=0.64 (k1*B=1.28, k2*B=1.216), then a flickering swing:
    # [1.7, 1.7, 1.7, 0.03] period 4 gives smoothed ~1.33 between dips and
    # ~1.14 on a dip (the dip dips just under k2*B; period 4 does not divide
    # the 9-frame smooth window, unlike period 3 which would pin smoothed
    # constant). Then quiet. Centroids sweep a 220 px-radius arc so the
    # burst spread clears the floor/cap band for the whole sweep.
    energies = ([0.64] * 400
                + [1.7, 1.7, 1.7, 0.03] * 10
                + [0.64] * 60)
    motion = list(range(400, 400 + 40))
    dip_frames = [i for i in motion if energies[i] < 0.1]
    cent = [(300, 200)] * len(energies)
    for i in motion:
        a = (i - 400) * 2 * math.pi / 40
        cent[i] = (300 + 220 * math.cos(a), 200 + 220 * math.sin(a))
    events = _run(det, energies, cent)
    assert len(events) == 1
    _, ev = events[0]
    assert ev.start_frame <= ev.peak_frame <= ev.end_frame
    # The burst must survive every single-frame flicker dip and end only
    # after the motion stops; pre-fix it terminated on the first dip.
    assert ev.end_frame > motion[-1]
    assert all(d < ev.end_frame for d in dip_frames)


def test_merged_walk_burst_floor_rejected():
    """Garage clip-1 regression (stage-2 replay, 2026-12-26): the
    flicker-tolerant hold can merge a wander into one long burst. Clip 1's
    walk (centroid path (174,455)->(152,419)->...->(63,317) — drift, never an
    arc) held 29 frames at sm 0.91-1.18 around k2B and reached spread 134 px
    on a (492, 878) frame (diag ~= 1006.5) = 0.133 of the diagonal. Under the
    old 0.13 floor (130.8 px) that cleared by 3 px and was accepted as a
    swing; the 0.14 floor (140.9 px) rejects it. A clip-5-like swing
    (spread 175 px = 0.173 of the diagonal) must stay accepted."""
    shape = (492, 878)

    def _emit(det, radius, center=(300, 400)):
        """400 quiet frames, a 10-frame circular sweep, then quiet to end.

        Burst centroids sit on a full circle around `center`, so the burst
        mean is the center and the gate's max-distance-from-mean spread
        equals `radius` exactly — no incidental centroid geometry to tune
        around. Quiet frames carry the center as their centroid (as the
        other burst tests do): the few-centroids gate counts every entry
        of _burst_centroids, including the trailing quiet frames that end
        the burst, and would reject a short burst over Nones otherwise."""
        events = []
        n_pre, n_burst, n_post = 400, 10, 20
        for i in range(n_pre):
            ev = det.update(FrameMotion(energy=0.05, centroid=center,
                                        shape=shape))
            if ev:
                events.append((i, ev))
        for j in range(n_burst):
            a = 2 * math.pi * j / n_burst
            ev = det.update(FrameMotion(
                energy=2.5,
                centroid=(center[0] + radius * math.cos(a),
                          center[1] + radius * math.sin(a)),
                shape=shape))
            if ev:
                events.append((n_pre + j, ev))
        for i in range(n_post):
            ev = det.update(FrameMotion(energy=0.05, centroid=center,
                                        shape=shape))
            if ev:
                events.append((n_pre + n_burst + i, ev))
        return events

    # Wander-like burst: spread 134 px sits between the old floor (130.8)
    # and the new one (140.9) -> must be rejected.
    det = SwingDetector(fps=30)
    assert len(_emit(det, 134)) == 0
    # Control: a real swing's spread (clip-5 chained: 174 px) must survive.
    det = SwingDetector(fps=30)
    assert len(_emit(det, 175)) == 1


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
    # Centroids: quiet frames rest at (300, 200); the 30 burst frames sweep a
    # 220 px-radius arc -- spread 220 px clears the 206 px fallback floor
    # (no frame shape is passed) and stays under the 305 px cap.
    for i in range(200):
        ana._process_motion(0.05, centroid=(300, 200))
    for j in range(30):
        a = j * 2 * math.pi / 30
        ana._process_motion(2.5, centroid=(300 + 220 * math.cos(a),
                                           200 + 220 * math.sin(a)))
    for j in range(30):
        ana._process_motion(0.05, centroid=(300, 200))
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
    blinks 64 <-> 224 every frame: mean |diff| stays >> k1*baseline. The
    square's center also sweeps a 110 px-radius arc (centered (300, 240))
    so the blob centroid traces a club-path-like arc: the resulting spread
    (~135 px) sits inside the [104, 166] px band the compactness gates
    derive from the 640x480 frame diagonal.
    """
    base = np.full((480, 640, 3), 100, np.int16)
    for i in range(330):
        frame = base + rng.integers(0, 2, (480, 640, 3), np.int16)
        if 200 <= i < 230:
            a = (i - 200) * 2 * math.pi / 30
            cx = int(round(300 + 110 * math.cos(a)))
            cy = int(round(240 + 110 * math.sin(a)))
            frame[cy - 100:cy + 100, cx - 100:cx + 100] = 224 if i % 2 else 64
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
        # Absolute trimming: max_duration=4.0 → keep first 4s of frames at fps=30.
        expected_frames = int(4.0 * ana.fps)   # 120 frames for default 4-second trim
        assert int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) == expected_frames
        assert int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) == 1280
        assert int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) == 480
    finally:
        cap.release()