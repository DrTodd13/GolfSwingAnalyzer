"""tkinter club-selection window for the analyzer's live run loop.

The live video is an OpenCV highgui window, which has no menu-bar API; the
club picker lives here as a separate, small tkinter window with a real menu
bar. tkinter is imported defensively (the analyzer degrades on headless
boxes); ClubWindow is only constructed when a display is available.
"""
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


class ClubWindow:
    """Separate tkinter window: menu bar to pick the club mid-session.

    One tk root per process: the analyzer's __init__ screen-width query
    destroys its root before run() constructs this window, so the two never
    coexist. The window is owned by the analyzer's run()/cleanup() lifecycle.
    """

    def __init__(self, lm_client):
        self._lm = lm_client
        self._root = tk.Tk()
        self._root.title("Club")
        self._label = tk.Label(self._root,
                               text=f"Selected: {club_label(lm_client.club)}")
        self._label.pack(padx=8, pady=6)
        menu = tk.Menu(self._root)
        for member in sc4.ClubType:
            menu.add_command(label=club_label(int(member)),
                             command=lambda m=member: self.select(int(m)))
        self._root.config(menu=menu)
        self._root.geometry("240x140")

    def select(self, club):
        """Push a club choice to the LM client and refresh the label.

        Public seam: the menu commands call this; tests call it directly.
        """
        self._lm.set_club(club)
        self._label.config(text=f"Selected: {club_label(club)}")

    def update(self):
        """Process pending tkinter events (menu clicks). Call each loop iter."""
        self._root.update()

    def close(self):
        """Destroy the window (analyzer cleanup)."""
        self._root.destroy()