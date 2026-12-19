# NOVA 2.0: M8-M16 Master Roadmap

Status: **APPROVED AND LOCKED by the owner on 18 Dec 2026 (revision 2, commit `a951749`).**
**PLANNING ONLY. Nothing here is implemented, and implementation has not started.**
Approving the roadmap does not start M8. Each milestone still needs its own explicit
approval. ADR-0010, ADR-0011 and ADR-0012 were conditionally accepted on 18 Dec 2026
and finally accepted by the owner in M8.1 on 19 Dec 2026 (see
[INDEX.md](../adr/INDEX.md)). Changing this roadmap later requires a new revision approved by the owner.
Written 18 Dec 2026 on branch `m8-m16-planning`, based on `m7-chat-integration` at
`560c380`. **Revision 2** (same day) applies the owner's review of `81da970`:
- permissions;
- licensing;
- worker network;
- performance targets;
- Windows 10/11;
- approval gates.

Every milestone below needs the owner's explicit approval before work begins. **No
milestone starts automatically when the previous one ends.**

Companion documents:

| Document | Contents |
|---|---|
| [M8-M16-ARCHITECTURE.md](M8-M16-ARCHITECTURE.md) | target architecture, shared services, process model, data, config |
| [M8-M16-DEPENDENCY-MAP.md](M8-M16-DEPENDENCY-MAP.md) | dependency graph, shared services, build order |
| [M8-M16-TECH-STACK.md](M8-M16-TECH-STACK.md) | technologies, licences, hardware feasibility |
| [M8-M16-ACCEPTANCE-CRITERIA.md](M8-M16-ACCEPTANCE-CRITERIA.md) | acceptance criteria and test strategy per milestone |
| [M8-M16-RISK-REGISTER.md](M8-M16-RISK-REGISTER.md) | risks, security risks, mitigations |
| [ADR index](../adr/INDEX.md) | single source of ADR numbers, statuses and numbering history |
| [M8-IMPLEMENTATION-PLAN.md](M8-IMPLEMENTATION-PLAN.md) | detailed M8 plan (revision 2) |
| [ADR-0010](../adr/0010-consent-gated-permissions.md) (accepted 19 Dec 2026) | permissions: denied by default, explicit consent, secrets never grantable |
| [ADR-0011](../adr/0011-worker-network-restrictions.md) (accepted 19 Dec 2026) | worker processes and how network restrictions are enforced, with limits |
| [ADR-0012](../adr/0012-third-party-licensing.md) (accepted 19 Dec 2026) | licensing policy for software, models and voices |

## 1. Repository state at planning time

