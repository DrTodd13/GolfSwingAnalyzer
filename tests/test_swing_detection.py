# tests/test_swing_detection.py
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