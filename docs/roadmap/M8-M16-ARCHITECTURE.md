# NOVA 2.0: M8-M16 Architecture

Status: **PLANNING ONLY.** This is a proposal for review, not a description of
existing code. Revision 2 applies the owner's review: ADR-0010 (permissions), ADR-0011
(worker network) and ADR-0012 (licensing). Wherever it says "exists", it refers to `m7-chat-integration` at `560c380`.

## 1. Principles

1. **Extend, don't replace.** The M2 core services, the M3 kernel (event bus, service
   registry, task supervisor, modules), the M5 AI layer and the M4/M7 UI contracts stay.
   Every new subsystem plugs into them. Replacing a working piece needs an ADR with a
   technical reason.
2. **Local first, CPU first.** Every feature has a CPU-only path that is usable on an
   i7-6700 with 24 GB of RAM and no discrete GPU. Heavy features are optional, labelled
   "slow", and never required.
3. **Proposals, not actions.** AI output never executes anything directly. The Brain
   proposes typed actions; the Permission Broker decides; the Skill Engine executes;
   the Audit Log records.
4. **Denied by default; consent is a runtime decision by the user**, made in NOVA's own
   UI. It is explicit, scoped, revocable and audited. It is never set by config,
   environment variables, database edits, command-line options, or AI-generated or
   other untrusted text ([ADR-0010](../adr/0010-consent-gated-permissions.md)).
5. **Secrets never reach AI.** Stored keys are permanently out of reach of the Brain,
   Memory, Skills, Automation, Voice, Vision and every worker. No consent can change this.
   Keys are used only by `nova.ai.providers.*` for their own HTTP headers (ADR-0002).
6. **Untrusted data stays data.** Text from OCR, files, web pages, clipboard, tool
   output and model replies is marked untrusted and can never grant or widen permissions.
7. **Isolation where it is cheap and real, with its limits stated.** Native runtimes (LLM,
   speech, OCR) and skill execution run in child processes inside a Windows Job Object.
   The Job Object provides **lifetime and resource limits, not network isolation**.
   Network restrictions for workers are enforced by the separate layers in
   [ADR-0011](../adr/0011-worker-network-restrictions.md), and their limits are
   documented. In-process checks stay what ADR-0005 says they are: misuse guards, not a
   security boundary.
8. **Honest labels and honest failure.** Every reply says who wrote it (cloud AI, local
   AI or NOVA). Every failure is visible (`HealthReport`, the status panel, `--diagnose`).
9. **Bounded everything:** queues, retries, timeouts, memory, CPU, disk use and shutdown.

## 2. Layers and packages

```
                      +-------------------------------------------------+
  UI (Qt)             |  nova.ui: pages, widgets, view models (Qt-free) |
                      +------------------------+------------------------+
                                               | ui/contracts.py (typed, Qt-free)
                      +------------------------v------------------------+
  Runtime             |  nova.runtime: kernel thread, UI backend, bridges |
                      +------------------------+------------------------+
                                               | ServiceRegistry / EventBus
  +------------------------------------------- v ----------------------------------------+
  | Subsystems (Qt-free, each a package with typed contracts and services)               |
  |  nova.brain   nova.voice   nova.vision   nova.skills   nova.memory   nova.automation  |
  |      |            |            |              |             |              |          |
  |      +------------+------------+------- uses -+-------------+--------------+          |
  |                                     v                                                 |
  |  Shared foundations (nova.core and new nova.platform):                                |
  |   F1 PermissionBroker  F2 AuditLog  F3 ResourceGovernor  F4 ModelManager              |
  |   F5 ProcessSupervisor  F6 Action contract  F7 ActivityIndicators  F8 Untrusted text  |
  +----------------------------------------------------------------------------------------+
  | nova.ai (M5-M7): AIProvider, AIRouter, QuotaTracker, OfflineResponder, AIService,     |
  |                  ChatEngine, chat-completions adapter (cloud presets + local server)  |
  +----------------------------------------------------------------------------------------+
  | nova.core (M2-M3): config, logs, redaction, secret store, storage+migrations,          |
  |                    connectivity, health, kernel, events, registry, tasks, modules      |
  +----------------------------------------------------------------------------------------+
        child processes (Job Object, killed with NOVA):
        llama-server (LLM) | stt worker | tts (Piper, optional) | ocr worker | skill host
```

