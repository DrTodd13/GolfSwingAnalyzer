# tests/test_capture.py
import golf_swing_analyzer as gsa


def test_capture_key_action_maps_s_n_q():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(ord('s')) == 'good'
    assert ana._capture_key_action(ord('n')) == 'bad'
    assert ana._capture_key_action(ord('q')) == 'quit'


def test_capture_key_action_ignores_other_keys():
    ana = gsa.GolfSwingAnalyzer.__new__(gsa.GolfSwingAnalyzer)
    assert ana._capture_key_action(27) is None   # ESC
    assert ana._capture_key_action(ord('x')) is None
    assert ana._capture_key_action(-1) is None   # no key (waitKey returns -1)