| Item | State (checked 18 Dec 2026) |
|---|---|
| `main` | `347567a` (merge of M3, PR #2). Contains M1-M3 only. |
| `m7-chat-integration` | `560c380`, 45 commits ahead of `main` and 0 behind. Contains M4-M7. |
| PR #3 (`m7-chat-integration` into `main`) | **Open, not merged**. GitHub reports it mergeable with no conflicts. All checks on `560c380` passed (CI twice, verification script once). |
| Planning branch | `m8-m16-planning`, from `560c380`. Holds documentation only. |
| Licence | No LICENSE file in the repository; `pyproject.toml` is marked `Private :: Do Not Upload`. This matters for GPL components (see decision D3). |

Because PR #3 is not merged, every M8-M16 branch starts from `m7-chat-integration`, or
from `main` once the owner merges PR #3. These documents assume the M7 code as it is at `560c380`.

## 2. What M1-M7 already provide (reused, not rebuilt)

| Layer | Existing pieces (source) | Role in M8-M16 |
|---|---|---|
| Core services | `core/config.py` (pydantic sections, TOML plus `NOVA_*` environment variables, secret-looking keys rejected), `core/logs.py` and `core/redaction.py`, `core/secret_store.py` (Windows Credential Manager only), `core/storage.py` and `core/migrations.py` (SQLite WAL, STRICT tables, `user_version` schema v3, backup before migration), `core/connectivity.py` (UNKNOWN by default, zero traffic), `core/health.py` | Base for every subsystem. New tables arrive as migrations v4 and later; new config sections are added beside the existing ones. |
| Kernel | `core/kernel.py`, `core/events.py` (bounded per-subscriber queues, reserved namespaces), `core/registry.py` (typed `ServiceKey`, scoped services), `core/tasks.py` (`TaskSupervisor`, `run_blocking`, watchdog), `core/module*.py`, `core/permissions.py` | Event bus and service registry connect the subsystems. Supervised tasks carry all background work. The permission model is **extended** (see the architecture document, section 4). |
| AI layer | `ai/provider.py` (`AIProvider`, `ProviderKind.LOCAL`/`CLOUD`, `Capabilities.tools`/`vision` reserved), `ai/router.py` (fallback chain, circuit breaker, `local_only`), `ai/quota.py`, `ai/offline.py`, `ai/service.py`, `ai/chat.py` (`ChatEngine`, history, context), `ai/providers/chat_completions.py` (OpenAI-compatible adapter) | The M8 AI Brain is built **on** this layer, not beside it. A local llama.cpp server speaks the same OpenAI-compatible protocol, so the existing adapter can drive it. |
| Runtime and UI | `runtime/kernel_thread.py`, `runtime/chat_runtime.py`, `runtime/ui_backend.py`, `ui/contracts.py`, view models (Qt-free), widgets, tray, accessibility (UIA tests) | New pages (models, voice, vision, skills, memory, automation, security) follow the same pattern: Qt-free contracts and view models, then widgets. |
| Quality gates | about 1450 tests, `tests/unit/test_architecture.py` rules, Windows CI, `scripts/verify-m4-m7.ps1` | Each milestone gets the same: an architecture rule for its boundaries, Windows CI, and a verification script. |

## 3. Conflicts with the existing plan and code, and decisions

Status after the owner's review of `81da970`: **Decided** means the owner has ruled;
**Open** means a decision is still needed.

| # | Conflict | Resolution | Status |
|---|---|---|---|
| D1 | `docs/roadmap.md` defines **M8 = hardening, installer, docs, `v0.1.0`** and puts local AI, voice, memory, skills and vision in "Phase 02". The directive defines M8 = AI Brain and puts the installer in M16. | **Keep the M8-M16 numbering as proposed.** `docs/roadmap.md` is updated when M8 starts. M8-M16 are separate milestones, each approved on its own. | Decided |
| D2 | ADR-0005: `microphone`, `screen`, `pc_control`, `filesystem` and `secrets` are **reserved and always denied**, and nothing can grant them. M9-M13 need some of them. | [ADR-0010](../adr/0010-consent-gated-permissions.md): every sensitive permission stays **denied by default**. A grant is explicit, scoped, revocable and audited, made by the user in NOVA's own UI. Config, environment variables, database edits, command-line options and AI-generated or other untrusted text can never grant one. **Secrets are never grantable**: the Brain, Skills, Automation and all workers can never reach stored keys, and no key ever reaches an AI model. | Decided (direction); ADR-0010 to be accepted at M8 start |
| D3 | No licence is declared. Maintained Piper and espeak-ng are GPL-3.0. openWakeWord's pre-trained models are CC BY-NC-SA 4.0. Some model sizes carry restricted licences. | [ADR-0012](../adr/0012-third-party-licensing.md): a separate executable does **not** remove all GPL obligations. Windows SAPI/OneCore is the default TTS. Piper is **not bundled** until its engine, voice and distribution licences are reviewed. Non-commercial wake-word models are never in a distributable build without explicit licence approval. Every model version's licence is verified before it enters the catalogue. | Decided (policy). **Open:** NOVA's own licence, needed before M16. |
| D3a | Job Objects do not isolate the network. | [ADR-0011](../adr/0011-worker-network-restrictions.md): layered enforcement (design, Python audit hook, a connection monitor that kills the worker, optional firewall rules, an AppContainer spike), with the limits documented. No worker gets unrestricted network access. | Decided (direction) |
| D4 | ADR-0005 forbids third-party plugins and dynamic loading. M11 asks for "skill installation" and "plugin-like local skill extensions". | Installable skills are **declarative** (a manifest that composes built-in actions; no code). Code skills stay built-in and reviewed. True third-party code would need OS-level isolation (AppContainer), which is out of scope (risk R-S5). | Open |
| D5 | Architecture tests forbid `ollama`, `llama-cpp`, `sounddevice`, `cv2`, `mss`, `win32gui`, `keyboard` and others in `pyproject.toml` or `src`. | Each milestone replaces the blanket ban with a **narrower rule**: only one named adapter module may use the library, behind its permission. The ADR that does this is written first. Rules are never just deleted. | Open |
| D6 | The idle-CPU budget (under 2 %) cannot hold with a wake word or always-on VAD running. | The budget stays for the default configuration. Each optional background feature gets its own published budget, shown in Settings. | Open |
| D7 | Code signing certificates cost money. | The installer is unsigned. SmartScreen will warn; this is documented, and SHA-256 checksums are published. | Open |
| D8 | Automatic updates contact the internet. | No automatic checks. "Check for updates" runs only when the user presses it, and only against GitHub Releases. | Open |

## 4. Milestones at a glance

Complexity: S (under 1 week), M (1-2 weeks), L (2-4 weeks), XL (over 4 weeks) of
focused single-developer work. These are relative estimates, not commitments.

| Milestone | Goal | Key new pieces | Depends on | Complexity | Main risks |
|---|---|---|---|---|---|
| **M8 AI Brain** | One brain interface over local and cloud models; context, intent, planning; resource-aware | Foundations F1-F8 (Permission Broker, Audit Log, Resource Governor, Model Manager, Process Supervisor with network enforcement, Action contract, indicators, untrusted text), llama.cpp local provider (model chosen by benchmark), Context Manager, Intent Router, Planner, Models page | M5-M7 | **XL** | CPU speed of local models (R-H1), model licences (R-L3), download privacy (R-P2) |
| **M9 Voice** | Push-to-talk STT, TTS, optional wake word, Hindi and English | Audio I/O adapter, VAD, STT worker (faster-whisper or whisper.cpp; Vosk light), TTS (Windows voices by default; Piper only after licence review), mic indicator, Audio settings | M8 (F1, F3, F4, F5) | **L** | Hindi accuracy on CPU (R-H3), CPU budget (R-H2), wake-word licence (R-L2) |
| **M10 Vision** | Permissioned screenshots, OCR, window and UI understanding | Capture service (Qt), OCR worker (Windows OCR or RapidOCR), UI Automation reader, window inventory, capture indicator, optional local VLM | M8 (F1-F5) | **L** | VLM too slow on CPU (R-H4), sensitive content on screen (R-P3) |
| **M11 Skills** | Typed, permissioned actions; built-in skills; declarative user skills | Skill Engine, registry, action log, built-in skills (apps, windows, files, clipboard, browser open, input), skill host process | M8 (F1, F2, F5, F6); M10 optional (UI targeting) | **XL** | Arbitrary execution (R-S1), destructive file ops (R-S3), input-injection misuse (R-S4) |
| **M12 Memory** | Long-term, searchable, correctable memory with sources and consent | Memory store (schema), FTS5 plus local embeddings, dedupe and contradiction checks, Memory page, import/export | M8 (Context Manager, F4) | **L** | Wrong or contradictory memories (R-Q2), privacy of stored facts (R-P4) |
| **M13 Automation** | Approved, resumable multi-step workflows and schedules | Workflow model, runner, scheduler (in-process), approval checkpoints, run history, Task Monitor page | M11, M8 (Planner, F1-F3); M12 optional | **L** | Runaway or unattended actions (R-S6), recovery after a crash (R-Q3) |
| **M14 Security** | Dedicated audit and hardening (security is built in from M8, not added here) | Threat model, optional app lock, broker hardening, injection defences review, backup and restore, secure delete, dependency audit, security test suite | M8-M13 | **L** | Prompt injection through OCR, web or files (R-S2) |
| **M15 Integration** | One command flow across text, voice, vision, skills, memory and automation | Unified command pipeline, shared context, voice-to-action and vision-to-action, unified logs, end-to-end suite, performance report | M8-M14 | **L** | Interaction bugs between subsystems (R-Q4), latency stacking (R-H5) |
| **M16 Release** | Stable daily use | Installer (Inno Setup) and uninstaller, frozen app, updater (manual), integrity checks, backup and restore UI, guides, acceptance run | M15 | **L** | Antivirus false positives on frozen Python (R-R1), unsigned installer (D7) |

Total: roughly 6-9 months of focused single-developer work. The largest uncertainties are
M8 (local model performance) and M11 (safe execution). All durations and performance
figures in this package are **provisional** until measured.

### Approval gates

- Each milestone is a separate, approval-based unit with its own branch, report and
  owner approval.
- **No milestone begins automatically after the previous one**, even when every test
  passes. The next milestone starts only after the owner explicitly says so.
- Within a milestone, the owner may stop, descope or reorder sub-steps at any report.

### Security from M8 onward (not postponed to M14)

| Milestone | Security controls delivered in that milestone |
|---|---|
| M8 | Permission Broker (denied by default, explicit and audited consent, HMAC grant store, revocation UI), Audit Log, secrets unreachable from the Brain, key scan on all AI context, typed action proposals only, untrusted-text handling, worker network enforcement L1-L3 (ADR-0011), optional firewall hardening (L4), AppContainer spike (L5), loopback key for `llama-server`, hash-pinned binaries and models, licence-verified catalogue (ADR-0012) |
| M9 | Microphone denied by default; stream open only while listening; indicator tied to the real stream; immediate revocation; no audio on disk by default; STT/TTS workers with no network |
| M10 | Screen capture only on a user action or an approved step; indicator; deny-list and redaction; OCR and UIA text handled as untrusted |
| M11 | Only the Skill Engine executes, and only after the broker authorizes; schemas; no shell; path canonicalisation and scope roots; Recycle Bin; input confirmation for each action; skill host with limits; fuzzing |
| M12 | Sensitive memories need approval; secrets refused; provenance; real deletion; validated imports |
| M13 | Approval checkpoints that unattended runs cannot pass; limits; durable audit of every step |
| M14 | Independent review of all the above, the threat model, adversarial and fuzz suites, backup and restore, secure delete, dependency and licence audits |
| M15-M16 | Regression of every security test, the security guide, release integrity (checksums, signatures) |

## 5. Milestone plans

Every milestone follows the same workflow: inspect, then plan, then **owner approval**,
then implement in small commits, then test (Linux, Windows CI, verification script, manual
checklist), then report, then **owner approval** before the next milestone. Sub-steps are
numbered like M7's (M8.1, M8.2 and so on) so each can be reviewed and reverted alone.

### M8 AI Brain (branch `m8-ai-brain`)

1. **M8.1 ADRs:**
   - the owner accepts or amends the proposed ADR-0010 (consent-gated permissions;
     replaces ADR-0005's reserved table), ADR-0011 (worker network restrictions) and
     ADR-0012 (licensing);
   - new ADR-0013 (AI Brain) and ADR-0014 (model management and downloads).
2. **M8.2 Foundations:** Audit Log (schema v4), Permission Broker with consent records
   (no consent-gated permission is used yet), Action contract (`ActionRequest`,
   `RiskLevel`, `ActionResult`). All Qt-free, with unit tests and architecture rules.
3. **M8.3 Resource Governor:** CPU and RAM sampling (psutil, BSD-3), inference slots,
   limits from config, an "under pressure" state shown in the status panel.
4. **M8.4 Process Supervisor and Model Manager:**
   - Child processes run in a Windows Job Object (killed with NOVA). The Job Object
     handles lifetime and resources only, **not network**.
   - Network enforcement follows ADR-0011: no network code paths (L1), a Python audit
     hook (L2), and a connection monitor that kills the worker (L3). The optional
     "Harden network" firewall rules (L4) need one admin approval. An AppContainer spike
     (L5) reports its findings.
   - Model discovery in `%LOCALAPPDATA%\NOVA\models`, and optionally in an existing
     Ollama install. Downloads only after the user approves one, with the host shown, a
     pinned SHA-256, resume, and a free-disk check.
   - Catalogue entries carry a verified licence for each exact model version (ADR-0012).
5. **M8.5 Local provider and benchmark:**
   - **Runtime:** a llama.cpp `llama-server` child bound to `127.0.0.1` on a random
     port, with a per-session random key, driven through the existing chat-completions
     adapter as `ProviderKind.LOCAL`. Model lifecycle: load on demand, unload when idle,
     warm-up off by default.
   - **Benchmark first:** before any default is chosen, Qwen3-1.7B and Qwen3-4B (Q4)
     are benchmarked on the owner's i7-6700 / 24 GB / CPU-only PC. Measured: peak and
     steady RAM, CPU use, first-token latency (short and long prompts), generation
     speed, and load and unload time.
   - **Model choice:** the 4B model is **not mandatory**. The 1.7B model stays a
     supported, practical fallback. The user can choose either model, or none.
6. **M8.6 Context Manager:** token-aware budgets per model (replaces M7's fixed 20
   messages / 24 000 characters with model limits), summarising older turns, and
   attaching sources. `ChatEngine` delegates to it.
7. **M8.7 Intent Router:** commands, then deterministic rules, then a JSON-schema-
   constrained call to a small local model, then a fallback to chat. Each result carries
   a confidence and its source.
8. **M8.8 Planner:** produces **proposals** (typed `ActionRequest` lists) and never
   executes them. Execution arrives in M11, which validates every proposal.
9. **M8.9 Brain service and UI:** `BrainService` over the router, context, intent and
   planner. Labels: "Local AI (model)", "Cloud AI (service)", "NOVA (not AI)". A Models
   page shows found models, RAM needed, speed measured on this PC, and load/unload.
10. **M8.10 Tests, verify script and docs.**
    - The benchmark report from M8.5 goes to the owner, who confirms the defaults and
      the provisional performance targets.
    - The verify script runs on Windows 10 (the owner's PC) and Windows 11 (see the
      acceptance criteria, gate G13).

### M9 Voice (branch `m9-voice`)

1. M9.1 ADR-0015 Voice. It amends the capability ban for `sounddevice` (MIT) to one
   adapter file and makes `microphone` consent-gated.
2. M9.2 Audio I/O: device list and selection, and a capture stream that is open **only**
   while listening. A microphone indicator in the window and the tray whenever the
   stream is open.
3. M9.3 VAD (Silero, ONNX) and push-to-talk (a hotkey inside NOVA's window and a button).
4. M9.4 STT worker process: faster-whisper int8 (or whisper.cpp). Default model `base`
   for English and `small` for Hindi, chosen in Settings. Vosk is the light alternative.
5. M9.5 TTS: Windows OneCore/SAPI voices by default (built in, including Hindi voices
   where installed). Speech can be interrupted at once (barge-in stops playback).
   **Piper is not bundled or offered** until its engine, voice and distribution
   licences are reviewed and approved (ADR-0012).
6. M9.6 Optional wake word (openWakeWord, **off by default**, explicit opt-in, CPU cost
   shown). Its pre-trained models are non-commercial (CC BY-NC-SA 4.0). They are allowed
   only for the owner's personal use, and never in a distributable build without explicit
   licence approval (ADR-0012). A custom model with clean data is the alternative.
7. M9.7 Conversation flow: voice turn, then Brain, then spoken reply; Stop and interrupt.
8. M9.8 Audio settings page, tests (recorded WAV fixtures, never a live microphone in
   CI), verify script, docs.

### M10 Vision (branch `m10-vision`)

1. M10.1 ADR-0016 Vision. `screen` becomes consent-gated; every capture is a user action
   or an approved step; a visible indicator; nothing is captured in the background.
2. M10.2 Capture service through Qt (`QScreen.grabWindow`; no new dependency): full
   screen, one window, or a region the user selects. Images stay in memory unless the
   user saves them.
3. M10.3 Window inventory (Win32 through `ui/platform` ctypes, or pywin32) and a UI
   Automation reader (the accessibility tree is the main source for "UI element
   detection"; pixels are the fallback).
4. M10.4 OCR worker: Windows.Media.Ocr (built in) or RapidOCR (ONNX); Hindi through
   whichever engine supports it on this PC (measured in M10).
5. M10.5 Image analysis: OpenCV (Apache-2.0) only where needed (template matching,
   preprocessing). An optional local vision model through llama.cpp multimodal, labelled
   "slow" (see the tech stack document).
6. M10.6 Redaction: an optional blur of password fields and of windows on a deny list.
7. M10.7 Vision context for the Brain (OCR text and UI tree, marked **untrusted data**).
8. M10.8 Tests with image fixtures, verify script, docs.

### M11 Skills and Tools (branch `m11-skills`)

1. M11.1 ADR-0017 Skills: the action model, risk levels, declarative user skills,
   sandboxing limits, and `pc_control` and `filesystem` as consent-gated scoped
   permissions.
2. M11.2 Skill Engine and registry (built-in code skills plus declarative skills
   validated against a schema). Execution log (schema v6).
3. M11.3 Skill host process (Job Object, CPU, memory and time limits, kill on timeout).
   Its arguments are validated twice: in the planner's output and again in the broker.
4. M11.4 Built-in skills:
   - open apps (allow-listed from the Start menu; never a shell);
   - window management (focus, arrange, minimise);
   - files within granted folders (canonical paths, deletions go to the Recycle Bin);
   - clipboard (read only with consent);
   - "open URL in the default browser";
   - keyboard and mouse input (confirmed per action, with a visible countdown and Esc to abort).
5. M11.5 Failure recovery: dry-run previews, undo where possible (moves, renames,
   Recycle Bin), retry policy, and a clear failure report.
6. M11.6 Safe browser automation is **optional**: Playwright with its own browser, a
   separate profile, user-approved domains only. Off by default because of its size and
   network use.
7. M11.7 Skills page (list, permissions, enable or disable, log), skill developer guide,
   tests, verify script.

### M12 Advanced Memory (branch `m12-memory`)

1. M12.1 ADR-0018 Memory: types (short-term, long-term, preference, project),
   provenance, consent, expiry.
2. M12.2 Schema v7: `memories`, `memory_sources`, FTS5 index, embedding vectors (BLOB),
   revisions (for correction and undo).
3. M12.3 Embeddings: a small multilingual model on ONNX Runtime (for example
   multilingual-e5-small). Brute-force cosine similarity (numpy) up to about 50 000 items;
   `sqlite-vec` only if measurements need it.
4. M12.4 Write path: candidates proposed by the Brain, **user approval for sensitive
   categories**, duplicate detection (similarity plus slot keys), contradictions shown
   to the user, never overwritten silently.
5. M12.5 Read path: hybrid search (FTS5 plus vectors), recency and importance, injected
   by the Context Manager with source labels.
6. M12.6 Memory page: search, edit, correct, delete, expire, export and import (JSON,
   validated, with a preview before import).
7. M12.7 Migration, recovery and backup tests, verify script, docs.

### M13 Automation (branch `m13-automation`)

1. M13.1 ADR-0019 Automation: workflows, approval checkpoints, scheduling only while
   NOVA runs (no Windows service), limits.
2. M13.2 Workflow model: typed steps that use skills; validated; versioned. Schema v8:
   workflows, runs, steps, schedules.
3. M13.3 Runner: step state machine, checkpointed to the database, resumable after a
   crash, cancellable, retries with backoff, per-run resource limits.
4. M13.4 Scheduler on `TaskSupervisor` (cron-like and one-time; runs missed while
   NOVA was closed are reported, never run silently).
5. M13.5 Approval system: sensitive or destructive steps pause for the user (window
   or tray notification). Unattended runs never pass an approval checkpoint.
6. M13.6 Task Monitor page: running and queued runs, history, failure reports, cancel.
7. M13.7 Tests (time travel with an injected clock, crash and resume), verify script, docs.

### M14 Security and Privacy (branch `m14-security`)

1. M14.1 Threat model (STRIDE per subsystem, data-flow diagrams), building on what M8-M13
   already did.
2. M14.2 Optional local app lock (Windows Hello through the built-in UserConsentVerifier,
   or a PIN stored as an scrypt hash). The Windows account remains the primary boundary.
3. M14.3 Independent review of the Permission Broker, consent history and revocation
   (all built in M8), and of the worker network layers. Decide on AppContainer (L5) from
   the M8 spike.
4. M14.4 Injection defences: taint tracking of untrusted context (OCR, files, web, tool
   output), no permission escalation through model text, policy tests with adversarial
   fixtures.
5. M14.5 Path traversal, command injection and input validation sweep, plus fuzz tests for
   every parser (config, skills, workflows, imports).
6. M14.6 Backup and restore (database, config, memory export; optional password-based
   encryption with `cryptography`), secure deletion (SQLite `secure_delete`, `VACUUM`;
   SSD limits documented).
7. M14.7 Dependency checks in CI (pip-audit, licence check), security report,
   vulnerability list, remediation plan.

### M15 Complete Integration (branch `m15-integration`)

1. M15.1 Unified command pipeline: text, voice and UI all become one `Command`, then
   intent, then plan, then permission, then action, then response.
2. M15.2 Shared context across subsystems (conversation, memory, screen, active window,
   running workflows), with privacy labels.
3. M15.3 Voice-to-action and vision-to-action paths, always through the broker.
4. M15.4 Graceful recovery: worker restarts, degraded modes shown in the status panel.
5. M15.5 Unified logs (correlation id per command across workers) and a diagnostics bundle
   (redacted).
6. M15.6 End-to-end and regression suite, performance report, known limitations.

### M16 Final Production Release (branch `m16-release`)

1. M16.1 Freeze the app (PyInstaller one-folder; Nuitka if antivirus or startup results
   are better) and the Inno Setup installer and uninstaller. The uninstaller keeps user
   data unless the user asks to remove it.
2. M16.2 Updater: manual check against GitHub Releases, SHA-256 and minisign signature
   verification, rollback.
3. M16.3 Version management (semantic versions, schema and config versions, migration
   notes).
4. M16.4 Profiling and optimisation (startup, RAM, idle CPU), database integrity checks
   at start and on demand.
5. M16.5 Documentation: user guide, troubleshooting, security guide, release notes.
6. M16.6 Full system test, security audit, final acceptance on the owner's PC, release
   candidate, then `v1.0.0` after approval.

## 6. Ground rules that apply to every milestone

- **Zero-cost:** no paid APIs, services, hosting, certificates or trials. Model and data
  downloads come only from free public sources, and only after the user approves them.
- **Network:** no traffic unless configured and authorized. Loopback traffic to NOVA's own
  workers is not "network" in this sense, but it is still restricted to `127.0.0.1`, uses
  random ports and per-session keys, and is audited.
- **Data:** everything stays under `%LOCALAPPDATA%\NOVA`. Migrations back up first. Tests
  use isolated `NOVA_HOME` folders and never touch real data.
- **Honesty:** AI and non-AI output is labelled. Nothing simulates success. Unfinished
  features show a plain notice.
- **Windows:** Windows 10 compatibility is kept wherever technically feasible. Every
  milestone is also tested explicitly on Windows 11 (gate G13). The security limits of
  running on an unsupported Windows 10 are documented (risk R-R3).
- **AI proposes, NOVA decides:** AI output can only be a typed `ActionRequest` proposal.
  Only the Permission Broker authorizes, and only the Skill Engine executes.
- **Secrets:** stored keys are never reachable by the Brain, Skills, Automation or any
  worker, and are never sent to an AI model.
- **Git:** one branch per milestone, small commits, no merge without the owner's approval,
  nothing on `main`, no history rewrites.
