# ADR-0006: Desktop shell (M4)

- **Status:** Accepted (M4)

## Context

M4 adds NOVA's desktop window: a black, crimson-accented shell with an animated core
("orb"), a sidebar (Chat, Memory, Skills, Settings), a conversation panel, a system
status panel, a text input with a voice-input control, and a tray icon. There is no AI,
voice, screen or PC control yet. The core and kernel must stay independent of Qt, the
default must remain zero network traffic, and shutdown must stay bounded.

## Decision

### Layers and threads

```
app.py (composition root; the only place that wires UI and core; keeps os._exit authority)
 ├─ runtime/   Qt-free: runs core + kernel on a background thread
 │    kernel_thread.py  own asyncio loop, bounded start/stop
 │    ui_backend.py     turns core state into UI snapshots, runs UI commands
 └─ ui/        PySide6 only; never imports nova.core, nova.app, nova.runtime or nova.modules
      contracts.py      Backend protocol + frozen snapshot types (no Qt, no core imports)
      status_bridge.py  moves snapshots onto the Qt GUI thread
      application.py    the window session (tray, start-up, shutdown)
      main_window.py    pages, responsive layout, focus, saved geometry
      viewmodels/       UI logic without Qt (chat, orb, layout, status panel, settings)
      widgets/          painted widgets (orb, sidebar, chat, status panel, settings)
      theme.py resources.py tray.py qt_log.py platform/ assets/
```

- Qt owns the main thread; the kernel runs on its own thread with its own asyncio loop.
  No extra dependency (such as qasync) is needed and the kernel is unchanged.
- The UI only sees `nova.ui.contracts`: immutable snapshots built from the real backend
  state (health report, kernel diagnostics, connectivity) and a small `Backend` protocol
  (preferences, latest status, status listener, window geometry, quit). Snapshots never
  carry secret values or references to core objects.
- Status reaches the GUI thread through queued Qt signals; commands reach the kernel
  thread only through thread-safe calls.

### Launch and exit

`nova`, `nova --diagnose` and `nova --run` are unchanged. `nova --gui` starts the window.
Exit codes of `nova --gui`: **0** clean shutdown, **1** stopped with problems (including
the bounded forced exit when a worker thread is stuck at the deadline), **2** data folder
unusable, **3** the GUI could not start (for example Qt cannot be loaded), **130** a
second Ctrl+C in the console that started it.

Closing the window **quits** NOVA (bounded shutdown as in ADR-0004). The tray icon offers
Show/Hide and Quit; NOVA is only hidden when the user picks Hide.

### Window and look

- Native Windows frame (minimize, maximize, close, snap and resize come from Windows); the
  title bar is switched to dark where Windows supports it (`ui/platform/windows.py`,
  ignored on failure).
- Qt Widgets with custom painting; no QML.
- Fonts: Segoe UI Variable (Windows; falls back to Segoe UI) for the interface; bundled
  Space Grotesk (SIL OFL 1.1) for the wordmark and selected headings.
- Icons: a small vendored subset of Lucide (ISC licence).
- The orb's states come only from real backend state (starting, idle, degraded, error,
  shutting down). There is no "thinking" or "speaking" state.

### The orb (M4.5)

- `nova.ui.viewmodels.orb.OrbStateMachine` (no Qt) turns the real core state into what is
  painted: colours, glow, ring angles, breathing and shimmer. Time comes from an
  injected clock, so every frame is reproducible in tests. State changes cross-fade over
  0.6 s; angles are integrated, so the rings never jump.
- Reduced motion: NOVA's `[ui] reduce_motion` ("on" / "off") wins; "system" follows
  Windows' "Show animations in Windows" setting (`SPI_GETCLIENTAREAANIMATION`, read
  again whenever the window is activated). Reduced motion is one fixed pose with
  instant state changes and no timer; colour, glow and text still show the state.
- The frame timer runs only while the orb is visible: it stops when the window is
  minimised or hidden in the tray, or another page is shown, and resumes without a jump.
- Idle CPU target below 2 %: idle runs at 10 fps (booting at 30 fps); everything that
  does not move (background, halo, glow, core) is pre-rendered once per size and colour,
  and the rings are cached paths that are only rotated. Measured in tests on the Qt
  offscreen platform at 100 % and 200 % scale, in its own process.

### The chat (M4.6)

