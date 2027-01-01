# Club Selection Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let the user pick the golf club in the running analyzer (default driver), show it on the status line, and push it to the SC4 Pro so clips and seq=1 metadata report it.

**Architecture:** A new `club_window.py` (tkinter menu window + pure `club_label` helper) owns the UI; `VoiceCaddieLM` stores the selection and forwards it to `Sc4ProDriver.set_club`, which schedules a club-only `DeviceSetting1` write onto the BLE asyncio loop via `run_coroutine_threadsafe` (thread-safe). The analyzer's `run()` creates/updates/closes the window and appends the club to the status overlay.

**Tech Stack:** Python 3, asyncio + bleak (BLE), tkinter (menu window, degrades to `None` headless), OpenCV highgui (video), pytest.

**Spec:** `docs/superpowers/specs/2026-12-31-club-selection-design.md`

## Global Constraints

- Live preview stays byte-identical: do NOT touch `combine_frames_side_by_side`, `_compose_clip_frame`, or `lm_overlay_lines`.
- `config.py` is a tracked example; the laptop owns a private copy sync never overwrites. This feature adds **no config key** — do not edit `config.py`.
- `Sc4ProDriver`'s own club default stays `W5` so `lm_probe.py` is untouched; only the analyzer/LM path defaults to driver (`W1`).
- No `--club` CLI flag, no persistence (per-session selection). Do not edit `run_analyzer.py`.
- `run_capture` is intentionally NOT touched (it never starts `lm_client`).
- Commits go through the eval `commit` namespace only (`commit.draft()` → `d.only(<exact paths>)` → `d.commit(...)`); never `git add -A`, never stage `runs/`.
- Test command: `venv/bin/python -m pytest` (baseline **116 passed**).

## Review Focus

Five input classes / failure modes the spec implies; each is pinned to a task's test below.

1. **Club selected while the LM is disconnected** → the choice must survive to the next connect (driver is constructed with `club=self._club`). → Task 2, `test_set_club_choice_applies_at_next_connect`.
2. **Club selected during the connect/handshake window** (driver ref not yet published) → must not be lost; `_run_session` re-applies it after arming. → Task 2, `test_club_chosen_during_handshake_is_reapplied`.
3. **BLE write fails mid-session** → `set_club` must not raise out of the fire-and-forget scheduled coroutine; the failure is logged. → Task 1, `test_set_club_write_failure_is_logged_not_raised`.
4. **`run()` with `--lm` but headless** (`--no-display` / no tkinter) → no club window is created, no crash, LM still started and stopped. → Task 4, `test_run_headless_with_lm_does_not_create_window`.
5. **`__new__`-built analyzer instances** (the test convention) → `run()`/`cleanup()` must not require a `club_window` attribute; use a `getattr` default. Pinned by the existing `cleanup()` tests plus Task 4's `__new__`-built `run()` test (it would `AttributeError` if the `getattr` default were missing).

---

### Task 1: `Sc4ProDriver.set_club` (thread-safe mid-session club write)

**Files:**
- Modify: `sc4pro_driver.py` (add after `bind()`, ~:88-89)
- Test: `tests/test_voicecaddie_lm.py` (append; reuses `_FakeSc4Client`, `_shot_packets`, `sc4`)

**Interfaces:**
- Consumes: nothing prior.
- Produces: `Sc4ProDriver.set_club(club) -> None` (accepts `int` or `ClubType`); private `Sc4ProDriver._apply_club()` coroutine. Task 2 calls `driver.set_club(self._club)`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_voicecaddie_lm.py`:

```python
def test_set_club_sends_ds1_with_new_club():
    # set_club marshals onto the loop and pushes the same club-only
    # DeviceSetting1 the handshake sends; the device then reports the club in
    # seq=1 metadata.
    async def scenario():
        client = _FakeSc4Client()
        driver = Sc4ProDriver(client, club=sc4.ClubType.W5)
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()
        driver.set_club(sc4.ClubType.W1)
        for _ in range(300):
            if any(p[1] == sc4.CMD_DS1 and p[15] == int(sc4.ClubType.W1)
                   for p in client.written):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("set_club did not push the new club")
        assert driver._club == int(sc4.ClubType.W1)

    asyncio.run(scenario())


