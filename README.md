# NOVA 2.0

A modular, privacy-first personal AI desktop assistant for Windows.

> **Status:** Phase 01 - Foundation, milestone **M7 (chat integration)**.
> Configuration, secure logging, secret storage, the local database, connectivity
> monitoring, the kernel (modules, events, supervised tasks, bounded shutdown), the
> desktop window (`nova --gui`), the AI layer (fallback router, local quota counting,
> built-in commands) and the free cloud AI services (Groq, Gemini, OpenRouter; opt-in)
> work, and the chat window uses them: streamed replies labelled with who wrote them,
> Stop, Retry, saved conversations and an AI services page. Without any AI service NOVA
> stays fully usable offline with its built-in commands. Voice, memory, vision and PC
> control come later.

## Principles

- **Zero paid services, permanently.** No paid APIs, subscriptions, software, hosting, credit-card trials or auto-upgrades. Free and open-source tools only.
- **Hybrid AI.** Free cloud AI providers sit behind a swappable provider interface. Local AI is optional. NOVA never depends on a single provider.
- **Local-first data.** Settings, history and memory stay on your PC. API keys go in Windows Credential Manager, never in files or source code.
- **Works offline.** Core desktop features keep working without internet.
- **Modular.** The core knows nothing about specific AI providers. Features plug in as modules.

## Requirements

- Windows 10 or 11 (64-bit)
- [uv](https://docs.astral.sh/uv/) (free, open source). uv installs Python 3.12 for you if needed.
- Git (optional, for version control)

## Quick start (Windows PowerShell)

```powershell
# 1. Install uv (one time)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"

# 2. From the project folder: create the environment and install locked dependencies
uv sync

# 3. Run NOVA
uv run nova
# or
uv run python -m nova

# 4. Check every core service and the kernel (secrets are never shown)
uv run nova --diagnose

# 5. Keep NOVA running headless until Ctrl+C (or Ctrl+Break)
uv run nova --run

# 6. Open the desktop window (closing the window stops NOVA)
uv run nova --gui

# 7. Optional, from a console: answers from a free cloud AI service
#    (the window's Settings > AI services does the same; see docs/ai-providers.md)
uv run nova --set-key groq          # the key goes only to Windows Credential Manager
uv run nova --ask "Hello, who are you?"
```

NOVA contacts no AI service until you switch one on (Settings > AI services, or
`[ai] providers` in `config.toml`) and save its key; [docs/ai-providers.md](docs/ai-providers.md)
explains the set-up, the free-tier limits and what each service does with your messages.
Nothing needs a payment method, and NOVA never upgrades or pays for anything.

### Chat

On the Chat page Enter sends and Shift+Enter starts a new line. Every reply says who
wrote it:

- **the AI service's name** (for example "Groq") for an AI answer, which streams in as it
  is written;
- **"NOVA (not AI)"** for NOVA's own answers: built-in commands (`/help`, `/status`,
  `/time`, `/providers`, `/settings`) and, when no AI service can answer, an honest
  explanation of why. NOVA never makes up an answer.

**Stop** ends a reply that is being written; the part already received is kept and
marked "stopped". A reply cut off by the network is marked "cut off", and one that
failed says why. **Retry** asks the last question again (only when you press it; NOVA
never retries a reply on its own). One reply is written at a time per conversation.
The AI receives the earlier, completely answered turns of the same conversation as
context; commands, NOVA's notes and stopped replies are not sent.

Conversations are **saved on this PC** in NOVA's database. **New chat** starts another
one, **History** reopens a saved one or deletes it, and "Delete all conversations"
removes them all after asking. `[history] keep_days` in `config.toml` deletes
conversations unused for that many days (0, the default, keeps them until you delete
them). A message that contains an API key or something shaped like one is neither
sent nor saved. The microphone button only says that voice input arrives in a later
milestone; NOVA never opens a microphone.

The window's System status panel shows NOVA's real state, updated about once a second:
overall health, the eight services (the AI layer included) with the reason for any problem, the kernel
(modules, event bus, dropped events, workers), the network ("No network traffic" when
no connectivity targets are configured), privacy, version and uptime. Secret values
never appear in it.

