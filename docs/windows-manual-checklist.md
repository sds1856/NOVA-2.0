# Windows manual verification checklist (desktop shell M4, cloud AI M6, chat M7)

Automated tests cover most of the desktop window (see "What is already automated" at
the end). This checklist is for what only a person on a real Windows PC can judge:
snapping, several monitors, a real screen reader, real display-scale changes and the
notification area. Run it before merging M4 and again after any change to the window.

**Record:** Windows edition and version (Settings > System > About), display(s) and
scale, NOVA commit (`git log -1 --oneline`), date. Mark each line **Pass**, **Fail**
(with a note) or **N/A**.

Start NOVA with `uv run nova --gui` from the project folder. NOVA's log is
`%LOCALAPPDATA%\NOVA\logs\nova.log`.

## 1. Start, close and quit

| # | Step | Expected |
|---|---|---|
| 1.1 | Start `uv run nova --gui`. | The window opens within a few seconds with a dark title bar (Windows 10 20H1+ / 11); the log says "Desktop window shown". |
| 1.2 | Close the window with the title-bar **X**. | NOVA quits: the console says it stopped cleanly; exit code 0 (`echo $LASTEXITCODE`). Nothing stays in the notification area. |
| 1.3 | Start again; press **Alt+F4**. | Same as 1.2. |
| 1.4 | Start again; press **Ctrl+C** in the console. | The window closes; NOVA stops cleanly within the shutdown timeout. |
| 1.5 | Start `uv run nova --diagnose` and `uv run nova --run` (Ctrl+C to stop). | Unchanged from M3: diagnostics all OK (exit 0); run mode stops cleanly. |

## 2. Native window behaviour

| # | Step | Expected |
|---|---|---|
| 2.1 | Minimise (title bar or **Win+Down** twice), then restore from the taskbar. | Restores at the same size and place; the orb continues smoothly. |
| 2.2 | Maximise (double-click the title bar or **Win+Up**), then restore. | Fills the screen above the taskbar; restore returns to the previous size and position. |
| 2.3 | Drag every edge and corner. | Resizes smoothly; it cannot be made smaller than 960 x 600; the layout changes at 1440 and 1100 wide (status panel docked, collapsible, then a drawer). |
| 2.4 | Hover the maximise button (Windows 11). | The Snap Layouts flyout appears; picking a layout snaps NOVA into it. |
| 2.5 | Drag the window to the left and right screen edges, and **Win+Left / Win+Right**. | Snaps to half the screen; content lays out without cut-off text. |
| 2.6 | Quit at a custom size and place; start again. | Opens at the same size, place and maximised state. |
| 2.7 | With two monitors: move NOVA to the second monitor, quit, start. | Opens on the second monitor. |
| 2.8 | With two monitors of different scale (for example 100 % and 150 %): drag NOVA from one to the other. | Text and icons stay sharp and correctly sized on each; no blurry scaling. |
| 2.9 | Quit NOVA on the second monitor, disconnect that monitor, start NOVA. | Opens fully on the remaining monitor (never off-screen). |

## 3. Display scaling

For each of **100 %, 125 %, 150 % and 200 %** (Settings > System > Display > Scale;
sign-out is not needed):

| # | Step | Expected |
|---|---|---|
| 3.1 | Change the scale while NOVA is open. | NOVA redraws at the new scale without restarting; text, icons and the orb are sharp. |
| 3.2 | Look at Chat, Memory, Skills and Settings, and open the status panel or drawer. | No cut-off or overlapping text; nothing outside its panel; scrollbars only where content is longer than the window. |
| 3.3 | On a small screen (for example 1366 x 768 at 125 %, or 1920 x 1080 at 175 % / 200 %), maximise NOVA. | Windows fits the window to the work area (smaller than 960 x 600 is expected here); every page still lays out without overlap or cut-off text. Note the screen, scale and anything that looks wrong. |

## 4. Keyboard only (unplug or ignore the mouse)

