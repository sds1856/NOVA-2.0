# NOVA 2.0: M8-M16 Risk Register

Status: **PLANNING ONLY.** Revision 2 applies the owner's review (adds R-S12 to R-S14 and
R-R5; updates R-H1, R-L1, R-L2 and R-R3). Likelihood (L) and impact (I) are rated H (high), M (medium)
or L (low). Each milestone report updates this register: closed risks keep their row
and say how they were closed.

## Hardware and performance (R-H)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-H1 | Local LLMs are too slow on the i7-6700 for comfortable chat (long first-token delays with bigger contexts) | H | H | No default fixed in advance: Qwen3-1.7B and Qwen3-4B are benchmarked on the target PC first (RAM, CPU, first-token latency, generation speed). The 4B model is **not mandatory**; the 1.7B model stays a practical fallback. Tight context budgets, streaming, summarising old turns. All figures are provisional until measured. The cloud free tier remains opt-in. | M8 |
| R-H2 | Always-on features (wake word, VAD) break the idle-CPU budget and battery-like behaviour | M | M | Off by default; published per-feature budget; pressure (F3) pauses them; CPU tests per feature | M9 |
| R-H3 | Hindi speech recognition is poor with CPU-sized models | H | M | Fixed language setting; `small` model for Hindi; Vosk fallback; report the measured WER honestly; no promise of fluent Hindi | M9 |
| R-H4 | Image understanding (VLM) takes tens of seconds per image | H | L | UIA tree and OCR first; the VLM is an optional "slow" feature with a progress indicator | M10 |
| R-H5 | Latency stacks up in the voice-to-action pipeline (STT, then LLM, then TTS) | M | M | Stream at every stage; deterministic intents skip the LLM; speak the first sentence early; measure per stage in M15 | M15 |
| R-H6 | RAM pressure when an LLM, STT, OCR and embeddings are all loaded | M | M | Inference slots; idle unload; the RAM budget is checked before loading; one large model at a time | M8, M15 |
| R-H7 | Background inference makes the desktop feel slow | M | M | 4 threads (physical cores) at most; below-normal process priority for workers; Job Object CPU rate control | M8 |

## Licensing (R-L)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-L1 | The maintained Piper engine and espeak-ng are GPL-3.0; a separate executable does **not** by itself remove GPL obligations (licence text, source or offer, notices) | H (fact) | M | Windows SAPI/OneCore is the default TTS; Piper is **not bundled or offered** until its engine, voice and distribution licences are reviewed and approved (ADR-0012) | M9 |
| R-L2 | openWakeWord's pre-trained models are CC BY-NC-SA 4.0 (non-commercial) | H (fact) | M | Opt-in for the owner's personal use only; never in a distributable build without explicit licence approval (ADR-0012); alternatively a custom model trained from data with a clear licence | M9 |
| R-L3 | Model licences differ by size or version (for example Qwen2.5-3B uses the non-commercial "qwen-research" licence) | M | M | Catalogue with a per-model licence, reviewed at addition; the licence is shown before download; non-open models only with a warning | M8 |
| R-L4 | No LICENSE file for NOVA itself; the repository is public | H (fact) | M | Owner chooses a licence (decision D3) before any binary release (M16 at the latest) | M16 |
| R-L5 | A dependency changes its licence in a later version | L | M | Pinned versions (`uv.lock`); licence check in CI (M14) | M14 |

## Privacy (R-P)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-P1 | A feature contacts the network without authorization (update check, model fetch, a library phoning home) | M | H | No automatic network use; network audit hook in tests (exists in the M7 probe) extended to workers; Ollama's own updater documented as outside NOVA's control | All |
| R-P2 | Model downloads reveal usage to the hosting site | M | L | Downloads only on explicit approval; the host is shown; no identifiers sent; downloads can also be done manually by the user | M8 |
| R-P3 | Screenshots or OCR capture sensitive content (passwords, banking) | M | H | Explicit capture only; deny list; password fields blurred; images never stored by default; no OCR text in logs | M10 |
| R-P4 | Memory stores private facts the user did not intend to keep | M | H | Approval for sensitive categories; everything visible and deletable; expiry; "forget everything"; export for review | M12 |
| R-P5 | Context sent to a cloud model includes screen or memory content | M | H | Privacy labels on context pieces; cloud models get only what the user allows per kind; `local_only` blocks the cloud entirely | M8, M15 |
| R-P6 | Audio recordings persist on disk | L | H | Recordings are in memory only by default; "keep recordings" off by default and visible | M9 |