The Settings page (Ctrl+4) changes the two window preferences: reduce motion (System
follows Windows' animation setting; On or Off overrides it) and the tray icon. A choice
made there is saved in NOVA's database and takes precedence over `[ui]` in
`config.toml`; "Reset to config" removes it.

Its **AI services** card lists the free services NOVA knows. For each one you can switch
it on or off, move it up or down (NOVA asks them in that order and falls back to the
next), save or remove its key, choose a model, and **Check key**, which sends one small
request only when you press it (never with local only on). The key field hides what you
type, cannot be copied from and is emptied after every save; keys go only to Windows
Credential Manager and are never shown again. The list and models are saved in NOVA's
database and take precedence over `[ai]` in `config.toml`; they apply at once.

The page also shows the configuration NOVA started with (read-only, without hosts,
module options or secrets) and marks what arrives in later milestones.

### Keyboard and accessibility

| Keys | Does |
|---|---|
| Ctrl+1 / 2 / 3 / 4 | Chat (message field) / Memory / Skills / Settings |
| Tab, Shift+Tab | Next / previous item, in reading order; a crimson ring shows keyboard focus |
| Up, Down, Home, End (sidebar) | Move between pages |
| Enter / Shift+Enter | Send the message / new line |
| Tab to Stop, Retry, New chat, History | Stop a reply, ask again, start or open a conversation |
| Up, Down, Ctrl+C, Menu key (conversation) | Move between messages, copy one, open "Copy message" |
| Left, Right / Space (Settings) | Change Reduce motion / toggle the tray icon or reset |
| Esc | Close the status drawer (narrow windows) |

Every control has a name for screen readers (Narrator, NVDA), and NOVA announces
what appears on its own: each finished reply with who wrote it ("Groq: ..." or
"NOVA (not AI): ..."), who is writing, hints, Settings results and a change in NOVA's
health. Text meets WCAG AA contrast (4.5:1) on every
page, measured as rendered. The window works from 960 x 600 up (and maximised into
smaller work areas down to 640 x 480) at 100-200 % display scale. What only a person can check on real Windows (snapping, several
monitors, a real screen reader) is in
[docs/windows-manual-checklist.md](docs/windows-manual-checklist.md).

`nova --diagnose` exits with code 0 when every service is OK and 1 when any service runs
in degraded mode. Code 2 means NOVA could not use its data folder.

`nova --run` and `nova --gui` exit codes:

| Code | Meaning |
|------|---------|
| 0    | Clean shutdown. |
| 1    | Stopped with problems (a module failed, a hook timed out, a task refused to stop, or the rare forced exit when a worker thread is still stuck at the shutdown deadline); details in the log. |
| 2    | NOVA could not use its data folder; nothing was started. |
| 3    | `--gui` only: the window could not be shown (no display, Qt could not load, or the window failed to start). The kernel is still shut down cleanly; the reason is printed and logged. |
| 130  | A second Ctrl+C arrived during shutdown: NOVA stops waiting and exits within a few seconds, even if a worker thread is stuck (storage and log are flushed and closed first). |

Shutdown always finishes within `[kernel] shutdown_timeout_s` (15 s by default). Only
Ctrl+C can interrupt a shutdown; repeating SIGTERM or Ctrl+Break is ignored. See
[ADR-0004](docs/adr/0004-kernel-and-modules.md) for exactly what happens.

## Where NOVA keeps your data

Everything stays on this PC in **`%LOCALAPPDATA%\NOVA`** (local, non-roaming):

| Item | Location |
|---|---|
| Your settings file (optional) | `config.toml` (see `config/config.example.toml`) |
| Database (settings, chat history, AI service list; never keys) | `data\nova.db` |
| Database backups | `data\backups\` |
| Logs | `logs\nova.log` |

Set `NOVA_HOME` to move everything to another folder.

**API keys** are stored only in **Windows Credential Manager**, never in files. If secure
storage is not available, NOVA says so and saves nothing. Logs, error messages and
`--diagnose` output mask secrets automatically. Turning on **BitLocker** (free, built into
Windows) protects the data folder at rest.

**Network:** with the default settings NOVA makes **no external network connections**:
no TCP or UDP traffic leaves your PC, and no host names are looked up. Connectivity
checks only run against hosts you configure, and AI requests only go to the AI services
you switched on and saved a key for (plus one request when you press Check key).
On Windows, tools such as Resource Monitor or `Get-NetTCPConnection` may show NOVA's
Python process holding **one pair of connected `127.0.0.1` sockets**. That pair is
internal: Python's asyncio event loop, which runs NOVA's kernel, connects it to itself
so other threads (the window, the tray, Ctrl+C) can wake the loop. It never reaches
another program or computer.

## Degraded mode

If a service fails, NOVA keeps running and tells you:

| Problem | What NOVA does |
|---|---|
| Invalid `config.toml` | Uses built-in defaults; your file is left untouched |
| Log file not writable | Logs to the console only |
| Database locked, damaged or from a newer NOVA | Temporary in-memory database; a damaged file is renamed and kept, never deleted |
| Secure secret storage unavailable | No API keys can be used; nothing is stored insecurely |
| No AI service set up, offline, key refused or free limit reached | Chat keeps working: NOVA answers built-in commands and says honestly why AI is unavailable |
| Connectivity probe errors | Reported as offline; never crashes |
| Data folder unusable | **Stops** with a clear message (exit code 2) |

## Development

```powershell
uv run pytest               # tests
uv run pytest --cov         # tests with coverage
uv run ruff check .         # lint
uv run ruff format .        # format
uv run pyright              # strict type check
```

## Verify NOVA on your Windows PC (M4-M7)

One command, from the project folder in Windows PowerShell (5.1 or later), updates the
checkout to `m7-chat-integration` and runs every check that can be automated:

```powershell
git fetch origin; git switch m7-chat-integration; git pull --ff-only; uv sync --frozen; powershell -NoProfile -ExecutionPolicy Bypass -File scripts\verify-m4-m7.ps1
```

It needs no API key, no account and no payment. NOVA windows open for a few seconds; do
not type or click while it runs (about 15-25 minutes). Everything it writes goes to
`C:\nova-verify\auto-m4-m7\run-<time>\`: `summary.md` groups every check as AUTOMATED
PASS, FAIL, BLOCKED, MANUAL REQUIRED, UNSUPPORTED or NOT VERIFIED and maps it to the
twelve verification areas; `share\` is a copy with your user and computer names
replaced. Your real data folder (`%LOCALAPPDATA%\NOVA`), your running NOVA and NOVA's
keys in Credential Manager are not touched (the script proves it at the end).

The chat checks use a scripted test service: every reply says "[scripted test reply -
not AI]" and is labelled "Scripted test service (not AI)". A real AI service is checked
only with `-LiveProviders`, after you saved a free key yourself (`nova --set-key groq`);
without it, live use is reported NOT VERIFIED. What only a person can judge (what
Narrator says, the tray, snapping, a second monitor) is listed as MANUAL REQUIRED, with
the steps in [docs/windows-manual-checklist.md](docs/windows-manual-checklist.md).

## Project layout

```
src/nova/
  app.py            bootstrap / entry point
  core/             provider-agnostic core services:
    paths.py          data folder (%LOCALAPPDATA%\NOVA, NOVA_HOME override)
    config.py         typed settings: defaults -> config.toml -> NOVA_* env vars
    redaction.py      secret masking used everywhere
    logs.py           redacting, rotating logs; crash hooks
    secret_store.py   Windows Credential Manager (only)
    storage.py        SQLite database; migrations.py: versioned schema
    connectivity.py   privacy-first online/offline monitor
    health.py         OK / DEGRADED / FAILED service report
    errors.py         error types
    kernel.py         starts/stops everything; bounded shutdown, signals
    tasks.py          supervised tasks and worker threads
    events.py         event bus (bounded per-subscriber queues)
    registry.py       typed services shared between modules
    module.py         the module API (manifest, lifecycle, context)
    module_manager.py validation, dependency order, restarts, on/off
    module_storage.py each module's own namespaced storage
    permissions.py    module permissions (reserved ones always denied)
  ai/               the AI layer (ADR-0007; never imports Qt, the UI or modules)
    types.py          normalized messages, options, chunks, capabilities
    errors.py         normalized provider errors and the router's policy for each
    provider.py       the AIProvider interface every backend implements
    router.py         fallback chain, circuit breaker, one retry, local-only, offline
    quota.py          counts requests per provider per day (each provider's own midnight)
    offline.py        built-in commands without AI (/help, /time, ...); honest "AI unavailable"
    service.py        the one entry point: commands, routed replies, the "ai" health entry
    chat.py           conversations: history, streamed replies, Stop, retry, context (ADR-0009)
    benchmark.py      local AI benchmark: timings, memory, CPU, report (no default model chosen)
    providers/        the only code that names AI services (ADR-0008)
      chat_completions.py  one HTTP adapter for every service (streaming, errors, no key = no traffic)
      presets.py      Groq, Gemini, OpenRouter: address, default model, free-only rules, privacy
      local.py        the local AI server: started only through the Process Supervisor on
                      127.0.0.1 with a fresh random port and key each start, port-owner and
                      peer checks, idle unload (not wired into chat until M8.9)
  platform/         local AI support (M8; never imports secrets, the AI layer or the UI)
    resources.py      inference slots and memory/CPU pressure; reads only while a worker runs
    processes.py      Process Supervisor: the only place that starts programs; pinned hashes,
                      allow-listed options, minimal environment, restarts, heartbeat
    jobobject.py      Windows Job Objects: memory and CPU caps, kill when NOVA exits
    netguard.py       worker network layers (ADR-0011): in-worker guard, connection
                      monitor, Standard/Hardened mode texts, firewall state check
    elevation.py      Hardened mode: one UAC prompt, after consent, to add firewall rules
    loopback.py       free 127.0.0.1 ports and which process listens on one (never sends)
    models.py         Model Manager: reviewed catalogue, per-download consent, resume,
                      SHA-256 check before a file is used, pinned files from a verified zip
    catalogue.toml    reviewed downloadable files: llama-server (llama.cpp b13505, Windows
                      CPU x64) and the two Qwen3 benchmark candidates (no default chosen)
  modules/          features (chat; later voice, memory, vision, PC control)
    builtin.py        the explicit list of built-in modules (no plugins)
  runtime/          Qt-free bridge between core and window:
    kernel_thread.py  runs the kernel on its own thread and asyncio loop
    ui_backend.py     status snapshots, UI preferences, read-only configuration
    chat_runtime.py   chat and AI-service settings for the window, across threads
  local_cli.py      console commands: --download-model, --benchmark-local, --benchmark-report
  ui/               PySide6 desktop UI (imports only nova.ui; see ADR-0006)
    contracts.py      what the window may know: Backend protocol, frozen snapshots
    application.py    the window session; tray.py: tray icon
    main_window.py    pages, responsive layout, keyboard focus, saved geometry
    viewmodels/       UI logic without Qt (chat, providers, orb, layout, status, settings)
    widgets/          orb, sidebar, chat, status panel, settings, AI services, controls
    theme.py          colour tokens (WCAG AA) and stylesheet; resources.py: fonts, icons
    platform/         Windows-only touches (dark title bar, animation setting)
    assets/           bundled fonts and icons with their licences
tests/              unit, integration, runtime, ui (no Qt), gui (Qt), contract, fixtures
config/             config.example.toml: every setting, documented (never secrets)
docs/adr/           architecture decision records
docs/roadmap.md     status of every feature and the road to v0.1.0
docs/modules.md     how to write a module
docs/ai-providers.md  set-up, privacy, limits and troubleshooting of the cloud AI services
docs/windows-manual-checklist.md   what a person checks on real Windows before a merge
scripts/verify-m4-m7.ps1           runs every automatable M4-M7 check on a Windows PC
scripts/verify-m4.ps1              the earlier M4-only version (kept for comparison)
scripts/bench-m8.ps1               the local AI benchmark on the owner's PC (C:\nova-verify\bench-m8)
```

## Dependencies and licenses

All free and open source. Licenses are taken from each installed package's metadata.

**Runtime**

| Package | Purpose | License |
|---|---|---|
| PySide6-Essentials (+ shiboken6) | Desktop UI toolkit (Qt 6) | LGPL-3.0 (or GPL-2.0/3.0) |
| pydantic (+ pydantic-core, annotated-types, typing-inspection) | Typed, validated settings | MIT |
| platformdirs | Windows data folder location | MIT |
| tzdata | Time zones for free-tier reset times (Windows has none built in) | Apache-2.0 |
| httpx (+ httpcore, h11, anyio, idna, certifi) | HTTPS requests to the cloud AI services; no vendor SDKs | BSD-3-Clause (h11, anyio: MIT; certifi: MPL-2.0) |
| psutil | CPU and memory readings for the resource governor, only while a local AI worker runs | BSD-3-Clause |
| keyring (+ jaraco.classes, jaraco.functools, jaraco.context, more-itertools) | Windows Credential Manager access | MIT |
| pywin32-ctypes *(Windows only, via keyring)* | Credential Manager API bindings | BSD-3-Clause |
| SecretStorage, jeepney, cryptography, cffi, pycparser *(Linux only, via keyring; never used by NOVA)* | Linux keyring support | BSD-3 / MIT / Apache-2.0 or BSD-3 / MIT-0 / BSD-3 |

**Bundled UI assets** (in `src/nova/ui/assets`, details in its `NOTICES.md`; they ship
in the wheel, which a test checks)

| Asset | Purpose | License |
|---|---|---|
| Space Grotesk (Medium, Bold) | Wordmark and headings | SIL Open Font License 1.1 |
| Lucide icons (a small subset) | Interface icons | ISC (icons derived from Feather: MIT) |
| Segoe UI Variable / Segoe UI | Interface text: a Windows system font, not bundled | (Windows) |

**Development**

| Package | Purpose | License |
|---|---|---|
| ruff | Lint and format | MIT |
| pyright (+ nodejs-wheel-binaries, nodeenv) | Static type checking | MIT (nodeenv: BSD) |
| pytest | Testing | MIT |
| pytest-asyncio | Async tests | Apache-2.0 |
| pytest-cov (+ coverage) | Coverage measurement and gates | MIT (coverage: Apache-2.0) |
| uv / uv_build *(tool)* | Environment, lockfile, build backend | MIT or Apache-2.0 |

## Roadmap (Phase 01)

M1 Scaffold -> M2 Core services -> M3 Kernel -> M4 Desktop shell -> M5 AI layer -> M6 Cloud adapters -> M7 Chat and settings -> M8 Hardening and `v0.1.0`

What is done, what remains and the decisions still open: [docs/roadmap.md](docs/roadmap.md).
