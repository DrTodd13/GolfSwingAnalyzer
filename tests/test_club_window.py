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
        win.select(int(sc4.ClubType.I3))
        assert lm.set_club_calls == [int(sc4.ClubType.I3)]
        assert lm.club == int(sc4.ClubType.I3)
        assert "I3 (Iron)" in win._label.cget("text")
    finally:
        win.close()


def test_window_close_guard_survives_wm_close(monkeypatch):
    # User WM-closes the Club window: tkinter's WM_DELETE_WINDOW handler
    # destroys the root, so the run loop's update() and cleanup's close() must
    # survive without raising or double-destroying. Hermetic (no display): a
    # fake tkinter whose root's update() raises TclError the way a destroyed
    # root does, and whose winfo_exists() reports the root gone.
    import club_window

    class _TclError(Exception):
        pass

    class _Root:
        def __init__(self):
            self.destroy_count = 0
            self.update_calls = 0

        def title(self, s):
            pass

        def config(self, **kw):
            pass

        def geometry(self, s):
            pass

        def update(self):
            self.update_calls += 1
            raise _TclError("broken window")  # destroyed-root behavior

        def destroy(self):
            self.destroy_count += 1

        def winfo_exists(self):
            return False  # root already gone (WM-closed)

    class _Label:
        def __init__(self, parent, text=None):
            self._text = text

        def pack(self, **kw):
            pass

        def config(self, **kw):
            if "text" in kw:
                self._text = kw["text"]

    class _Menu:
        def __init__(self, parent):
            pass

        def add_command(self, **kw):
            pass

    class _FakeTk:
        TclError = _TclError
        Tk = _Root
        Label = _Label
        Menu = _Menu

    monkeypatch.setattr(club_window, "tk", _FakeTk)

    class _FakeLM:
        def __init__(self):
            self.club = int(sc4.ClubType.W1)
            self.set_club_calls = []

        def set_club(self, club):
            self.set_club_calls.append(int(club))
            self.club = int(club)

    win = club_window.ClubWindow(_FakeLM())
    win.update()                # must not raise despite the destroyed root
    assert win._closed is True  # update() marked the window closed
    win.update()                # subsequent updates are no-ops
    assert win._root.update_calls == 1
    win.close()                 # idempotent: root already gone -> no destroy
    assert win._root.destroy_count == 0