# tests/test_club_window.py
import threading
import time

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


# ---------------------------------------------------------------------------
# Hermetic fake tkinter for ClubWindow's threaded design.
#
# ClubWindow runs its Tk event loop on a dedicated thread. These fakes drive
# that design without a display: mainloop() blocks until quit() and runs the
# after() callbacks that were scheduled, so close() and the WM-close handler
# behave as they do against real tkinter.
# ---------------------------------------------------------------------------
class _TclError(Exception):
    pass


class _Root:
    def __init__(self):
        self.destroy_count = 0
        self._alive = True
        self._quit = threading.Event()
        self._after_callbacks = []
        self._lock = threading.Lock()

    def title(self, s):
        pass

    def config(self, **kw):
        pass

    def geometry(self, s):
        pass

    def protocol(self, name, handler):
        pass

    def after(self, ms, fn):
        with self._lock:
            self._after_callbacks.append(fn)

    def mainloop(self):
        # Stand-in for tkinter's event loop: run the due after() callbacks,
        # then block until quit() ends the loop.
        while not self._quit.is_set():
            with self._lock:
                callbacks = self._after_callbacks
                self._after_callbacks = []
            for cb in callbacks:
                cb()
            time.sleep(0.005)

    def quit(self):
        self._quit.set()

    def destroy(self):
        self.destroy_count += 1
        self._alive = False

    def winfo_exists(self):
        return self._alive


class _Label:
    def __init__(self, parent, text=None):
        self._text = text

    def pack(self, **kw):
        pass

    def config(self, **kw):
        if "text" in kw:
            self._text = kw["text"]

    def cget(self, key):
        if key == "text":
            return self._text
        return None


class _Menu:
    def __init__(self, parent):
        pass

    def add_command(self, **kw):
        pass


class _Button:
    """Fake Button that records its command so tests can invoke it."""
    def __init__(self, parent, text=None, command=None):
        self._text = text or ""
        self._command = command

    def pack(self, **kw):
        pass

    def config(self, **kw):
        if "text" in kw:
            self._text = kw["text"]


class _FakeTk:
    TclError = _TclError
    Tk = _Root
    Label = _Label
    Menu = _Menu
    Button = _Button


class _FakeLM:
    def __init__(self):
        self.club = int(sc4.ClubType.W1)
        self.set_club_calls = []

    def set_club(self, club):
        self.set_club_calls.append(int(club))
        self.club = int(club)


def test_club_window_select_pushes_to_lm(monkeypatch):
    # The menu seam: selecting a club pushes it to the LM client and refreshes
    # the label. select() is the same code path the menu commands invoke.
    # Hermetic: the fake tkinter stands in for the real event loop, so this
    # runs without a display and never touches tkinter from the wrong thread.
    monkeypatch.setattr(club_window, "tk", _FakeTk)
    lm = _FakeLM()
    win = club_window.ClubWindow(lm)
    try:
        win._ui_ready.wait(timeout=5.0)  # wait for the UI thread to build
        win.select(int(sc4.ClubType.I3))
        assert lm.set_club_calls == [int(sc4.ClubType.I3)]
        assert lm.club == int(sc4.ClubType.I3)
        assert "I3 (Iron)" in win._label.cget("text")
    finally:
        win.close()


def test_quit_button_invokes_on_quit_and_stops_loop(monkeypatch):
    """Clicking Quit fires the on_quit callback and stops our own event loop.

    The analyzer passes an event.set as on_quit; when triggered, run()'s loop
    checks this flag each iteration and breaks through finally → cleanup(). That's
    a clean shutdown path (no Ctrl-C / Tcl teardown issues). This test verifies that
    the Quit button invokes on_quit exactly once AND sets _stop so mainloop exits.
    """
    monkeypatch.setattr(club_window, "tk", _FakeTk)

    quit_called = []

    def on_quit():
        quit_called.append(1)

    lm = _FakeLM()
    win = club_window.ClubWindow(lm, on_quit=on_quit)
    try:
        win._ui_ready.wait(timeout=5.0)  # wait for UI thread to build buttons
        # Simulate clicking the Quit button (command callback). We need access to
        # the Button instance; in real tkinter it's self._root.winfo_children() but
        # our fake doesn't track that — so we manually call _request_quit directly.
        # In production, tk.Button(self._root, text="Quit", command=self._request_quit)
        # means clicking invokes this same callback.
        win._request_quit()
        assert len(quit_called) == 1, "on_quit should be called exactly once"
        assert win._stop.is_set(), "_stop must be set so mainloop exits cleanly"
    finally:
        win.close()


def test_window_close_guard_survives_wm_close(monkeypatch):
    # User WM-closes the Club window: the WM_DELETE_WINDOW handler ends the
    # event loop and tears the root down exactly once; a later close() must be
    # an idempotent no-op (no double-destroy, no raise). Hermetic: the fake
    # tkinter's mainloop() blocks until quit(), like the real one.
    monkeypatch.setattr(club_window, "tk", _FakeTk)
    win = club_window.ClubWindow(_FakeLM())
    win._ui_ready.wait(timeout=5.0)  # UI built; the thread is now in mainloop
    # Simulate the user clicking the window's close button.
    win._on_wm_close()
    win._thread.join(timeout=5.0)  # the thread tears down and exits
    assert win._closed is True
    assert win._root.destroy_count == 1
    # A second close() is a no-op: the root was already destroyed.
    win.close()
    assert win._root.destroy_count == 1


def test_club_window_runs_tkinter_on_dedicated_thread(monkeypatch):
    # Crash fix (tkinter+OpenCV "NULL tstate" conflict on Windows): the club
    # window's tkinter event loop must NOT run on the main thread, because the
    # main thread also runs cv2.imshow/waitKey and interleaved event loops
    # corrupt CPython's thread state. So ClubWindow must spin up its own thread
    # and create the Tk root there. Hermetic (no display): a fake tkinter whose
    # Tk() records the thread that constructed it.
    import club_window
    import threading
    import time

    class _TclError(Exception):
        pass

    creator_thread_ids = []

    class _Root:
        def __init__(self):
            creator_thread_ids.append(threading.get_ident())

        def title(self, s):
            pass

        def config(self, **kw):
            pass

        def geometry(self, s):
            pass

        def mainloop(self):
            pass

        def destroy(self):
            pass

        def winfo_exists(self):
            return True

        def protocol(self, *args, **kw):
            pass

        def after(self, ms, fn):
            pass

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

        def set_club(self, club):
            self.club = int(club)

    win = club_window.ClubWindow(_FakeLM())
    # Wait for the dedicated tkinter thread to construct the root.
    for _ in range(300):
        if creator_thread_ids:
            break
        time.sleep(0.01)
    else:
        pytest.fail("Tk root was never created")

    main_thread_id = threading.get_ident()
    assert creator_thread_ids[0] != main_thread_id, (
        "Tk root created on the main thread — tkinter and OpenCV would share "
        "the main thread's event loop (NULL tstate crash)")
    win.close()