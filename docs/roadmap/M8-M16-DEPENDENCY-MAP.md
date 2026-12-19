# NOVA 2.0: M8-M16 Dependency Map

Status: **PLANNING ONLY.** F1-F8 are the shared foundations defined in
[M8-M16-ARCHITECTURE.md](M8-M16-ARCHITECTURE.md), section 3. Revision 2 applies the
owner's review. An arrow means "needs"; it does **not** mean "starts automatically". Every
milestone starts only after the owner explicitly approves it.

## 1. Milestone dependency graph

```mermaid
graph TD
    M17["M1-M7 (exists; PR #3 open)"] --> M8
    M8["M8 AI Brain + Foundations F1-F8"] --> M9["M9 Voice"]
    M8 --> M10["M10 Vision"]
    M8 --> M11["M11 Skills"]
    M8 --> M12["M12 Memory"]
    M10 -. "optional: UI targeting" .-> M11
    M11 --> M13["M13 Automation"]
    M12 -. "optional: memory-aware plans" .-> M13
    M9 --> M14["M14 Security audit + hardening"]
    M10 --> M14
    M11 --> M14
    M12 --> M14
    M13 --> M14
    M14 --> M15["M15 Integration"]
    M15 --> M16["M16 Release"]
```

Hard dependencies are solid lines; optional ones are dotted.

- **M8 comes first, with no exceptions.** It delivers the foundations every later
  milestone uses. Building any of them inside M9-M13 would create duplicates.