Package rules. Each one becomes an architecture test when its milestone lands.

| Package | May import | May not import |
|---|---|---|
| `nova.core` | stdlib, pydantic, keyring (secret store only) | Qt, `nova.ai`, subsystems, UI |
| `nova.platform` (new; Windows OS adapters: Job Objects, Win32, UIA, audio, OCR bindings) | `nova.core`, `ctypes`, the specific adapter library | Qt, `nova.ui`, `nova.ai` |
| `nova.ai` | `nova.core`, httpx | Qt, UI, runtime, subsystems |
| `nova.brain`, `nova.memory`, `nova.automation` | `nova.core`, `nova.ai`, `nova.platform` contracts, each other only through registry services | Qt, UI, `subprocess`, `socket` (they ask F5 and F4 instead) |
| `nova.voice`, `nova.vision`, `nova.skills` | as above, plus their **named** `nova.platform` adapter | Qt (except capture, which goes through a UI-side service; section 5.3) |
| `nova.runtime` | everything except widgets | Qt widgets directly (contracts only) |
| `nova.ui` | Qt, `nova.ui.*` | everything else (unchanged M4 rule) |

Why packages and not kernel modules? M3 modules may not use `subprocess`, `ctypes`,
`socket`, storage or the AI layer, and they run with permissions fixed at load time.
The subsystems need workers, OS APIs and runtime consent. They therefore follow the
pattern of `nova.ai`: services wired by the bootstrap and published in the
`ServiceRegistry`. The module system stays for small feature modules, which **use**
these services through `ScopedServices` (for example a "daily briefing" module
built on memory, brain and automation services).

## 3. Shared foundations (designed once, in M8)

### F1 Permission Broker (`nova.core.consent`, `nova.platform` for the UI prompt bridge)

Defined in [ADR-0010](../adr/0010-consent-gated-permissions.md). Summary:

- **Denied by default:** every sensitive permission is denied until the user grants it.
  This applies to a fresh install, a reset and a restored backup.
- **Permissions:**
  - `microphone`, `screen`, `filesystem.read`/`filesystem.write` (a folder tree);
  - `pc_control.apps`, `pc_control.windows`, `pc_control.input`, `clipboard.read`;
  - `network.host` (a host and a purpose), `memory.sensitive`.
- **Secrets are not on this list and can never be granted.** The Brain, Memory, Skills,
  Automation, Voice, Vision and workers have no path to stored keys (architecture tests),
  and the Context Manager drops any key-shaped text before it reaches a model.
- **Grant forms:** *once*, *for this session*, *until revoked*, or *until a date*. A grant is
  always scoped (a folder, an app, a host, a skill). `pc_control.input`, `screen`,
  `clipboard.read` and any `DESTRUCTIVE` action cannot be granted "until revoked".
- **Never a source of grants:** config, environment variables, database edits (HMAC),
  command-line options, module manifests, and AI-generated or other untrusted text.
- **Revocation** is immediate: streams close, dependent actions are cancelled, and queued
  workflow steps return to pending approval. Every revocation is audited.
- **Decision flow:** a requester (skill, workflow step or subsystem) sends a
  `ConsentRequest(permission, scope, reason, risk, requester, preview)`.
  1. The broker checks stored grants (HMAC-valid, in scope, not expired).
  2. If none applies, NOVA's own UI shows a prompt that needs an explicit approving
     action. The request is denied on timeout, when headless, when unattended, or when
     no window can show it.
  3. Every decision is written to the Audit Log **before** the permission is used.
- **Storage:** grants are kept in table `consent_grants` (schema v4). They are **signed
  with an HMAC** whose key lives in Credential Manager and never leaves the store:
  callers get only `sign()`/`verify()` with a purpose label (ADR-0010 section 3a). A grant
  epoch, also in Credential Manager, makes grants from before a revoke, reset or restore
  invalid (no stale replay). If Credential Manager is unavailable, signing fails closed:
  no persistent grants, only per-use prompts. This does not stop a determined local
  attacker, but a database copied, edited or injected from elsewhere is detected, and
  its grants are ignored and reported.
