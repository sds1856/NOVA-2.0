# NOVA 2.0: status and roadmap

Feature inventory: audit of 16 Dec 2026 at `e476873`, with rows updated through M7.
Milestones and roadmap: updated 19 Dec 2026 to the approved M8-M16 numbering. Statuses: **Complete**
(automated tests on Linux and Windows CI), **Partial**, **Not implemented**,
**Blocked**, **Needs real Windows verification** (only a person on a real PC can judge).

## Feature inventory

| Area | Status | Evidence or gap |
|---|---|---|
| Configuration (TOML, environment overrides, secret-looking keys rejected) | Complete | unit tests |
| Logging with secret redaction and rotation | Complete | unit tests, redaction sweeps |
| Secrets: Windows Credential Manager only, degraded mode otherwise | Complete | Windows CI integration test |
| Local SQLite database (WAL, migrations, backups) | Complete | unit tests |
| Connectivity monitor (UNKNOWN by default, zero traffic) | Complete | `test_no_network` |
| Kernel: events, services, supervised tasks, modules, permissions, bounded shutdown | Complete | unit tests, Windows Ctrl+C/Ctrl+Break tests |
| Built-in feature modules | Partial | the module system works; no module is registered yet |
| Desktop window: pages, orb, status panel, tray, saved geometry, 100-200 % scaling | Complete | Windows CI (real Windows platform) |
| Accessibility (names, announcements, roles through UI Automation, contrast) | Complete; needs real Windows verification | UIA tests; Narrator's speech is checked by hand |
| Snapping, several monitors, real display-scale changes, tray | Needs real Windows verification | [windows-manual-checklist.md](windows-manual-checklist.md) |
| Chat page | Complete (M7); needs real Windows verification with a real key | streaming replies through the AI service, writer names, Stop, Retry, saved history; [ADR-0009](adr/0009-chat-integration.md) |
| Settings page | Complete (M7) | reduce motion, tray icon, and the AI services card (keys, order, models, Check key) |
| `privacy.local_only` | Complete (M5) | enforced by the AI router: a cloud provider is never called |
| AI layer (interface, router, fallback, quota, offline responder) | Complete (M5, no providers yet) | [ADR-0007](adr/0007-ai-layer.md); adapters in M6 |
| Free cloud AI providers (Groq, Gemini, OpenRouter) | Complete in the console (M6); needs real Windows verification with real keys | contract and integration tests; live tests opt-in; [ADR-0008](adr/0008-cloud-ai-adapters.md), [ai-providers.md](ai-providers.md) |
| Local AI (optional) | Not implemented | M8 (in progress) |
| Chat history, provider settings, streaming replies | Complete (M7) | schema v3, `[history] keep_days`; runtime, view-model and window tests with scripted providers |
| Voice input and speech output | Not implemented | M9 |
| Memory | Not implemented | M12 |
| Skills and safe PC control | Not implemented | M11 |
| Vision and screen understanding | Not implemented | M10 |
| Installer and Start menu launch | Not implemented | M16; today NOVA runs from source with `uv` |
| User guide, troubleshooting, security guide, release notes | Partial | README and ADRs exist; M16 |

No `TODO` or `FIXME` remains in the code. Every unfinished feature shows a plain notice
("Later milestone", "AI is unavailable"); nothing simulates success.

## Milestone status

Updated 19 Dec 2026. "Windows CI" is a GitHub Actions run on `windows-latest` (Windows
Server, not Windows 10 or 11); "Linux" is the development container. Neither replaces the
manual checks in [windows-manual-checklist.md](windows-manual-checklist.md).

| Milestone | Branch | Status | Evidence |
|---|---|---|---|
| M1 Scaffold, M2 Core services, M3 Kernel | `main` | Complete, merged | earlier pull requests |
| M4 Desktop shell, M5 AI layer, M6 Cloud adapters, M7 Chat integration | `main` (merge commit `065b469`, PR #3) | Complete, approved by the owner, merged 19 Dec 2026 | Windows CI on `065b469`: 1451 passed, 16 skipped; verification script FAIL 0, AUTOMATED PASS 126; the owner's local run and manual checks (M4-M7 report) |
| M8 AI Brain | `m8-ai-brain` | **In progress**: M8.1 done (ADR-0010 to ADR-0014 accepted 19 Dec 2026); M8.2 done (audit log, Permission Broker, action contract); M8.3 done (resource governor); M8.4 done (process supervisor, worker network layers, Model Manager); M8.5 done in code (local AI server, strict local addresses, benchmark tooling; catalogue entries and the benchmark run wait for the owner); M8.6 next | [M8 plan, revision 2](roadmap/M8-IMPLEMENTATION-PLAN.md), approved 19 Dec 2026 |
| M9-M16 | | Not started; each needs its own approval | [M8-M16 master roadmap](roadmap/M8-M16-MASTER-ROADMAP.md) |

No milestone starts automatically after the previous one; nothing is merged into `main`
without the owner's approval.

## Roadmap (M8-M16 numbering)

The owner approved the M8-M16 roadmap (revision 2) on 18 Dec 2026. It replaces the
earlier "Phase 01 ends with M8 hardening and `v0.1.0`; Phase 02 adds local AI, voice,
memory, skills and vision" plan (decision D1 in the master roadmap). ADR numbers are
listed in [adr/INDEX.md](adr/INDEX.md).

| Milestone | Delivers | Exists today |
|---|---|---|
| M8 AI Brain | optional local model (`llama-server` on `127.0.0.1`), Context Manager, Intent Router, Planner (proposals only), BrainService and labels; Permission Broker, Audit Log, Resource Governor, Model Manager, Process Supervisor | AI layer, cloud adapters and chat (M5-M7); permission model with reserved, always-denied permissions (M3) |
| M9 Voice | push-to-talk speech-to-text, speech output, optional wake word, Hindi and English | honest notice, no microphone access |
| M10 Vision | screenshots only on a user action, OCR, window and UI understanding | nothing |
| M11 Skills | typed, permissioned actions run only by the Skill Engine after the broker authorizes | nothing (M8 planner proposes only) |
| M12 Memory | long-term, searchable, correctable memory with sources and consent | saved, deletable chat history (M7) |
| M13 Automation | approved, resumable workflows and schedules | nothing |
| M14 Security | independent review, threat model, adversarial and fuzz suites, backup and restore | secret store, redaction, no-network default, architecture rules (M2-M7) |
| M15 Integration | one command flow across text, voice, vision, skills, memory and automation | |
| M16 Release | installer and uninstaller, frozen app, guides, `v1.0.0` after approval | `uv sync`; wheel built in CI |

## Decisions that need the owner's approval

1. (Done 19 Dec 2026: the owner accepted ADR-0010 to ADR-0014 in M8.1.)
2. The default local model, after the M8.5 benchmark on the owner's PC.
3. Each model or binary download, approved separately with its licence and hash.
4. How long chat history is kept: M7 keeps it until the user deletes it, with
   `[history] keep_days` as an option.
5. Installer format: M16.
