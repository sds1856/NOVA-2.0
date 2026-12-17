# NOVA 2.0: status and roadmap

Audit of 16 Dec 2026, at commit `e476873` (`m4-desktop-shell`). Statuses: **Complete**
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
| Local AI (optional) | Not implemented | Phase 02 |
| Chat history, provider settings, streaming replies | Complete (M7) | schema v3, `[history] keep_days`; runtime, view-model and window tests with scripted providers |
| Voice input and speech output | Not implemented | Phase 02 |
| Memory | Not implemented | Phase 02 |
| Skills and safe PC control | Not implemented | Phase 02 |
| Vision and screen understanding | Not implemented | Phase 02 |
| Installer and Start menu launch | Not implemented | M8; today NOVA runs from source with `uv` |
| User guide, troubleshooting, security guide, release notes | Partial | README and ADRs exist; M8 |

No `TODO` or `FIXME` remains in the code. Every unfinished feature shows a plain notice
("Later milestone", "AI is unavailable"); nothing simulates success.

## Milestone status

Updated 16 Dec 2026. "Windows CI" is a GitHub Actions run on `windows-latest`; "Linux"
is the development container. Neither replaces the manual checks in
[windows-manual-checklist.md](windows-manual-checklist.md).

| Milestone | Branch | Status | Evidence |
|---|---|---|---|
| M1 Scaffold, M2 Core services, M3 Kernel | `main` | Complete, merged | earlier pull requests |
| M4 Desktop shell | `m4-desktop-shell` (head `e476873`) | Complete, **not merged** (awaits approval) | Windows CI run 49597900240: 1172 passed, 10 skipped |
| M5.1 AI contracts, ADR-0007, this roadmap | `m5-ai-layer` | Complete | `41fe210` |
| M5.2 Router: fallback chain, circuit breaker | `m5-ai-layer` | Complete | `6eb963d` |
| M5.3 Quota tracker, schema v2, tzdata | `m5-ai-layer` | Complete | `60a1272`, Windows CI run 49808703133: success (covers M5.1-M5.3) |
| M5.4 Offline Responder | `m5-ai-layer` | Complete | `a662cd5` |
| M5.5 AI service wired into NOVA | `m5-ai-layer` | Complete | `b6d6812`, Windows CI run 49813088212: success, 1292 passed, 10 skipped; `nova --diagnose` all OK with the `ai` entry |
| M6 Cloud provider adapters | `m6-cloud-adapters` | Implemented; see the M6 report | `bfe6b35` M6.1, `b636101` M6.2, M6.3 docs and live tests |
| M7 Chat, history, provider settings | `m7-chat-integration` | Implemented, **not merged**; see the M7 report | `e8b427b` M7.1, `0e2cedc` M7.2, `2687c74` M7.3, `8bf549d` M7.4, `a3ab3c2`/`45a0998` M7.5, M7.6 docs |
| M4-M7 Windows verification | `m7-chat-integration` | Script ready (`scripts/verify-m4-m7.ps1`); awaits the owner's run on a real PC | its own Windows CI workflow runs the same script |
| M8 Hardening, installer, docs, `v0.1.0` | | Not started (needs the installer decision) | |

`m5-ai-layer` starts at `e476873`, the head of `m4-desktop-shell`; nothing is merged
into `main` without the owner's approval.

## Roadmap

Phase 01 ends with `v0.1.0`: M5 AI layer, M6 cloud adapters, M7 chat and settings, M8
hardening and release. Phase 02 adds local AI, voice, memory, skills and vision.

| Area | Exists | Remains | When |
|---|---|---|---|
| 1. Desktop application and UI | window, pages, tray, accessibility, chat wired to the AI, AI services card, history (M7) | a full history page with search | M8, Phase 02 |
| 2. AI brain and providers | interface, router, circuit breaker, quota, offline responder, AI service (M5) | | done in M5 |
| | | one OpenAI-compatible adapter for the free tiers of Groq, Gemini and OpenRouter; keys in Credential Manager | M6 |
| 3. Local AI | interface slot (M5) | optional local provider (Ollama or llama.cpp on this PC only), never required | Phase 02 |
| 4. Voice | honest notice, no microphone access | offline speech-to-text, speech output, push-to-talk only | Phase 02 |
| 5. Memory and history | saved, deletable chat history; `keep_days` (M7) | user-visible, deletable memory | Phase 02 |
| 6. Skills and PC control | permission model (reserved, denied) | allow-listed actions, a confirmation for every action | Phase 02 |
| 7. Vision | nothing | screen capture only on an explicit user action | Phase 02 |
| 8. Security and privacy | secret store, redaction, no-network default, architecture rules | AI keys flow, `local_only`, per-provider privacy notes, security guide | M5-M8 |
| 9. Settings and configuration | config file, preferences, `[ai]` and key commands (M6), AI services card (M7) | | done in M7 |
| 10. Performance and reliability | bounded shutdown, idle CPU under 2 % | streaming without blocking the window, provider timeouts | M6-M8 |
| 11. Installation and packaging | `uv sync`, wheel built in CI | installer or launcher, Start menu entry, uninstall | M8 |
| 12. Documentation and release | README, ADRs, checklist | user guide, troubleshooting, security guide, release notes, final report | M8 |

## Decisions that need the owner's approval

1. How long chat history is kept: M7 keeps it until the user deletes it, with `[history] keep_days` as an option. Changing the default is the owner's call.
2. Installer format (a launcher over `uv`, or a frozen `.exe`): before M8.
3. Local AI runtime: Phase 02.
4. Privacy rules for the microphone, screen capture and PC control: Phase 02.
5. Merging M4 into `main`; M5 builds on `m4-desktop-shell`.
