# tests/test_voicecaddie_lm.py
from voicecaddie_lm import ShotInfo, ShotDeduper
import time


def _shot(shot_id=None, arrival=0.0, metrics=None):
    return ShotInfo(ball_hit=True, arrival=arrival,
                    metrics=metrics or {}, shot_id=shot_id)


def test_dedup_same_shot_id_within_window_rejected():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A1", arrival=0.3)) is False


def test_dedup_different_shot_id_accepted():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A2", arrival=0.3)) is True


def test_dedup_window_expiry_accepts():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(shot_id="A1", arrival=0.0)) is True
    assert d.should_accept(_shot(shot_id="A1", arrival=2.0)) is True


def test_dedup_no_id_uses_arrival_window():
    d = ShotDeduper(window_sec=1.5)
    assert d.should_accept(_shot(arrival=0.0)) is True
    assert d.should_accept(_shot(arrival=0.3)) is False   # burst duplicate
    assert d.should_accept(_shot(arrival=2.0)) is True    # next shot


def test_shot_info_is_frozen():
    # Ruling: the brief's version wrapped `assert False` in a try/except/pass,
    # which swallows the assertion and passes whether or not ShotInfo is frozen.
    # Assert the frozen invariant directly so an unfreeze regresses loudly.
    s = _shot()
    raised = False
    try:
        s.ball_hit = False
    except Exception:
        raised = True
    assert raised, "ShotInfo must be frozen"