| # | Step | Expected |
|---|---|---|
| 4.1 | At start, type a message and press **Enter**. | The message field has focus at start; Enter sends; **Shift+Enter** adds a new line. |
| 4.2 | Press **Tab** repeatedly on each page, then **Shift+Tab**. | Focus moves in reading order and comes back round; every focused item shows a crimson focus ring; focus never disappears. |
| 4.3 | **Ctrl+1 / Ctrl+2 / Ctrl+3 / Ctrl+4**. | Opens Chat (focus in the message field), Memory, Skills (focus on the page) and Settings (focus on Reduce motion). |
| 4.4 | Tab to the sidebar; use **Up/Down**, **Home/End**. | Moves between pages and opens each; only the current page is a Tab stop. |
| 4.5 | In Settings: **Left/Right** on Reduce motion; **Space** on the tray switch and Reset. | Changes the choice; the result is saved (see 7). |
| 4.6 | Tab into the conversation; **Up/Down**; **Ctrl+C**; then the **Menu key** or **Shift+F10**. | Moves between messages; Ctrl+C copies the focused message; the menu opens next to it with "Copy message". |
| 4.7 | In a window narrower than 1100 px: Tab to "Show system status", press **Space**, then **Esc**. | The drawer opens with focus on its close button; Esc closes it and focus returns to the button. |

## 5. Screen reader (Narrator: **Win+Ctrl+Enter**; NVDA if installed)

| # | Step | Expected |
|---|---|---|
| 5.1 | Tab through every page. | Each item is read with a meaningful name (for example "Message, edit", "Reduce motion: System, radio button, selected", "Memory" with its notice). The sidebar pages are read as radio buttons, the current one as selected (for example "Settings, radio button, selected"), never as check boxes. Only the tray switch is a check box ("Tray icon, check box, checked"). Restart NOVA after updating: a NOVA started before the update keeps the old controls. Nothing is read as an unlabelled button. |
| 5.2 | Send the first message of a conversation. | Narrator reads NOVA's notice that AI functionality arrives in M5 (once per conversation, not after every message). |
| 5.3 | Click the microphone button. | Narrator reads "Voice input arrives in a later milestone." No microphone is used (Windows' microphone indicator never appears). |
| 5.4 | Change Reduce motion in Settings. | Narrator says "Saved." |
| 5.5 | Navigate the status panel with Narrator's scan mode. | Each row is read as name and value, with the reason for any problem. |
| 5.6 | Move to the orb. | Read as "NOVA core" with a description of its current state. |

## 6. Animation, reduced motion and the orb

| # | Step | Expected |
|---|---|---|
| 6.1 | Windows: Settings > Accessibility > Visual effects > **Animation effects off**; NOVA's Reduce motion on **System**. Switch back to NOVA. | The orb stops animating (still, no flicker); the conversation jumps instead of gliding. |
| 6.2 | Same Windows setting; NOVA's Reduce motion **Off**. | The orb animates again. |
| 6.3 | Animation effects **on**; NOVA's Reduce motion **On**. | The orb is still. |
| 6.4 | Watch the orb during start-up, while running, and during shutdown (Ctrl+C in the console). | Starting, Idle (calm crimson), and Shutting down states are distinct. Degraded (amber) and Error (red) appear only when a service really is degraded or failed, matching `uv run nova --diagnose`; never as decoration. |
| 6.5 | Open Task Manager > Details > python.exe while NOVA sits idle on Chat for a minute, at 100 % and 200 %. | CPU near 0-2 %; no steady climb in memory. |

## 7. Tray icon and Settings persistence

| # | Step | Expected |
|---|---|---|
| 7.1 | Tray icon on (default): left-click NOVA's tray icon; click again. | Hides, then shows the window. |
| 7.2 | Right-click the tray icon. | Menu: Hide NOVA (or Show NOVA) and Quit NOVA; Quit stops NOVA cleanly. |
| 7.2a | Count NOVA's tray icons (move the mouse over the notification area first). | One icon per running NOVA. An icon that vanishes when the mouse passes over it was left by a NOVA process that was killed (for example with Task Manager's End task); Windows keeps such icons until then, and it is not a second NOVA. The verification script's crash test runs with the tray icon off, so it leaves none. |
| 7.3 | Settings > Tray icon **off**. | The tray icon disappears at once; the Settings line says "No tray icon. Close the window to quit NOVA." |
| 7.4 | Quit and start NOVA. | Reduce motion and the tray icon are as you left them ("Saved in NOVA"); `config.toml` is unchanged. |
| 7.5 | Settings > **Reset to config**; restart. | Both back to the config values (or the defaults). |
| 7.6 | The Configuration card. | Shows the settings in effect, read-only; no host names, module options, API keys or other secrets. |

## 8. Privacy and network