## Security (R-S)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-S1 | Arbitrary command execution through model output | M | H | No shell anywhere; typed actions with schemas; allow-listed apps; architecture rule (`shell=True`, `os.system` and `cmd`/PowerShell strings banned); fuzz tests | M8, M11 |
| R-S2 | Prompt injection through OCR text, files, web pages, clipboard or imported memories | H | H | F8 untrusted wrapper; never in system prompts; actions derived from untrusted text need approval; adversarial suite (M14) | M8-M14 |
| R-S3 | Destructive file operations (delete, overwrite, mass moves) | M | H | Recycle Bin; overwrite confirmation; scope roots; per-action approval for DESTRUCTIVE; dry-run preview; undo | M11 |
| R-S4 | Keyboard and mouse injection acts in the wrong window or is abused | M | H | Per-action confirmation; target window re-verified just before injecting; Esc abort; indicator; no standing grants for input | M11 |
| R-S5 | Declarative skills are mistaken for a sandbox; pressure to allow code plugins | M | H | Code plugins stay out of scope (ADR-0005 position kept); a declarative schema with no expressions beyond templates; real isolation (AppContainer) would need a new ADR | M11 |
| R-S6 | An unattended automation performs sensitive actions | M | H | Approval checkpoints can't be bypassed when unattended; runs only while NOVA is running; limits; audit | M13 |
| R-S7 | Loopback services (`llama-server`) are reachable by other local programs | M | M | Bind `127.0.0.1`, random port, per-session random API key, Job Object lifetime; documented that the same Windows user's malware is out of scope | M8 |
| R-S8 | The consent database is edited by another local program | L | M | HMAC with the key in Credential Manager; tampered grants ignored and reported | M8 |
| R-S9 | Supply chain: a malicious package or binary | L | H | `uv.lock` hashes; binaries pinned by SHA-256 in the catalogue; pip-audit in CI; minimal dependencies | M8, M14 |
| R-S10 | In-process permission checks are mistaken for a security boundary | M | M | Kept documented (ADR-0005 and an existing test); real isolation for skills via the skill host process; limits stated honestly | M11, M14 |
| R-S11 | Secrets leak through new paths (worker logs, crash dumps, diagnostics bundle) | M | H | Workers inherit redaction; the existing key-scan and redaction sweeps are extended to the new files; no crash dumps with memory contents | All |
| R-S12 | Windows Job Objects give no network isolation, so a worker binary (`llama-server`, STT, OCR, ...) could connect out | M | H | ADR-0011: L1 no network paths and fixed command lines; L2 Python audit hook; L3 connection monitor that kills the worker and audits; L4 optional firewall block rules (admin, OS-level); L5 AppContainer spike. **Residual:** without L4/L5 there is no OS-level prevention, and L3 is sampling. Documented in Settings and the security guide. | M8, M14 |
| R-S13 | A stored API key reaches an AI model (prompt, context, memory, plan) | L | H | ADR-0010: secrets are never grantable; subsystems and workers cannot import the secret store (architecture tests); the Context Manager drops key-shaped text; the existing chat key refusal (M7) is kept | M8 |
| R-S14 | A permission is granted by something other than the user (config, environment, database edit, AI or untrusted text) | M | H | ADR-0010: denied by default; grants only from NOVA's own UI with an explicit action; HMAC-checked grant rows; negative tests for every non-UI source; audit before use | M8 |

## Quality and delivery (R-Q)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-Q1 | Scope too large for one developer; milestones drag on | H | M | Small sub-milestones each with a report; optional features clearly marked; owner can descope at each approval | All |
| R-Q2 | Wrong or contradictory memories degrade answers | M | M | Contradiction detection; sources shown; easy correction; confidence threshold for automatic saves | M12 |
| R-Q3 | Workflow recovery after a crash repeats or loses steps | M | H | Durable step states; idempotency markers; resume tests with TerminateProcess | M13 |
| R-Q4 | Subsystems interact badly (deadlocks, event storms, competing for slots) | M | M | Bounded queues (exists); slots (F3); fault-injection tests; one correlation id | M15 |
| R-Q5 | Model output is non-deterministic, so tests are flaky | H | M | CI uses scripted fake servers only; real-model tests are opt-in benchmarks with tolerances, never gates in CI | M8+ |
| R-Q6 | Windows-only features can't be tested in the Linux container | H (fact) | M | Windows CI for every push; verification scripts on the owner's PC; results kept separate | All |
| R-Q7 | Migration bugs damage the user's database | L | H | Backup before migrating (exists); realistic copies in tests; downgrade refused (exists); restore tested in M14 | M8-M13 |

## Release (R-R)

| ID | Risk | L | I | Mitigation | Milestone |
|---|---|---|---|---|---|
| R-R1 | Antivirus flags the frozen Python app or its workers | M | M | Try both PyInstaller and Nuitka; one-folder builds (no self-extracting); report false positives to vendors; publish SHA-256 | M16 |
| R-R2 | Unsigned installer triggers SmartScreen warnings (a certificate costs money) | H (fact) | L | Documented in the user guide; checksums; no paid certificate (zero-cost policy) | M16 |
| R-R3 | Windows 10 is out of support (Microsoft support ended 14 Oct 2025; consumer ESU ended Oct 2026), so the target OS may not receive security fixes | H | M | NOVA's own defences don't rely on OS updates, but they **cannot make an unsupported OS safe**: kernel, network-stack and browser vulnerabilities stay unpatched. This limitation is documented in the security guide and shown in `--diagnose`. Windows 10 compatibility is kept where feasible; recommend that the owner plans an OS upgrade or replacement hardware. | M8, M14, M16 |
| R-R4 | Windows APIs differ between Windows 10 and 11 (OCR languages, voices, capture) | M | M | Detect at runtime; degrade with a message; manual checks on Windows 10 (owner) plus Windows 11 runs (gate G13, R-R5) | M9, M10 |
| R-R5 | No suitable Windows 11 test machine: the i7-6700 is not on Microsoft's supported-CPU list for Windows 11, and a Windows 11 VM on it may be blocked; GitHub's `windows-latest` is Windows Server, not Windows 11 | M | M | Try a free Windows 11 evaluation VM in Hyper-V; otherwise use another PC when available. Windows 11 results are reported as NOT VERIFIED (never as passed) until real Windows 11 runs exist. | M8+ |

## Top risks to watch (summary)

1. **R-H1:** local model speed. Decides how useful M8 feels; measure early.
2. **R-S12, R-S13, R-S14:** worker network enforcement, secrets reaching AI, and
   permissions granted by anything but the user. Designed into M8 (ADR-0010, ADR-0011).
3. **R-S2:** prompt injection. Shapes M8 (F8), M10, M11 and M14.
4. **R-S1, R-S3, R-S4:** safe execution. The heart of M11.
5. **R-L1, R-L2, R-L4:** licences. They need the owner's decision before M9 and M16.
6. **R-Q1:** scope. Approvals at each sub-milestone keep it controllable.