- **Supersedes ADR-0005's reserved table** (decision D2). Kernel modules still cannot
  request consent-gated permissions in their manifest; only subsystem services and
  skills (through the Skill Engine) can.

### F2 Audit Log (`nova.core.audit`)

- **Table and contents:** an append-only `audit_log` table (schema v4) with:
  - time and correlation id;
  - actor (user, brain, skill, workflow, system);
  - action, target (redacted), decision and outcome.
- **Tamper evidence:** each row carries a keyed MAC over the previous row's MAC (a keyed
  chain, purpose `audit.chain.v1`), with the chain head anchored in Credential Manager,
  checked by `nova --diagnose`. Without Credential Manager the chain is unkeyed and
  marked so. If an audit write fails, the sensitive permission is not used.
- **Limits:** an in-process audit and permission system is a misuse guard, not a
  security boundary against code already running as the user (ADR-0010 section 6).
- **Privacy:** no message text, no secrets, no OCR text. Retention can be configured
  (default 180 days), with export.

### F3 Resource Governor (`nova.platform.resources`)

- **Sampling:** CPU and RAM per process and for the whole system, through psutil
  (BSD-3-Clause) every 2 s, and only while a worker is active.
- **Inference slots:** at most one LLM generation, one STT job and one OCR job at a time,
  configured in `[resources]`. Requests queue up, and a full queue is refused politely.
- **Pressure:** free RAM below a threshold, or CPU sustained above a threshold, puts the
  system under *pressure*. Optional features (wake word, background summarisation,
  scheduled non-urgent runs) then pause, and this is shown in the status panel.