def test_set_club_write_failure_is_logged_not_raised():
    # A dropped write must not raise out of the fire-and-forget scheduled
    # coroutine; the failure is logged (wire-level by _send, club-level here).
    async def scenario():
        client = _FakeSc4Client()
        events = []

        class _Log:
            def write(self, event, **fields):
                events.append((event, fields))

        driver = Sc4ProDriver(client, log=_Log(), club=sc4.ClubType.W5)
        driver.bind(asyncio.get_running_loop())
        await client.start_notify(client.services[0].characteristics[1],
                                  driver.on_notify)
        await driver.start()

        async def fail_write(char, packet, response=False):
            raise RuntimeError("ble write failed")

        client.write_gatt_char = fail_write
        driver.set_club(sc4.ClubType.W1)
        for _ in range(300):
            if any(event == "sc4_club_update_failed" for event, _ in events):
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("write failure was not logged")
        assert driver._club == int(sc4.ClubType.W1)

    asyncio.run(scenario())
```

Note: `content[13]` (the club byte) lands at packet index `2 + 13 = 15` (`build_packet` puts content at `pkt[2:]`).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py::test_set_club_sends_ds1_with_new_club tests/test_voicecaddie_lm.py::test_set_club_write_failure_is_logged_not_raised -v`
Expected: FAIL — `AttributeError: 'Sc4ProDriver' object has no attribute 'set_club'`.

- [ ] **Step 3: Implement `set_club` + `_apply_club`**

In `sc4pro_driver.py`, add after `bind()` (~:88):

```python
    def set_club(self, club):
        """Switch the club setting mid-session; safe from any thread.

        The analyzer's tkinter menu callback runs on the main thread while
        the BLE session runs on the client's asyncio loop, so the
        DeviceSetting1 write is scheduled onto the bound loop with
        run_coroutine_threadsafe. Best-effort: a failed write is logged and
        swallowed (mirroring _send's tolerance of dropped writes); the new
        club also applies to the next handshake via self._club.

        Precondition: bind() has been called. VoiceCaddieLM binds before
        start() and only publishes the driver after start().
        """
        self._club = int(club)
        asyncio.run_coroutine_threadsafe(self._apply_club(), self._loop)

    async def _apply_club(self):
        """Push the current club to the device; runs on the event loop.

        _send already logs the wire-level failure (sc4_cmd_tx_failed) and
        re-raises; this wrapper logs the club-update failure and swallows it
        so the fire-and-forget scheduled future never holds an exception.
        """
        try:
            await self._send(sc4.CMD_DS1,
                             sc4.device_setting1(sc4.DS1_CLUB, club=self._club))
        except Exception as exc:
            self._log.write("sc4_club_update_failed", error=str(exc))
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py::test_set_club_sends_ds1_with_new_club tests/test_voicecaddie_lm.py::test_set_club_write_failure_is_logged_not_raised -v`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```python
d = await commit.draft()
await d.only("sc4pro_driver.py", "tests/test_voicecaddie_lm.py")
await d.commit("feat(lm): add Sc4ProDriver.set_club for mid-session club changes",
               ["- Schedules a club-only DeviceSetting1 onto the bound loop "
                "via run_coroutine_threadsafe; write failures are logged, "
                "not raised."])
```

---

### Task 2: `VoiceCaddieLM` club plumbing (default driver, `club` property, `set_club`, re-apply)

**Files:**
- Modify: `voicecaddie_lm.py` (`__init__` ~:92-103, add `club` property + `set_club` near `connected` ~:112, `_run_session` ~:196-228)
- Test: `tests/test_voicecaddie_lm.py` (append)

**Interfaces:**
- Consumes: `Sc4ProDriver.set_club` (Task 1), `sc4.ClubType`, `sc4.CMD_DS1`.
- Produces: `VoiceCaddieLM.club -> int` (read-only property), `VoiceCaddieLM.set_club(club) -> None`, `VoiceCaddieLM(club=...)` constructor param, `VoiceCaddieLM._driver` attribute. Task 4 reads `lm_client.club`.

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_voicecaddie_lm.py`:

```python
def test_club_defaults_to_driver():
    lm = VoiceCaddieLM()
    assert lm.club == int(sc4.ClubType.W1)


def test_club_param_overrides_default():
    lm = VoiceCaddieLM(club=sc4.ClubType.PW)
    assert lm.club == int(sc4.ClubType.PW)


def test_set_club_without_session_updates_choice_only():
    # No armed session: the choice is stored, nothing is pushed, no crash.
    lm = VoiceCaddieLM()
    lm.set_club(sc4.ClubType.I7)
    assert lm.club == int(sc4.ClubType.I7)
    assert lm._driver is None