| # | Step | Expected |
|---|---|---|
| 8.1 | With the default configuration, watch Resource Monitor > Network > python.exe (or `Get-NetTCPConnection` / `Get-NetUDPEndpoint -OwningProcess <pid>`) for a minute. Check every NOVA process: `nova.exe`, the venv's `python.exe` launcher and the Python interpreter it starts. | No external network connections and no external TCP or UDP traffic: no remote address other than `127.0.0.1`, no UDP endpoints, no bytes sent or received in Resource Monitor. Windows may show **one** connected `127.0.0.1` socket pair (two Established rows pointing at each other, sometimes with a Bound row on the same port) on the interpreter process. That is internal event-loop communication: Python's asyncio loop that runs NOVA's kernel connects it to itself so the window, tray and Ctrl+C can wake it. Anything else (another remote address, a second pair, a Listen state, any UDP) is a failure. |
| 8.2 | Read the status panel's Network and Privacy rows and Settings > Privacy and Connectivity. | "No network traffic"; voice input and memory are marked "Later milestone"; chat history reads "Saved on this PC". |

## 9. Cloud AI services (M6, console)

Use a free key you created for this test (see [ai-providers.md](ai-providers.md)). In
`%LOCALAPPDATA%\NOVA\config.toml` put `[ai]` and `providers = ["groq"]` (or another id).

| # | Step | Expected |
|---|---|---|
| 9.1 | `uv run nova --ask "hello"` **before** saving a key. | `[NOVA, not AI]` and "No API key is saved for Groq"; exit code 1; Resource Monitor shows no connection to the service. |
| 9.2 | `uv run nova --set-key groq` and type the key. | Nothing is shown while typing; "saved in Windows Credential Manager". Control Panel > Credential Manager > Windows Credentials lists `NOVA 2.0/ai/groq`. |
| 9.3 | Search `%LOCALAPPDATA%\NOVA` for the key (`Select-String -Path $env:LOCALAPPDATA\NOVA\* -Pattern '<first 8 characters>' -Recurse`). | No match in config, logs or database. |
| 9.4 | `uv run nova --test-provider groq`. | "OK: the key works." (exit code 0). |
| 9.5 | `uv run nova --ask "Name three planets."` | `[Groq]` then a streamed answer; exit code 0. |
| 9.6 | Set `local_only = true` under `[privacy]`, ask again. | `[NOVA, not AI]`, "Cloud AI is turned off"; no connection in Resource Monitor. |
| 9.7 | Disconnect from the internet, set `local_only = false`, ask again. | A clear "Could not connect" explanation, no crash, no invented answer. |
| 9.8 | `uv run nova --diagnose`. | The AI section lists the provider, its state and its privacy note; no key value anywhere. |
| 9.9 | `uv run nova --remove-key groq`. | "The key was removed."; the Credential Manager entry is gone. |

## 10. Chat and AI services in the window (M7)

Steps 10.1 to 10.4 need no key and no network. For 10.5 onwards use a free key you
created for this test (see [ai-providers.md](ai-providers.md)); never a paid one.

| # | Step | Expected |
|---|---|---|
| 10.1 | Start NOVA with no service set up and open Chat. | The empty chat says no AI service is set up; nothing in Resource Monitor. |
| 10.2 | Type `hello` and press Enter. | A reply labelled "NOVA (not AI)" explains that no AI service is set up; no connection. |
| 10.3 | Paste a fake key such as `gsk_` followed by 30 letters and send it. | Refused before sending: "This looks like an API key..."; the message is not in the chat or the history. |
| 10.4 | Settings > AI services, keyboard only (Tab, Space, Enter). | Every control is reachable; Narrator reads the service name, "Use Groq", the key field as a password field, and each status. |
| 10.5 | Switch Groq on, type the key in its field and press Save key. | The field empties at once; "Key saved in Windows Credential Manager"; Credential Manager lists `NOVA 2.0/ai/groq`; still no connection until 10.6. |
| 10.6 | Press Check key. | One connection to the service; "The key works." |
| 10.7 | In Chat, ask "Name three planets." | The reply streams in, labelled "Groq"; the window stays responsive; Narrator announces the finished reply with its writer. |
| 10.8 | Ask for a long story and press Stop half-way. | The reply ends as "stopped" with the text received so far; Retry asks again without repeating the question. |
| 10.9 | Close NOVA while a reply streams, start it again, open History. | The conversation is there; the cut reply is marked "cut off". |
| 10.10 | History > Delete all, confirm. | Every conversation is gone after a restart too. |
| 10.11 | Set `local_only = true` under `[privacy]`, restart, ask again. | "NOVA (not AI)": cloud AI is turned off; Check key is refused; no connection. |
| 10.12 | Search `%LOCALAPPDATA%\NOVA` for the first 8 characters of the key (as in 9.3), then Remove key. | No match in config, logs or database; the Credential Manager entry is gone. |

