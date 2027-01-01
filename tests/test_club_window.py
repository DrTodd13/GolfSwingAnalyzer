# tests/test_club_window.py
import pytest
import sc4pro_protocol as sc4
import club_window


def test_club_label_groups_known_and_renders_bare_otherwise():
    assert club_window.club_label(int(sc4.ClubType.W1)) == "W1 (Driver)"
    assert club_window.club_label(int(sc4.ClubType.U3)) == "U3 (Hybrid)"
    assert club_window.club_label(int(sc4.ClubType.I3)) == "I3 (Iron)"
    assert club_window.club_label(int(sc4.ClubType.PW)) == "PW (Wedge)"
    assert club_window.club_label(int(sc4.ClubType.PT)) == "PT (Putter)"
    # No group: the bare code (the device setting the user picks).
    assert club_window.club_label(int(sc4.ClubType.W5)) == "W5"
    assert club_window.club_label(int(sc4.ClubType.I7)) == "I7"


def _display_available():
    if club_window.tk is None:
        return False
    try:
        root = club_window.tk.Tk()
        root.destroy()
        return True
    except Exception:
        return False


def test_club_window_select_pushes_to_lm():
    # The menu seam: selecting a club pushes it to the LM client and refreshes
    # the label. select() is the same code path the menu commands invoke; a
    # real click would need a display and an event loop.
    if not _display_available():
        pytest.skip("no tkinter display")

    class _FakeLM:
        def __init__(self):
            self.club = int(sc4.ClubType.W1)
            self.set_club_calls = []

        def set_club(self, club):
            self.set_club_calls.append(int(club))
            self.club = int(club)

    lm = _FakeLM()
    win = club_window.ClubWindow(lm)
    try:
        win.select(int(sc4.ClubType.I7))
        assert lm.set_club_calls == [int(sc4.ClubType.I7)]
        assert lm.club == int(sc4.ClubType.I7)
        assert "I7 (Iron)" in win._label.cget("text")
    finally:
        win.close()