def test_set_club_choice_applies_at_next_connect():
    # The design's claim: a choice made while disconnected is carried into
    # the next session's handshake (the driver is built with club=self._club).
    async def scenario():
        client = _FakeSc4Client()
        lm = VoiceCaddieLM()
        lm.set_club(sc4.ClubType.I7)
        lm._stop.set()                 # the poll loop exits immediately
        await lm._run_session(client)
        await asyncio.sleep(0.05)      # let the post-arm re-apply coroutine run
        ds1 = [p for p in client.written if p[1] == sc4.CMD_DS1]
        assert ds1, "handshake did not send DeviceSetting1"
        assert ds1[0][15] == int(sc4.ClubType.I7)

    asyncio.run(scenario())


def test_club_chosen_during_handshake_is_reapplied(monkeypatch):
    # Builder refinement: a selection made while the driver ref is not yet
    # published (handshake window) must not be lost — _run_session re-applies
    # the stored club after arming.
    async def scenario():
        client = _FakeSc4Client()
        lm = VoiceCaddieLM()
        original_start = Sc4ProDriver.start

        async def start_then_switch(driver, *args, **kwargs):
            lm.set_club(sc4.ClubType.PW)   # user picks during the handshake
            return await original_start(driver, *args, **kwargs)

        monkeypatch.setattr(Sc4ProDriver, "start", start_then_switch)
        lm._stop.set()
        await lm._run_session(client)
        await asyncio.sleep(0.05)
        club_bytes = [p[15] for p in client.written if p[1] == sc4.CMD_DS1]
        assert int(sc4.ClubType.PW) in club_bytes, \
            "handshake-window choice was not re-applied after arming"

    asyncio.run(scenario())
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -k "club" -v`
Expected: FAIL — `AttributeError: 'VoiceCaddieLM' object has no attribute 'club'` (and `_driver`, `club=` kwarg).

- [ ] **Step 3: Implement the LM plumbing**

In `voicecaddie_lm.py`:

1. Add the protocol import next to the existing `from sc4pro_driver import Sc4ProDriver`:
   ```python
   import sc4pro_protocol as sc4
   ```
2. `__init__` (~:92): add a `club=None` keyword param and store the choice + driver ref:
   ```python
   def __init__(self, scan_timeout=8.0, connect_timeout=10.0, poll_interval=0.5,
                address=None, client_factory=None, club=None):
       ...
       self._club = int(club) if club is not None else int(sc4.ClubType.W1)
       self._driver = None
   ```
3. Add the property + setter near the `connected` property (~:112):
   ```python
   @property
   def club(self):
       """Selected club byte (the analyzer's status overlay reads this)."""
       return self._club

   def set_club(self, club):
       """Select a club; called from the analyzer's main thread (tkinter).

       The choice is stored immediately. When a session is armed, the new
       club is pushed to the device through the driver (thread-safe). When
       no session is armed, the choice applies at the next connect: the
       driver is constructed with club=self._club.
       """
       self._club = int(club)
       driver = self._driver
       if driver is not None:
           driver.set_club(self._club)
   ```
4. `_run_session` (~:210-228): construct the driver with the stored club, publish + re-apply it after arming, and clear the ref in `finally`:
   ```python
   driver = Sc4ProDriver(client, log=None, on_shot=self._on_driver_shot,
                         club=self._club)
   driver.bind(asyncio.get_running_loop())
   try:
       ...  # subscribe loop unchanged
       await driver.start()
       self._driver = driver
       # Re-apply the stored choice: a selection made during the connect /
       # handshake window (while _driver was still None) never reached the
       # driver, and the handshake sent the construction-time club. One extra
       # club-only DS1 keeps the device in sync.
       driver.set_club(self._club)
       print("[lm] SC4 Pro armed (handshake + ShotReady done).")
       while client.is_connected and not self._stop.is_set():
           await asyncio.sleep(self.poll_interval)
   finally:
       self._driver = None
       if client.is_connected:
           ...  # existing disconnect unchanged
   ```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_voicecaddie_lm.py -k "club" -v`
Expected: PASS.

- [ ] **Step 5: Commit**

```python
d = await commit.draft()
await d.only("voicecaddie_lm.py", "tests/test_voicecaddie_lm.py")
await d.commit("feat(lm): default club to driver and plumb set_club through the session",
               ["- VoiceCaddieLM gains a club param (default W1), a club property,",
                "  set_club, and a _driver ref; _run_session re-applies the club",
                "  after arming so a handshake-window choice is not lost."])
```

---