## What is already automated (Windows CI on every push)

- `nova --gui` opens a real window and stops cleanly; exit code 3 without Qt.
- Minimise, restore and maximise on Qt's real Windows platform at 100, 125, 150 and
  200 %; the orb pauses when minimised; the minimum size holds; a position saved on a
  missing monitor comes back onto a screen (`tests/gui/test_native_window.py`).
- No cut-off text, nothing outside its panel and no overlap at 1920x1080, 1440x900,
  1366x768, 1280x720 and 960x600, and maximised into 1093x566, 960x492 and 640x480
  work areas, at all four scales, on every page and layout state
  (`tests/gui/test_layout_sizes.py`).
- WCAG AA contrast of every label as rendered, in every state (`tests/gui/test_contrast.py`).
- Tab order, roving sidebar focus, shortcuts, focus rings, accessible names and
  screen-reader announcements (`tests/gui/test_accessibility.py`).
- What Qt hands a screen reader, read through Qt's accessibility layer: the voice
  notice is announced politely with the first message only and again in a new
  conversation; the Chat, Memory, Skills and Settings buttons are radio buttons with
  their name, shortcut and selected state, also in the icon-only sidebar; the microphone
  button only announces its notice and never asks for a microphone or loads an audio
  library; the Reduce motion choices are radio buttons, and a choice is saved to the
  database, announced "Saved." and restored after a restart, and a failed save is
  announced assertively; configuration values are read-only text; no secret appears anywhere in the accessibility tree
  (`tests/gui/test_screen_reader.py`). Narrator's own speech is still steps 5.1 to 5.6.
- What Windows UI Automation (the API Narrator uses) really receives, read from a real
  window with .NET's UI Automation client: the Reduce motion choices and the page
  buttons are radio buttons with the right one selected, the switches (tray icon and
  one "Use" switch per AI service) are the only check boxes, and selecting a choice or a page through UI Automation saves it or opens it
  like a click (`tests/gui/test_uia_tree.py`; run `uv run python -m tests.gui.uia_probe`
  to print the tree on any Windows PC).
- The orb follows the real backend through Starting, Idle, Degraded, Error and
  Shutting down, with the matching description and tooltip
  (`tests/gui/test_orb_real_status.py`).
- Idle CPU below 2 % at 100 % and 200 % (orb alone and whole window). The report
  `uv run python -m tests.gui.cpu_report` measures 100, 125, 150 and 200 % with
  Qt's scale factor (`tests/gui/cpu_report.py`); Windows display settings themselves
  are still checked by hand.
- The wheel contains the fonts, every icon and their licences, and loads them
  (`tests/integration/test_packaging.py`).
- No external network traffic by default: only loopback is allowed, every other connection and DNS lookup fails the test (`tests/integration/test_no_network.py`).

All of the automatable M4-M7 checks can be run locally in one command from the project
folder (Windows PowerShell 5.1 or later), with no API key and no payment. It writes only
under `C:\nova-verify\auto-m4-m7`, never touches NOVA's real data folder, a running
NOVA or NOVA's keys in Credential Manager, and lists what still needs a person (MANUAL
REQUIRED), what this PC cannot do (UNSUPPORTED) and what needs a real free key (NOT
VERIFIED) without marking any of them as passed:

```powershell
git fetch origin; git switch m7-chat-integration; git pull --ff-only; uv sync --frozen; powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify-m4-m7.ps1
```

Its chat checks (`tests/gui/m7_probe.py`) drive NOVA's real window, kernel thread and
database with a scripted test service whose replies say "[scripted test reply - not
AI]": streaming, Stop, Retry, New chat, History, Delete all, restarts (also after an
abrupt end), `local_only` with a configured service and a saved fake key, a service
without a key, and the layout at 100, 125, 150 and 200 %. Every connection other than
loopback is blocked and reported, and the fake key is searched for in every file the run
wrote. Steps 10.1 to 10.4 and 10.8 to 10.10 above are covered by it; 10.5 to 10.7 need
a real free key and stay a manual check. `scripts\verify-m4.ps1` is the earlier
M4-only version.
