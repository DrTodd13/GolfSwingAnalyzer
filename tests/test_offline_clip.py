# tests/test_offline_clip.py
import os

import cv2
import pytest

from swing_detection import MotionAnalyzer, SwingDetector

# The reference clip lives at the repo root and is gitignored (it ships on
# the dev machine, not in CI). Resolve it relative to this file instead of
# the cwd, and skip cleanly when absent so CI stays green.
CLIP = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                    os.pardir, "swing0_14s.mp4")


@pytest.mark.skipif(not os.path.exists(CLIP),
                    reason="reference clip is gitignored; present on dev machine")
def test_offline_clip_detects_single_swing_near_f228():
    cap = cv2.VideoCapture(CLIP)
    assert cap.isOpened()
    # Capture fps before release(): after release(), get() returns -1, which
    # would corrupt the walking window below.
    fps = cap.get(cv2.CAP_PROP_FPS)
    ma = MotionAnalyzer()
    det = SwingDetector(fps=fps)
    events = []
    idx = 0
    while True:
        ok, frame = cap.read()
        if not ok:
            break
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        fm = ma.analyze(gray)
        ev = det.update(fm, ball_present=False)
        if ev:
            events.append((idx, ev))
        idx += 1
    cap.release()

    # Exactly one event. The known false-positive bursts (walking f101-139,
    # approach f162-182) both sit INSIDE the emit window checked below, so
    # the window check alone cannot catch a detector that fires on them --
    # the start_frame checks are the real regression guard.
    assert len(events) == 1, f"expected exactly 1 event, got {len(events)}"
    emit_idx, ev = events[0]

    # reference peak is f228 (t=7.67s); allow generous tolerance for tuning
    assert abs(ev.peak_frame - 228) <= 30

    # Measured FP bursts on this clip (native fps ~29.74): the walk burst
    # spans f101-139 (centroid spread 332 px) and the approach ramp f162-182
    # (spread 586 px); the swing burst is f190-242. An event claiming either
    # FP span as its start means the gates regressed.
    assert not 101 <= ev.start_frame <= 139, "fired on the walking burst"
    assert not 162 <= ev.start_frame <= 182, "fired on the approach burst"

    # Documented intent: emits stay inside the active window (t in 3.2-11.7s)
    # rather than the walk segments at the clip's ends.
    walking_start = int(3.2 * fps)
    walking_end = int(11.7 * fps)
    assert walking_start <= emit_idx <= walking_end, "emit outside active window"