- **Model choice:** gives the Brain a hint ("this model needs about 5 GB; only 4 GB
  free").

### F4 Model Manager (`nova.platform.models`)

- **Catalogue:** a reviewed, versioned list in the repository with, for each model:
  name, kind (llm, stt, tts, ocr, embed, vad, wake), licence, source URL, size, SHA-256,
  RAM needed, and languages.
- **Discovery:**
  - `%LOCALAPPDATA%\NOVA\models\<kind>\...`;
  - user-chosen folders (read-only);
  - an existing Ollama installation, through its local API on `127.0.0.1` and only if
    the user enables it.
- **Download:** only after the user approves the specific model in the UI.
  - The dialog shows the host, size, licence and disk space.
  - Downloads are streamed with resume, verified against the pinned SHA-256, and then
    moved atomically into place. They never run during unattended automation.
- **Lifecycle:** reference-counted load and unload (with F5 and F3) and an idle unload
  timer.

### F5 Process Supervisor (`nova.platform.processes`)

- **Starting workers:** the only place that may start child processes, mirroring the
  `TaskSupervisor` rule for tasks.
  - Each child is placed in a Job Object with KILL_ON_JOB_CLOSE, a memory limit and
    CPU rate control where supported. **A Job Object does not restrict network access.**
- **Network enforcement** ([ADR-0011](../adr/0011-worker-network-restrictions.md)). No
  worker has external network access.
  - **L1, design:** workers have no network code paths, IPC uses pipes, and command lines
    are fixed (URL and download options are banned).
  - **L2:** a Python audit hook in our Python workers.
  - **L3:** a connection monitor that kills a worker found with any external socket, and
    audits it.
  - **L4, optional:** Windows Firewall outbound block rules per worker. This is the only
    OS-level prevention; it needs one admin approval.
  - **L5:** an AppContainer spike.
  - Without L4 or L5, OS-level prevention is **not** guaranteed. This limit is shown in
    Settings and in the security guide.
  - Downloads are done by the main process, never by a worker.
  - Child processes have no console and are hidden from the user.
- **IPC:**
  - our own Python workers use stdin/stdout pipes with length-prefixed JSON messages;
  - `llama-server` uses HTTP on `127.0.0.1` with a random port and a per-session API key.
- **Health:** heartbeats; a restart policy with a budget (as in M3 modules); bounded
  shutdown (each child gets the remaining shutdown deadline, then the Job closes).
- **Binaries:** shipped files or catalogue downloads only, verified by SHA-256 before
  every start. NOVA never runs a binary from `PATH` or one chosen by the model.

### F6 Action contract (`nova.core.actions`)

```python
@dataclass(frozen=True)
class ActionRequest:
    action: str            # "files.move", "apps.open", "input.type", ... (registered names only)
    args: Mapping[str, JSON]  # validated against the action's schema
    risk: RiskLevel        # READ_ONLY < REVERSIBLE < SENSITIVE < DESTRUCTIVE
    origin: Origin         # user | brain (with model id) | workflow (with run id)
    reason: str            # shown to the user
    correlation_id: str
```

- **Who produces requests:** the Brain's planner (M8) produces them and never executes
  them.
- **Execution (M11):** the Skill Engine re-validates each request, asks F1, executes it
  in the skill host, and records the result in F2.
- **Workflows (M13):** steps are `ActionRequest` templates.
- **Authority:** AI output can only *propose*. **Only the Permission Broker authorizes,
  and only the Skill Engine executes.** An architecture rule ensures that nothing else
  imports the executor.
- **Approval:** `SENSITIVE` and `DESTRUCTIVE` actions always need an explicit approval
  for that action, unless the user made a narrowly scoped standing grant for a
  `SENSITIVE` action. `DESTRUCTIVE` actions are **never** covered by a standing grant.

### F7 Activity indicators (UI contract `ActivityState`)

- One indicator area in the header and the tray icon shows the microphone, screen
  capture, input control, running workflow and model downloads.
- Each indicator is driven by the real resource state: the stream is open, the capture
  is running, input is being injected. It is never driven by intent.
- Narrator announces when each starts and stops.

### F8 Untrusted text (`nova.core.untrusted`)

- **Wrapping:** an `Untrusted(text, source)` wrapper for anything not typed by the user.
- **In prompts:** the Context Manager places it in delimited, labelled blocks, never in
  system instructions.
- **In actions:** the planner's actions are checked so that targets and arguments that
  come only from untrusted text are flagged and approval is required.
- **In logs:** logging and redaction treat it like message text (never logged).

## 4. Subsystems

### 4.1 AI Brain (M8): `nova.brain`

```
user text / voice / UI --> Command --> IntentRouter --> (chat | command | task)
                                           |                 |
                                   OfflineResponder     Planner --> ActionRequest[] (proposal)
                                                             |
 ContextManager <-- memory (M12), screen (M10), history ---- +--> BrainService.reply() --> AIService/AIRouter
                                                                                    |-- local: llama-server (ProviderKind.LOCAL)
                                                                                    |-- cloud: Groq/Gemini/OpenRouter (opt-in)
```

- **BrainService:** the single entry point used by the chat window, voice and automation.
  It wraps (does not replace) `AIService`. `ChatEngine` keeps history and streaming,
  calls the BrainService, and asks the ContextManager for context.
- **Model selection:**
  - per task class (`intent`, `chat`, `plan`, `summarise`, `embed`);
  - limited by `local_only`, resources (F3) and the user's order;
  - falls back through the existing router chain;
  - **no default local model is fixed in advance.** Qwen3-1.7B and Qwen3-4B are
    benchmarked on the target PC first (M8.5). The 4B model is never mandatory, and the
    1.7B model stays a supported, practical fallback.
  - A cloud model is never chosen automatically when the user is `local_only`, offline,
    or hasn't set up a key.
- **Intent Router:**
  1. command words (exist);
  2. deterministic patterns (time, open app, search memory, ...);
  3. a small local model with a JSON-schema grammar (llama.cpp `json_schema`) returning
     `{intent, slots, confidence}`;
  4. a low confidence falls back to chat or a clarifying question.
- **Planner:**
  - turns a task into `ActionRequest`s using the action schemas (F6);
  - small, bounded plans (at most 8 steps by default);
  - never sees secrets;
  - its output is validated against schemas and re-checked by F1 and M11.
- **Labels:** `ReplyPart.by_ai` exists. Add `ai_kind` (`local`/`cloud`) and the model name.
  The UI shows "Local AI · qwen3-4b", "Cloud AI · Groq" or "NOVA (not AI)".

### 4.2 Voice (M9): `nova.voice`

- `AudioInput` (sounddevice; the stream is open only while listening) feeds VAD (Silero
  ONNX in-process, about 1 MB) and then the STT worker (child process).
- `Speaker` (Windows OneCore/SAPI through `nova.platform` by default; Piper only after its
  licence review, under [ADR-0012](../adr/0012-third-party-licensing.md))
  speaks text chunks as the Brain streams them, and can be interrupted at once.
- **Modes:**
  - *push-to-talk* (default);
  - *click to talk*;
  - *wake word* (opt-in; an openWakeWord worker that keeps the stream open; the
    indicator is always on while it runs).
- **Languages:** English and Hindi. Language detection by Whisper; a fixed language
  in Settings improves accuracy and speed.

### 4.3 Vision (M10): `nova.vision`

- **Capture:** the GUI thread owns Qt, so capture is a **UI-side service**
  (`ui/platform/capture.py`) exposed through a contract. Vision asks for a capture via
  the broker, and the runtime hands the image over in memory.
- **Understanding:** the UI Automation tree (names, roles, bounds; reliable and cheap) is
  used first, then OCR (worker), then an optional local vision-language model (slow).
- **Output:** a `ScreenContext` (window list, focused window, UI elements, OCR text as
  `Untrusted`, optional image description) for the Brain and the Skill Engine.

### 4.4 Skills (M11): `nova.skills`

- **Built-in code skills** live in the repository, are reviewed, and each declares:
  - its actions, argument schemas and risk;
  - the permissions it needs, and whether it supports undo.
- **Declarative user skills:** TOML/JSON that composes built-in actions with parameters;
  validated; no code, expressions limited to templates. "Install" means copying a
  validated file into `%LOCALAPPDATA%\NOVA\skills` after the user reviews the
  permissions it asks for.
- **Execution:**
  1. the engine validates the request and asks F1;
  2. it sends the request to the skill host (child process, Job Object, time limit);
  3. it records the result (F2, and `action_runs`).
  - Undo data is kept where the action supports it.
- **Files:** canonical paths (`Path.resolve(strict=...)`, reparse points refused unless
  granted); paths must stay within granted roots; deletions go to the Recycle Bin;
  overwrite needs confirmation; size limits apply.
- **Apps:** launched from Start menu shortcuts or an allow-list, through `ShellExecuteW`
  with fixed verbs. Never `cmd`/PowerShell, never `shell=True`, never model-built
  command lines.

### 4.5 Memory (M12): `nova.memory`

- **Records:** `MemoryItem(kind, text, slots, source, confidence, sensitivity,
  created/updated/expires, revision)`.
- **Write:** Brain candidate, then classification (sensitivity), then duplicate and
  contradiction check, then auto-save (non-sensitive, if the user enabled it) or a user
  approval card.
- **Search:** FTS5 BM25 plus embedding cosine similarity, re-ranked by recency and
  importance. The Context Manager injects the top matches with "remembered from ..."
  labels.
- **User control:** everything is visible and editable on the Memory page; exports are
  plain JSON; deletes are real deletes (plus `secure_delete`; see M14).

### 4.6 Automation (M13): `nova.automation`

- **Workflow** = an ordered or branching list of steps (`ActionRequest` templates,
  waits, approvals, conditions on earlier step results). Validated and versioned.
- **Runner:** a durable state machine in the database (`runs`, `run_steps`), resumable
  after a crash. Each step goes through the Skill Engine, so permission and audit come
  for free.
- **Scheduler:** in-process on `TaskSupervisor`, while NOVA runs. Missed runs are listed
  for the user, never caught up silently.
- **Approvals:** a step at or above its approval threshold pauses the run and shows an
  approval card (window, plus a tray notification). Timeout means the run is cancelled.

### 4.7 Security (M14)

M14 verifies and hardens the controls designed into F1-F8. Additions:

- the optional app lock;
- backup and restore with optional encryption;
- secure delete;
- adversarial tests;
- dependency auditing;
- the threat model document.

## 5. Process and threading model

| Context | Runs | External network |
|---|---|---|
| GUI thread (main) | Qt, widgets, capture (Qt), consent prompts | none |
| Kernel thread (asyncio) | kernel, event bus, subsystems' async services, Brain orchestration, scheduler, runner, Model Manager downloads | only for authorized actions (cloud AI the user set up, an approved download, update check on request) |
| Thread pool (`run_blocking`) | short blocking calls (SQLite, file metadata) | none |
| Child: `llama-server` | LLM inference | **none**; listens on `127.0.0.1` with a per-session key |
| Child: `nova-stt` | faster-whisper or whisper.cpp | **none** (pipes) |
| Child: `nova-ocr` | OCR engine | **none** (pipes) |
| Child: TTS engine (only after licence review) | TTS | **none** (pipes) |
| Child: `nova-skillhost` | skill execution with Job Object limits | **none** (pipes) |
| Child: `nova-wake` (optional) | wake-word detection | **none** (pipes) |

"None" for workers is enforced by ADR-0011 layers L1-L3 always and L4/L5 where enabled.

Bounded shutdown extends M3's. Each child gets a stop request, then the remaining
deadline, then the Job Object closes (everything in it is killed). `os._exit` stays only
in `app.py`.

## 6. Data and migrations

| Schema | Milestone | Tables |
|---|---|---|
| v3 (exists) | M7 | `app_meta`, `settings`, `secret_index`, `usage_counters`, `conversations`, `chat_messages` |
| v4 | M8 | `audit_log`, `consent_grants`, `models` (catalogue state, benchmarks), `chat_messages.ai_kind`/`model` columns |
| v5 | M9/M10 | `devices` (chosen audio devices; ids only), `capture_log` (metadata only, no images) |
| v6 | M11 | `skills` (declarative installs), `action_runs` (request, decision, result, undo data reference) |
| v7 | M12 | `memories`, `memory_revisions`, `memory_sources`, `memories_fts` (FTS5), `memory_vectors` |
| v8 | M13 | `workflows`, `workflow_versions`, `runs`, `run_steps`, `schedules` |

- Every migration runs inside a transaction, backs up first (exists), and has a
  rollback test, a "downgrade refused" test, and a test on a realistic v3 database copy.
- FTS5 is available in the SQLite shipped with Python (3.53.1 in the container). The
  Windows build is checked in M12.1 before it is relied on.
- **Files:** `models\`, `skills\`, `exports\`, `backups\` under `%LOCALAPPDATA%\NOVA`. No
  registry use (ADR-0001 stays).

## 7. Configuration

- New sections beside the existing ones: `[brain]`, `[models]`, `[resources]`,
  `[voice]`, `[vision]`, `[skills]`, `[memory]`, `[automation]`, `[security]`, `[audit]`.
- New `[meta] config_version`. A loader step upgrades older files in memory and writes
  nothing without the user's action.
- Consent and permissions are **never** config keys. The existing loader already
  rejects a `permissions` key and secret-looking keys; F1 adds `consent` and `grant`
  to that rejection.

## 8. Logging, errors and observability

- **Errors:** the existing `NovaError` hierarchy is extended per subsystem
  (`BrainError`, `VoiceError`, `SkillError`, ...). Errors are always normalized at the
  adapter boundary, as with `AIError`.
- **Correlation id:** one id per command, carried through workers, so `nova --diagnose`
  and the diagnostics bundle can follow a voice command to its actions.
- **Health:** every subsystem and worker reports to `HealthReport`. The status panel
  gains rows for the Brain, models, voice, vision, skills, memory and automation.
- **Never logged:** message text, OCR text, audio, screenshots, memory content or
  secrets (the redaction tests are extended to the new subsystems).

## 9. Testing architecture

- **Fakes for every boundary:**
  - a scripted local-model server (reusing the in-process httpx transport from the M7
    probe);
  - WAV fixtures instead of a microphone;
  - image fixtures instead of the screen;
  - a fake UIA tree;
  - a skill host running in-process for unit tests (with a real subprocess in
    integration tests);
  - an injected clock for the scheduler.
- **CI isolation:** no live microphone, screen, input injection or model download in CI.
  Real-runtime tests are opt-in markers (`slow_model`, `needs_audio`), as with M6's
  `LIVE_AI_TESTS`.
- **Architecture rules per milestone:** which package may import which adapter library,
  only F5 starts processes, only the Skill Engine executes actions, and no `shell=True`
  anywhere.
- **Verification scripts:** `scripts/verify-m8.ps1` and so on, modelled on
  `verify-m4-m7.ps1`, with isolated homes.
