# tests/test_offline_clip.py
import cv2
from swing_detection import MotionAnalyzer, SwingDetector

def test_offline_clip_detects_single_swing_near_f228():
    cap = cv2.VideoCapture("swing0_14s.mp4")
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
    assert len(events) >= 1, "no swing detected"
    peak_frame = max(e[1].peak_frame for e in events)
    # reference peak is f228 (t=7.67s); allow generous tolerance for tuning
    assert abs(peak_frame - 228) <= 30
    # walking segments (t<3.2s and t>11.7s) must not fire
    walking_start = int(3.2 * fps)
    walking_end = int(11.7 * fps)
    for idx, ev in events:
        assert not (idx < walking_start or idx > walking_end), "false positive during walking"