- `nova.ui.viewmodels.chat.ChatViewModel` (no Qt, injected clock) holds the
  conversation in memory. The first message of a conversation is followed by the fixed
  local notice "NOVA is not connected to an AI yet. AI functionality arrives in M5.",
  once (it comes back with the next message only if it was dropped with the oldest
  messages, so the kept history always explains itself). There is no sender other
  than the user and that notice, and nothing that could produce a reply (no timer, task
  or thread). Empty messages are ignored; a message over 4,000 characters stays in the
  field and the limit is explained. At most 400 messages are kept (oldest dropped).
- The chat code may not import `nova.ui.contracts`, `logging`, `sqlite3` or network
  modules (architecture test): a message cannot reach the backend, kernel, database,
  log or network. Message text is kept out of `repr()`. Closing the window clears the
  conversation.
- The conversation is a `QListView` with a custom delegate: only visible messages are
  painted, text is laid out once per width as plain text (no rich text, links or
  images), and long words wrap anywhere. Arrow keys move between messages, Ctrl+C
  copies one (also from the right-click menu, opened with a non-blocking popup), and
  screen readers read "You, 14:02: ...".
- The input bar: Enter sends, Shift+Enter adds a line, Tab moves on; the field grows to
  six lines. The microphone button only shows "Voice input arrives in a later
  milestone." (also announced to screen readers).
- Repaints: the conversation viewport and the text field are opaque, so neither the
  orb's frames nor the blinking cursor repaint the rest of the window (tested). Idle CPU
  of the whole window is measured at 100 % and 200 % scale, with and without a
  conversation.

### The status panel (M4.7)

- `nova.ui.viewmodels.status_panel` (no Qt) maps each snapshot to rows: overall health
  and phase; the core services (config, logging, storage, secrets, connectivity,
  kernel, modules; from M5 also ai) always in that order, with "Not reported yet" for
  one the backend has not reported (never "OK"), and any further service after them; kernel state,
  active modules (failed or blocked ones named with their reason), event bus, dropped
  events, tasks and workers, kernel warnings; network ("No network traffic" when no
  targets are configured); privacy (`[privacy] local_only`); version and uptime.
- Before the first snapshot every row says "Waiting…"; starting, degraded and failed
  states say so in words, with the reason under the row. Status is never colour only.
- Text comes from snapshots, which the backend has already redacted; tests feed a
  registered secret through the real core and check that it reaches no panel text,
  tooltip or accessible name.
- Updates: the existing bridge delivers snapshots on the GUI thread (no polling, no
  timer in the panel). A snapshot older than the last one shown is ignored. Uptime is
  shown to the minute and loop lag to the millisecond, and a row touches its widgets
  only when its own text changed, so the usual snapshot every second repaints nothing;
  a hidden panel repaints nothing at all.

### The Settings page (M4.8)

- Five sections: Appearance (information: the look is fixed in this version), Animation
  and Accessibility, System Preferences, Configuration (read-only) and Privacy and
  Connectivity (information only). Every item carries a badge: **Active** (works now),
  **Read-only** (changed only in `config.toml`) or **Later milestone** (AI providers and
  API keys, voice input, memory). A later feature never gets a control that pretends to
  work.
- Only the two approved preferences can be changed: `reduce_motion` (System / On / Off,
  a segmented control; arrow keys move between choices) and `tray_icon` (a switch;
  disabled, with the reason, where the desktop has no notification area).
