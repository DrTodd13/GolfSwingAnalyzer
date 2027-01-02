"""tkinter club-selection window for the analyzer's live run loop.

The live video is an OpenCV highgui window, which has no menu-bar API; the
club picker lives here as a separate, small tkinter window with a real menu
bar. tkinter is imported defensively (the analyzer degrades on headless
boxes); ClubWindow is only constructed when a display is available.

Threading: the tkinter event loop runs on a DEDICATED daemon thread, not the
analyzer's main thread. The main thread runs the OpenCV highgui loop
(cv2.imshow / cv2.waitKey); tkinter and OpenCV each run an event loop, and
nesting them on one thread corrupts CPython's thread state on Windows
(Fatal Python error: PyEval_RestoreThread ... current Python thread state is
NULL — a known tkinter+OpenCV conflict, e.g. opencv/opencv#23603). ClubWindow
therefore creates its Tk root and runs mainloop() on its own thread. close()
is marshalled to that thread through a polling after() callback, because
tkinter is not thread-safe.
"""
import threading

try:
    import tkinter as tk
except ImportError:  # headless environments lack python3-tk; degrade instead
    tk = None

import sc4pro_protocol as sc4

# ClubType bytes that carry a known group; the rest render as the bare code.
# The physical club mapping (which W-code is a 5-wood) is a device setting the
# analyzer cannot verify, so the code is the truth: it is what the launch
# monitor reports in seq=1 and what the menu selects.
_GROUPS = {
    int(sc4.ClubType.W1): "Driver",
    int(sc4.ClubType.U3): "Hybrid",
    int(sc4.ClubType.I3): "Iron",
    int(sc4.ClubType.PW): "Wedge",
    int(sc4.ClubType.PT): "Putter",
}


def club_label(code):
    """Display label for a ClubType byte: 'W1 (Driver)', else the bare code."""
    name = sc4.ClubType(code).name
    group = _GROUPS.get(int(code))
    return f"{name} ({group})" if group else name


# Golf names for the clubs that have no loft number in their ClubType name.
# Every remaining member is W/U/I + digit, so club_name derives '<n>-<type>'
# from the enum name and this table only carries the exceptions.
_SPECIAL_CLUB_NAMES = {
    sc4.ClubType.W1: "driver",
    sc4.ClubType.PW: "pitching wedge",
    sc4.ClubType.GW: "gap wedge",
    sc4.ClubType.SW: "sand wedge",
    sc4.ClubType.LW: "lob wedge",
    sc4.ClubType.PT: "putter",
}
_CLUB_TYPE_WORDS = {"W": "wood", "U": "hybrid", "I": "iron"}


def club_name(code):
    """Golf name for a ClubType byte ('4-iron'); unknown bytes render bare.

    Numbered clubs take their loft off the enum name (W5 -> '5-wood', U3 ->
    '3-hybrid', I4 -> '4-iron'): per _GROUPS the code is the truth of what
    club was hit, so its own number names it. W1 and the lettered wedges /
    putter use spelled-out names. An out-of-range byte falls back to its bare
    code -- clip metadata comes from the device and must never crash render.
    """
    try:
        member = sc4.ClubType(code)
    except (ValueError, TypeError):
        return str(code)
    special = _SPECIAL_CLUB_NAMES.get(member)
    if special is not None:
        return special
    name = member.name                      # numbered club: 'W5', 'U3', 'I4'
    # Invariant: every non-special ClubType member is W/U/I + digit, so the
    # prefix always has a type word here.
    return f"{name[1:]}-{_CLUB_TYPE_WORDS[name[0]]}"


class ClubWindow:
    """Separate tkinter window: menu bar to pick the club mid-session.

    The tkinter event loop runs on a dedicated daemon thread (see the module
    docstring), so it never shares the analyzer's main thread with OpenCV.
    One tk root per process: the analyzer's __init__ screen-width query
    destroys its root before run() constructs this window, so the two never
    coexist. The window is owned by the analyzer's run()/cleanup() lifecycle:
    run() constructs it, cleanup() calls close().
    """

    def __init__(self, lm_client, on_quit=None):
        """on_quit is invoked when the Quit button (or WM close) is clicked;
        pass a callable that signals the analyzer to exit cleanly."""
        self._lm = lm_client
        self._root = None
        self._label = None
        self._closed = False
        self._on_quit = on_quit
        # Set by close() or a WM-close. The tkinter thread's poll() sees it and
        # quits the loop. threading.Event is thread-safe, so close() can set it
        # from the analyzer's thread.
        self._stop = threading.Event()
        # Set once the Tk root and widgets exist, so callers (and tests) can
        # wait for the UI before touching _label.
        self._ui_ready = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="club-window")
        self._thread.start()

    def _run(self):
        """Build the UI and run the tkinter event loop on this thread."""
        try:
            self._root = tk.Tk()
            self._root.title("Club")
            self._label = tk.Label(self._root,
                                   text=f"Selected: {club_label(self._lm.club)}")
            self._label.pack(padx=8, pady=6)
            menu = tk.Menu(self._root)
            for member in sc4.ClubType:
                menu.add_command(label=club_label(int(member)),
                                 command=lambda m=member: self.select(int(m)))
            self._root.config(menu=menu)
            self._root.geometry("240x140")
            # Quit button exits the application cleanly through on_quit.
            btn = tk.Button(self._root, text="Quit", command=self._request_quit)
            btn.pack(padx=8, pady=(0, 6))

            # Let the window manager's close button end the loop cleanly
            # instead of destroying the root out from under the event loop.
            self._root.protocol("WM_DELETE_WINDOW", self._on_wm_close)
            self._ui_ready.set()
            # Poll for a close() request; tkinter is not thread-safe, so
            # close() only sets _stop and this callback acts on it.
            self._root.after(100, self._poll)
            self._root.mainloop()
        finally:
            self._teardown()

    def _teardown(self):
        """Destroy the root exactly once, after the event loop ends."""
        try:
            if self._root is not None and self._root.winfo_exists():
                self._root.destroy()
        except tk.TclError:
            pass
        self._closed = True

    def _poll(self):
        """Turn a close() request into a quit() on the tkinter thread."""
        if self._stop.is_set():
            self._root.quit()
        else:
            self._root.after(100, self._poll)

    def _request_quit(self):
        """Quit button handler: request clean shutdown and stop our own loop."""
        if self._on_quit is not None:
            self._on_quit()          # signal analyzer to exit via cleanup()
        self._stop.set()             # end the tkinter event loop on this thread

    def _on_wm_close(self):
        self._stop.set()
        try:
            self._root.quit()
        except tk.TclError:
            pass

    def select(self, club):
        """Push a club choice to the LM client and refresh the label.

        Public seam: the menu commands call this (on the tkinter thread);
        tests may call it directly.
        """
        self._lm.set_club(club)
        if self._label is not None:
            self._label.config(text=f"Selected: {club_label(club)}")

    def close(self):
        """Stop the event loop and destroy the window (analyzer cleanup).

        Idempotent and safe from any thread: close() sets _stop, which the
        tkinter thread's poll() turns into a quit() within ~100 ms, then joins
        the thread so cleanup doesn't race its teardown.
        """
        if self._closed:
            return
        self._stop.set()
        self._thread.join(timeout=2.0)