- **M9, M10 and M12 are independent of each other.** With one developer they run in
  sequence, in the directive's order. **Option:** move M12 before M9 to reach
  "remembers you" sooner with lower hardware risk (owner's call).
- **M11 before M13:** automation runs skills, so without skills it has nothing to automate.
- **M14 after M13:** it audits the complete attack surface. Security *controls* are not
  postponed (F1, F2, F5, F6 and F8 land in M8). Each milestone also has its own security
  tests (see the acceptance criteria).
- **M15 then M16:** integration, then release.

## 2. Shared services: built once, used everywhere

| Service | Built in | Used by | Notes |
|---|---|---|---|
| F1 Permission Broker (ADR-0010: denied by default; secrets never grantable) | M8.2 | M9 (microphone), M10 (screen), M11 (filesystem, pc_control, clipboard), M12 (sensitive memory), M13 (approvals), M14 (review), M15 | Supersedes ADR-0005's reserved table (decision D2) |
| F2 Audit Log | M8.2 | every action, consent decision, download and workflow run | Hash chain, verified by `--diagnose` |
| F3 Resource Governor | M8.3 | M8 (LLM), M9 (STT, wake), M10 (OCR, VLM), M12 (embeddings), M13 (run limits), M16 (profiling) | psutil |
| F4 Model Manager | M8.4 | LLM (M8), STT/VAD/TTS/wake (M9), OCR/VLM (M10), embeddings (M12) | One catalogue, one approval dialog, one download path |
| F5 Process Supervisor | M8.4 | llama-server (M8), STT/TTS/wake (M9), OCR (M10), skill host (M11) | Job Objects for lifetime and resources (not network); network layers L1-L3, optional L4, L5 spike (ADR-0011); the only place that may start a process |
| F6 Action contract | M8.2 | Planner (M8), Skill Engine (M11), workflows (M13), voice/vision-to-action (M15) | Typed and risk-levelled |
| F7 Activity indicators | M8.9 (contract), M9 (first real use) | M9, M10, M11 (input), M13 (runs), M8 (downloads) | Driven by real state only |
| F8 Untrusted text | M8.6 | M10 (OCR, UIA), M11 (file contents, clipboard), M12 (imports), M14 (injection tests) | Never logged, never in system prompts |
| Context Manager | M8.6 | M9, M10, M12, M15 | Token budgets per model |
| BrainService | M8.9 | chat (exists), voice (M9), automation (M13), integration (M15) | Wraps the existing `AIService` |
| ONNX Runtime | M9.3 (first) | VAD (M9), wake word (M9), OCR (M10, RapidOCR option), embeddings (M12) | One runtime for small models |
| `nova.platform` Windows adapters | M8.4 (Job Objects) | audio (M9), UIA/Win32/capture/OCR (M10), shell and input (M11), Hello (M14) | One package; ctypes stays out of everywhere else |

## 3. What each milestone needs from the existing code

| Milestone | Uses (exists) | Changes to existing code (each needs a reviewed ADR) |
|---|---|---|
| M8 | `AIProvider`, `AIRouter`, `ChatCompletionsProvider`, `AIService`, `ChatEngine`, `QuotaTracker`, `Storage`, `HealthReport`, `TaskSupervisor` | `ChatEngine` context limits delegate to the Context Manager; `ReplyPart` gains `ai_kind`/model; permission table (D2); architecture rule `test_no_paid_or_local_llm_dependencies` narrowed so the local runtime is allowed only through F4/F5 (D5); `chat_messages` gains columns (v4) |
| M9 | F1, F3, F4, F5, F7, BrainService, UI contracts | Capability ban narrowed for `sounddevice` to `nova.platform.audio`; the microphone button stops being a "later milestone" notice |
| M10 | F1, F3, F4, F5, F7, F8, `ui/platform` | Capability ban narrowed (capture in `ui/platform/capture.py` only; `win32gui`/UIA in `nova.platform` only); `Capabilities.vision` used |
| M11 | F1, F2, F5, F6, F8; M10 window inventory | Module import rules untouched (skills are not kernel modules); new rule "only the Skill Engine executes actions"; `pc_control`/`filesystem` become consent-gated |
| M12 | Context Manager, F4, ONNX Runtime, `Storage`, migrations | New tables only; `[history]` is untouched (chat history and memory are separate) |
| M13 | Skill Engine, F1, F2, F3, `TaskSupervisor`, Planner | None to core; the scheduler uses the supervisor |
| M14 | everything | Hardening changes from the audit (each is its own reviewed commit) |
| M15 | everything | `ChatRuntime` and voice/vision entry points converge on one command pipeline |
| M16 | everything | Packaging; `pyproject` version; entry points for frozen workers |

## 4. Order inside M8 (critical path)

```
ADRs (M8.1) -> Audit + Broker + Actions (M8.2) -> Resource Governor (M8.3)
           -> Process Supervisor + Model Manager + network layers (M8.4)
           -> llama-server provider + benchmark of Qwen3-1.7B and Qwen3-4B (M8.5)
           -> owner confirms defaults and provisional targets
           -> Context Manager (M8.6) -> Intent Router (M8.7) -> Planner (M8.8)
           -> BrainService + Models page + labels (M8.9) -> benchmark, verify, docs (M8.10)
```

M8.2 and M8.3 can be reviewed independently. M8.5 cannot start before M8.4 (it needs
a supervised, verified binary).

## 5. External prerequisites (none paid)

| Need | When | How (free) | Network? |
|---|---|---|---|
| llama.cpp `llama-server` Windows CPU build | M8.4 | Official GitHub release archive (MIT), SHA-256 pinned in the catalogue | Once, after the user approves |
| GGUF models for the benchmark: Qwen3-1.7B and Qwen3-4B (Q4_K_M) | M8.5 | Hugging Face; the licence of the **exact** files verified and recorded first (ADR-0012), and shown before download | Once, after the user approves |
| STT model (faster-whisper `base`/`small`, or whisper.cpp ggml) | M9.4 | Hugging Face / GitHub (MIT weights) | Once, after the user approves |
| Silero VAD ONNX | M9.3 | GitHub (MIT); small enough to ship in the repository | No (bundled) |
| Hindi voice for Windows TTS | M9.5 | Windows Settings > Time & Language > Speech (built into Windows) | The user installs it through Windows |
| OCR language data | M10.4 | Windows OCR language packs (built in), or RapidOCR models (Apache-2.0) | Windows, or once after approval |
| Embedding model | M12.3 | Hugging Face (MIT/Apache), ONNX | Once, after the user approves |
| Windows 11 test machine | from M8 (gate G13) | Free: a Windows 11 Enterprise evaluation image in Hyper-V (included in Windows 10 Pro), or a free Windows 11 virtual machine from Microsoft where offered; GitHub's `windows-latest` runner is Windows **Server**, not Windows 11 client | Download once, by the owner |
| Inno Setup | M16.1 | Free tool, used only on the build machine / CI | CI only |

CI never downloads large models. Tests use scripted fakes, and real-runtime tests are
opt-in on the owner's PC.