- Precedence: **saved choice > `config.toml` / `NOVA_UI__*` > default**, the same rule
  as turning a module on or off. A change is saved through the backend in NOVA's
  database under `ui:reduce_motion` and `ui:tray_icon`; only the value that changed is
  written. The page shows where each value comes from ("Saved in NOVA", "From
  config.toml", "Default"), and "Reset to config" deletes the saved choices.
- `Backend.save_preferences` validates its input (only the approved values, a real
  bool) and never raises: an invalid value or a storage error returns a failed
  `SaveResult` with the previous state, which stays in effect; the page puts the control
  back and shows the reason. A saved value that cannot be read or is not valid is
  ignored at start-up and named on the page; NOVA still starts.
- A successful change takes effect at once: reduce motion re-resolves the orb and the
  chat scrolling (with Windows' setting for "System"); the tray icon is added or
  removed.
- Configuration is a frozen `ConfigurationView` built by the backend from the settings
  in effect: `[ui]`, `[privacy]`, `[connectivity]`, `[logging]`, `[storage]`, `[kernel]`
  and module names with on/off. Connectivity hosts are shown as a count only and module
  options never; every value passes through the redactor. The page shows it in
  selectable, non-editable labels: nothing on the page writes `config.toml`.
- The network and privacy lines use the same words as the status panel and follow the
  same snapshots.

### Accessibility and polish (M4.9)

- **Keyboard:** every page has one Tab cycle in reading order (sidebar, header button
  when shown, page content, status panel) and Shift+Tab mirrors it. The sidebar is a
  single Tab stop on the current page ("roving" focus): Up/Down/Left/Right and
  Home/End move between pages and open them. Ctrl+1 to Ctrl+4 open a page and put focus
  where work starts (message field; Memory and Skills pages themselves, which a screen
  reader reads with their notice; the selected Reduce motion choice). Focus never stays
  on a hidden page. Esc closes the status drawer and returns focus to its button. In
  the conversation, Up/Down move between messages, Ctrl+C copies one and the Menu key /
  Shift+F10 opens "Copy message" next to it.
- **Focus rings** (crimson, 1.5 px) are drawn for keyboard focus only: buttons, nav
  items, segments, the switch, messages, placeholder pages and the two scroll areas.
- **Names:** every focusable widget and every button has an accessible name; the orb
  has a description of its real state.
- **Announcements** (`widgets/announce.py`, Qt's `QAccessibleAnnouncementEvent`): NOVA's
  notice after the first message of a conversation, the input hints, every Settings
  result (failures assertively) and a change of the core headline (for example "NOVA:
  Degraded"). Only on change, never on a timer; the text comes from the same redacted
  view models as the labels.
- **Contrast:** `text_faint` was raised from `#767684` to `#8B8B99`: as text on glass
  panels it measured 3.8-4.1:1. Every label is now measured as rendered (its most
  common pixel against its strongest glyph pixel) on every page and status state:
  all at least 4.5:1 (WCAG 1.4.3). Painted text is checked from the tokens with
  translucent fills composited.
- **Layouts and scaling:** a checker finds cut-off text, widgets outside their parent
  and overlapping neighbours; it runs at 1920x1080, 1440x900, 1366x768, 1280x720 and
  960x600, on every page, with and without a conversation, with the status panel
  hidden or the drawer open, and maximised into small work areas (below), at 100,
  125, 150 and 200 %.
- **Native window:** minimise (the orb pauses), restore, maximise (every page still lays
  out cleanly), back to normal, the minimum size, and a position saved on a missing
  monitor, on Qt's real Windows platform in CI at all four scales. Snapping, several
  real monitors and a real screen reader are in `docs/windows-manual-checklist.md`.
- **Packaging:** the wheel built by `uv build` contains both fonts, every icon and their
  licence files, and an unpacked wheel loads them (`tests/integration/test_packaging.py`).
- **Small work areas:** NOVA's minimum window size is 960 x 600 (logical pixels), but
  Windows ignores a minimum size when it maximises a window: a maximised NOVA gets
  exactly the work area, for example about 1093 x 566 (1366 x 768 at 125 %) or 960 x
  492 (1920 x 1080 at 200 %). The layout is checked at those work areas and at 640 x
  480, the smallest NOVA supports. Below that (a 1024 x 768 screen at 200 %, which
  Windows does not offer; seen on the CI machine) the chat orb can overlap its
  headline; the native-window test reports that case instead of failing.

### Scope guards (M4)

- Chat is UI only and not saved; the first message of a conversation is followed by a
  local system notice that AI functionality arrives in M5. No reply is ever simulated.
- The microphone button only shows "Voice input arrives in a later milestone". It has no
  listening state; PySide6-Essentials does not even include QtMultimedia.
- UI preferences: `[ui] reduce_motion` and `tray_icon` only (set in `config.toml` or on
  the Settings page). Window geometry is stored in
  NOVA's database (`ui:` keys), not in `QSettings` (which would use the Windows registry,
  against ADR-0001).
- No network classes in the UI; zero network traffic by default is unchanged.

### Enforced by architecture tests

- Core and kernel never import Qt; `nova.runtime` never imports Qt.
- UI code imports only `nova.ui.*` from NOVA; `nova.ui.contracts` and
  `nova.ui.viewmodels` do not import Qt.
- Only `app.py` imports the UI; `nova.runtime` may import only `nova.ui.contracts`.
- No QtMultimedia, QtWebEngine, QtNetwork or other device/network Qt modules, no
  `QSettings`, and no audio or screen-capture libraries anywhere in `src`.
- `ctypes` in the UI only under `nova/ui/platform`.

## Consequences

- The UI can be tested without Qt (view-models, contracts) and with Qt (widgets), and the
  runtime without Qt. Windows CI is the primary GUI test environment; elsewhere GUI tests
  skip cleanly when Qt's system libraries are missing, but CI makes them mandatory.
- Single-instance behaviour and a frameless window are deferred.
