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
| Chat page | Partial | user interface only; no AI; the conversation is kept in memory only |
| Settings page | Partial | reduce motion and tray icon; no AI provider settings |
| `privacy.local_only` | Complete (M5) | enforced by the AI router: a cloud provider is never called |
| AI layer (interface, router, fallback, quota, offline responder) | Complete (M5, no providers yet) | [ADR-0007](adr/0007-ai-layer.md); adapters in M6 |
| Free cloud AI providers | Not implemented | M6 |
| Local AI (optional) | Not implemented | Phase 02 |
| Chat history, provider settings, streaming replies | Not implemented | M7 |
| Voice input and speech output | Not implemented | Phase 02 |
| Memory | Not implemented | Phase 02 |
| Skills and safe PC control | Not implemented | Phase 02 |
| Vision and screen understanding | Not implemented | Phase 02 |
| Installer and Start menu launch | Not implemented | M8; today NOVA runs from source with `uv` |
| User guide, troubleshooting, security guide, release notes | Partial | README and ADRs exist; M8 |

No `TODO` or `FIXME` remains in the code. Every unfinished feature shows a plain notice
("arrives in M5", "Later milestone"); nothing simulates success.

## Roadmap

Phase 01 ends with `v0.1.0`: M5 AI layer, M6 cloud adapters, M7 chat and settings, M8
hardening and release. Phase 02 adds local AI, voice, memory, skills and vision.

| Area | Exists | Remains | When |
|---|---|---|---|
| 1. Desktop application and UI | window, pages, tray, accessibility | chat wired to the AI, provider settings, history view | M7 |
| 2. AI brain and providers | empty `nova.ai` package | interface, router, circuit breaker, quota, offline responder | M5 |
| | | one OpenAI-compatible adapter for the free tiers of Groq, Gemini and OpenRouter; keys in Credential Manager | M6 |
| 3. Local AI | interface slot (M5) | optional local provider (Ollama or llama.cpp on this PC only), never required | Phase 02 |
| 4. Voice | honest notice, no microphone access | offline speech-to-text, speech output, push-to-talk only | Phase 02 |
| 5. Memory and history | in-memory conversation | saved chat history (retention to be decided), then user-visible, deletable memory | M7, Phase 02 |
| 6. Skills and PC control | permission model (reserved, denied) | allow-listed actions, a confirmation for every action | Phase 02 |
| 7. Vision | nothing | screen capture only on an explicit user action | Phase 02 |
| 8. Security and privacy | secret store, redaction, no-network default, architecture rules | AI keys flow, `local_only`, per-provider privacy notes, security guide | M5-M8 |
| 9. Settings and configuration | config file, two preferences | `[ai]` section, providers page (add key, test, reorder) | M5, M7 |
| 10. Performance and reliability | bounded shutdown, idle CPU under 2 % | streaming without blocking the window, provider timeouts | M6-M8 |
| 11. Installation and packaging | `uv sync`, wheel built in CI | installer or launcher, Start menu entry, uninstall | M8 |
| 12. Documentation and release | README, ADRs, checklist | user guide, troubleshooting, security guide, release notes, final report | M8 |

## Decisions that need the owner's approval

1. How long chat history is kept (forever, a number of days, or not at all): before M7.
2. Installer format (a launcher over `uv`, or a frozen `.exe`): before M8.
3. Local AI runtime: Phase 02.
4. Privacy rules for the microphone, screen capture and PC control: Phase 02.
5. Merging M4 into `main`; M5 builds on `m4-desktop-shell`.
