# Club Selection for the SC4 Pro Launch Monitor — Design

**Date:** 2026-12-31
**Status:** draft (pending builder check + user approval)
**Scope:** analyzer + LM client + SC4 Pro driver + a new tkinter club window

## Intent & why

The SC4 Pro does not detect which club is being swung — the club is a *device
setting* pushed over BLE with `DeviceSetting1` (`CMD_DS1`, club byte at
content[13]). Today the driver hardcodes `W5` (5-wood) as the handshake default
and nothing ever overrides it, so every shot's seq=1 metadata and every saved
clip show `club: 3` regardless of the club actually hit. The user wants to pick
the club in the running program, default to **driver**, and have that choice
reflected on the launch monitor, the on-screen status line, and saved clips.

## Goals

- Default the selected club to **driver (`ClubType.W1` = 0)**.
- Provide a **separate tkinter window with a menu bar** to pick the club
  mid-session. *(User's explicit choice over keyboard/slider alternatives.)*
- Show the selected club on the **MONITORING / RECORDING status line**.
- **Send the selected club to the launch monitor** via `DeviceSetting1` so the
  device reports it in seq=1 and saved clips show it. *(User's explicit choice
  over display-only.)*

## Non-goals

- No changes to swing detection, capture, batch, or the live-preview layout
  (`combine_frames_side_by_side` / `_compose_clip_frame` stay byte-identical).
- No change to `lm_probe.py` behavior; it keeps its own driver default.
- No new CLI flag or config key (see Decisions).

## Constraints

- The live video is an **OpenCV highgui window** (`cv2.imshow`); it has **no
  menu-bar API**, so the menu must live in a separate tkinter window.
- The driver runs on the LM client's **asyncio thread**; club selection happens
  on the **main thread** (tkinter callback). The update must cross threads
  safely.
- The driver is constructed per connection session inside
  `VoiceCaddieLM._run_session`; club updates must be safe when not connected.
- `config.py` is a tracked example; the laptop owns a private copy that sync
  never overwrites. This design adds no config key, so that file is untouched.

## Approaches considered

- **Keyboard picker** (on-screen club list drawn on the video): fits existing
  key handling, no new window, but is not a menu and is awkward for 23 clubs.
  Rejected — user chose a tkinter window.
- **Trackbar slider** (`cv2.createTrackbar`): in-window, but a 0–22 slider is
  clumsy for 23 named clubs. Rejected.
- **Separate tkinter window with a real menu bar** *(chosen)*: a true menu;
  costs a second window and tkinter/OpenCV event-loop coexistence.

## Design

### 1. Default club → driver
- `VoiceCaddieLM.__init__` gains a `club` parameter defaulting to
  `int(ClubType.W1)`.
- `_run_session` constructs the driver with it:
  `Sc4ProDriver(client, log=None, on_shot=self._on_driver_shot, club=self._club)`.
- `Sc4ProDriver`'s own default stays `W5` (only `lm_probe.py` relies on it), so
  the probe is unaffected.

### 2. Mid-session club update (send to the monitor)
- `Sc4ProDriver.set_club(club)`:
  - sets `self._club = int(club)`;
  - schedules the write on the bound loop with
    `asyncio.run_coroutine_threadsafe(_apply, self._loop)`, where `_apply`
    awaits the existing `_send(CMD_DS1, device_setting1(DS1_CLUB, club=...))`.
    `run_coroutine_threadsafe` is the documented thread-safe way to run a
    coroutine on a loop from another thread; `_send`'s ack-tolerant path keeps a
    dropped write from aborting.
- `VoiceCaddieLM`:
  - stores `self._club` and a `self._driver` reference (set in `_run_session`
    after `await driver.start()`, cleared in the session `finally`);
  - exposes a read-only `club` property (for the status overlay);
  - `set_club(club)`: sets `self._club`; reads `self._driver` once into a local
    and, if not None, calls `driver.set_club(club)`. When no driver exists the
    choice is simply used at the next connect (the driver is constructed with
    `club=self._club`).
  - In `_run_session`, after `self._driver = driver` (set post-`start()`),
    re-apply the current club with `driver.set_club(self._club)` so a choice
    made during the connect/handshake window — while the driver ref is still
    None — is not lost for that session. *(Builder-check refinement.)*

### 3. Tkinter club window
- A persistent tkinter **root** window (title e.g. "Club"), created only when
  `display=True` and `lm_client is not None`. It carries a menu bar with a
  **Club** menu listing all 23 `ClubType` entries, plus a label showing the
  current selection.
- Selecting a club calls `lm_client.set_club(code)` and refreshes the label.
- The main loop calls `root.update()` each iteration so the menu stays
  responsive without blocking `cv2.waitKey`.
- **Builder call:** how to reconcile the transient `tk.Tk()` screen-width query
  in `__init__` with this persistent window (tkinter allows one root per
  process; menu bars attach to the root). Options: make the `__init__` root
  persistent when a display is available, or create the club window as the
  single root in the run loop. The builder decides; the transient query must
  still yield `screen_width`.

### 4. Status overlay
- The status string built at `golf_swing_analyzer.py:1202-1205` appends the
  selected club, e.g. `MONITORING — W1 (Driver)` / `RECORDING — W1 (Driver)`.
- The run loop reads the current club from `lm_client.club` (None when no LM)
  and maps the code to a display label via a small helper (enum name + known
  group: W1→Driver, U3→Hybrid, I3→Iron, PW→Wedge, PT→Putter; others show the
  bare code).

## Decisions (my calls, correctable)

- **Per-session selection, no persistence.** The club resets to driver each
  run; no config key. (User did not ask for persistence; adding it is a
  config-key follow-up if wanted.)
- **No `--club` CLI flag.** The in-app menu is the selection mechanism the user
  asked for; a flag would duplicate it.
- **All 23 clubs shown** (not a curated subset) so any club is reachable.
- **Driver default stays `W5`** so `lm_probe.py` is unchanged; only the
  analyzer/LM path defaults to driver.

## Builder check

A fresh subagent reviewed this doc against the code and reported **"nothing
important left."** It verified every factual claim (driver default `W5`,
`_run_session` construction, the status-overlay target, the transient
`tk.Tk()`, the 23-club count, the `club == 3` test assertion, and the
`run_analyzer.py` wiring) and resolved the minor items itself: the connect-window
re-apply (folded into §2), best-effort write visibility, DS1 ack serialization,
and label styling. No author questions remained.

## What's left to the builder

- tkinter window lifecycle/ownership and its interaction with `cleanup()`.
- Exact `root.update()` cadence vs. frame rate (avoid stealing CPU from the
  capture loop).
- Mapping helper for club code → display label, and where it lives.
- Test strategy: `set_club` thread-safety, the not-connected path, and the
  status-string change (existing `tests/test_voicecaddie_lm.py`,
  `tests/test_lm_integration.py` touch the club field).