### Task 3: `club_window.py` (tkinter menu window + pure `club_label`)

**Files:**
- Create: `club_window.py`
- Test: `tests/test_club_window.py` (create)

**Interfaces:**
- Consumes: `sc4.ClubType` (23 members, `W1=0 … PT=22`).
- Produces: `club_window.club_label(code) -> str`; `club_window.ClubWindow(lm_client)` with `.select(club)`, `.update()`, `.close()`; module attr `club_window.tk` (the guarded tkinter import).

- [ ] **Step 1: Write the failing tests**

Create `tests/test_club_window.py`:

```python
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
```

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_club_window.py -v`
Expected: FAIL — `ModuleNotFoundError: No module named 'club_window'` (or `ImportError`).

- [ ] **Step 3: Implement `club_window.py`**

Create `club_window.py`:

```python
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
```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_club_window.py -v`
Expected: PASS (label test passes; window test runs where a display exists, skips headless).

- [ ] **Step 5: Commit**

```python
d = await commit.draft()
await d.only("club_window.py", "tests/test_club_window.py")
await d.commit("feat(ui): add club_window (tkinter club menu + club_label helper)",
               ["- ClubWindow lists all 23 ClubType clubs in a menu bar and",
                "  pushes the selection to the LM client; club_label maps a",
                "  club byte to 'W1 (Driver)'-style labels."])
```

---

### Task 4: Analyzer integration (window lifecycle + status-overlay club)

**Files:**
- Modify: `golf_swing_analyzer.py` (import ~:24, `__init__` ~:347, `run()` ~:1149-1150 + display branch ~:1194 + status ~:1201-1205, `cleanup()` ~:1245-1246)
- Test: `tests/test_lm_integration.py` (extend `_FakeLM`, append tests)

**Interfaces:**
- Consumes: `VoiceCaddieLM.club` (Task 2), `club_window.ClubWindow` + `club_window.club_label` (Task 3).
- Produces: `run()` creates/updates/closes the club window and appends the club to the status line; `cleanup()` closes the window; `GolfSwingAnalyzer.club_window` attribute (`None` until `run()` creates it).

- [ ] **Step 1: Write the failing tests**

First extend `_FakeLM` in `tests/test_lm_integration.py` so it can stand in for the real client in `run()`:

```python
class _FakeLM:
    """Stands in for VoiceCaddieLM: a queue the test feeds."""

    def __init__(self):
        self.shot_queue = queue.Queue()
        self.stopped = False
        self.club = 0          # mirrors VoiceCaddieLM's driver default (W1)

    def start(self):
        pass

    def stop(self):
        # cleanup() calls this; the real client stops its BLE thread.
        self.stopped = True
```

Then append the two `run()` tests (they import `_FakeCam`/`_synthetic_frames` from `test_swing_detection`, mirroring `test_batch_capture.py`):

```python
def test_run_draws_club_status_and_owns_window(tmp_path, monkeypatch):
    # The run() glue: with an LM client and a display, the club window is
    # created and updated each iteration, the status line carries the
    # selected club, and cleanup() closes the window.
    import cv2
    import golf_swing_analyzer as gsa
    from test_swing_detection import _FakeCam, _synthetic_frames
    import itertools

    lm = _FakeLM()
    lm.club = int(sc4.ClubType.I7)
    ana = _analyzer(tmp_path, lm_client=lm)
    ana.batch_total = 0
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.last_epoch_frame_count = 0
    ana.initialize_cameras = lambda: None

    wins = []

    class _FakeClubWindow:
        def __init__(self, lm):
            self.lm = lm
            self.updates = 0
            self.closed = False
            wins.append(self)

        def update(self):
            self.updates += 1

        def close(self):
            self.closed = True

    texts = []
    monkeypatch.setattr(gsa, "tk", object())   # hermetic: glue test, not real tkinter
    monkeypatch.setattr(gsa, "ClubWindow", _FakeClubWindow)
    monkeypatch.setattr(cv2, "putText",
                        lambda img, text, *a, **k: texts.append(text))
    monkeypatch.setattr(cv2, "imshow", lambda *a, **k: None)
    monkeypatch.setattr(cv2, "waitKey", lambda *a: 0)
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda *a, **k: None)
    ana.cap1 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(11)), 10))
    ana.cap2 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(12)), 10))

    ana.run(display=True, duration=60)

    assert len(wins) == 1 and wins[0].lm is lm   # window built from the LM client
    assert wins[0].updates >= 1                  # updated in the loop
    assert wins[0].closed is True                # cleanup() closed it
    assert ana.club_window is None               # and cleared
    assert any("I7 (Iron)" in t for t in texts)  # status carries the club


def test_run_headless_with_lm_does_not_create_window(tmp_path, monkeypatch):
    # Review Focus #4: --lm with no display must not build a club window and
    # must not crash; the LM client is still started and stopped.
    import cv2
    import golf_swing_analyzer as gsa
    from test_swing_detection import _FakeCam, _synthetic_frames
    import itertools

    lm = _FakeLM()
    ana = _analyzer(tmp_path, lm_client=lm)
    ana.batch_total = 0
    ana.camera1_id = 0
    ana.camera2_id = 1
    ana.last_epoch_frame_count = 0
    ana.initialize_cameras = lambda: None

    built = []
    monkeypatch.setattr(gsa, "ClubWindow", lambda lm: built.append(lm))
    monkeypatch.setattr(cv2, "destroyAllWindows", lambda *a, **k: None)
    ana.cap1 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(13)), 10))
    ana.cap2 = _FakeCam(itertools.islice(_synthetic_frames(np.random.default_rng(14)), 10))

    ana.run(display=False, duration=60)

    assert built == []          # no window headless
    assert lm.stopped           # cleanup() stopped the LM client
```

Note: `tests/test_lm_integration.py` must `import sc4pro_protocol as sc4` and `import numpy as np` (numpy already imported; add the `sc4` import for `sc4.ClubType.I7`).

- [ ] **Step 2: Run the tests to verify they fail**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -k "club or headless" -v`
Expected: FAIL — `run()` does not yet create a window / append the club (no `club_window` attribute set; status lacks the club).

- [ ] **Step 3: Implement the analyzer integration**

In `golf_swing_analyzer.py`:

1. Add the import near the other module imports (~:24):
   ```python
   from club_window import ClubWindow, club_label
   ```
2. `__init__` (~:347, after `self.lm_client = lm_client`):
   ```python
   self.club_window = None
   ```
3. `run()` LM start (~:1149-1150):
   ```python
   if self.lm_client is not None:
       self.lm_client.start()
       if display and tk is not None:
           self.club_window = ClubWindow(self.lm_client)
   ```
4. `run()` loop, top of the `if display:` branch (~:1194), before the `current_frame` check — process menu clicks even before the first frame:
   ```python
   if display:
       club_win = getattr(self, "club_window", None)
       if club_win is not None:
           club_win.update()
       if self.current_frame1 is not None and self.current_frame2 is not None:
           ...
   ```
5. `run()` status (~:1201-1205), after the `if/else` that builds `status`, before `color = ...`:
   ```python
   if self.lm_client is not None:
       status += f" — {club_label(self.lm_client.club)}"
   ```
6. `cleanup()` (~:1245-1246), after the `lm_client.stop()` block:
   ```python
   club_win = getattr(self, "club_window", None)
   if club_win is not None:
       club_win.close()
       self.club_window = None
   ```

- [ ] **Step 4: Run the tests to verify they pass**

Run: `venv/bin/python -m pytest tests/test_lm_integration.py -k "club or headless" -v`
Expected: PASS.

- [ ] **Step 5: Full suite + commit**

Run: `venv/bin/python -m pytest`
Expected: all pass (116 baseline + the new tests).

```python
d = await commit.draft()
await d.only("golf_swing_analyzer.py", "tests/test_lm_integration.py")
await d.commit("feat(analyzer): club-selection window + status-overlay club label",
               ["- run() creates/updates/closes the tkinter club window and appends",
                "  the selected club to the MONITORING/RECORDING status line;",
                "  cleanup() closes it. Headless runs skip the window."])
```

---

## Self-Review Notes (for the executor)

- The club byte in a `DeviceSetting1` packet is at index 15 (`content[13]`, content starts at `pkt[2]`).
- `Sc4ProDriver.set_club` assumes `bind()` was called; `VoiceCaddieLM` binds before `start()` and publishes `_driver` only after `start()`.
- The post-arm re-apply (`driver.set_club(self._club)` in `_run_session`) sends one extra club-only DS1 per connection by design (unconditional, per the approved spec) so a handshake-window choice is never lost.
- `run()`/`cleanup()` read `club_window` via `getattr(self, "club_window", None)` so `__new__`-built test instances never `AttributeError`.
- Do not edit `config.py`, `run_analyzer.py`, `run_capture`, or the live-preview/clip-composition functions.