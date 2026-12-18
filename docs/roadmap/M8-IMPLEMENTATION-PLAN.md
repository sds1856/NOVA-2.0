# M8 AI Brain: Detailed Implementation Plan

Status: **PLAN FOR APPROVAL. No code has been written; M8 has not started.**
Prepared 18 Dec 2026 on `m8-m16-planning`, following the approved roadmap (revision 2,
`0595d25`) and inspecting `m7-chat-integration` at `560c380`. Implementation starts only
after the owner approves this plan.

References: [master roadmap](M8-M16-MASTER-ROADMAP.md) (M8 section and the security table),
[architecture](M8-M16-ARCHITECTURE.md) (F1-F8, 4.1),
[acceptance criteria](M8-M16-ACCEPTANCE-CRITERIA.md) (G1-G18, M8),
[ADR-0010](../adr/0010-consent-gated-permissions.md),
[ADR-0011](../adr/0011-worker-network-restrictions.md),
[ADR-0012](../adr/0012-third-party-licensing.md).

## 1. Goal and scope

**Goal:** a unified AI Brain over local and cloud models, built on the existing M5-M7
AI layer, together with the shared security and resource foundations that every later
milestone uses.

| In scope (M8) | Out of scope (later milestones) |
|---|---|
| F1 Permission Broker (no sensitive capability uses it yet, apart from `network.host` for downloads), F2 Audit Log, F3 Resource Governor, F4 Model Manager, F5 Process Supervisor with ADR-0011 L1-L3 (L4 optional, L5 spike), F6 Action contract, F7 indicator contract (downloads, model running), F8 untrusted text | Microphone, screen, skills, memory and automation (M9-M13) |
| Local LLM through a supervised `llama-server` child process (loopback only) | Executing any action (M11). M8's planner only **proposes**. |
| Benchmark of Qwen3-1.7B and Qwen3-4B on the owner's PC before any default is chosen | Choosing a default model without the owner seeing the benchmark |
| Context Manager (token budgets, key scan), Intent Router, Planner (proposals), BrainService, honest labels | Sending intent classification to a cloud model (intent is local only, or rules only) |
| Settings cards: Local AI (models), Permissions, Activity log; header indicators | New sidebar pages (the Memory and Skills placeholders stay as they are) |

## 2. What the inspection found (constraints and conflicts in the M7 code)

| # | Finding (file) | Consequence for M8 |
|---|---|---|
| C1 | `Endpoint.__post_init__` accepts **only `https://`** URLs, and the provider's `kind` is hardcoded to `ProviderKind.CLOUD` (`ai/providers/chat_completions.py`, lines 87 and 107) | Generalise the adapter. A `kind` parameter; for `LOCAL`, the base URL must be `http://127.0.0.1:<port>` exactly (a literal loopback address, no host names, no other addresses). Cloud keeps https-only. Tests for both. |
| C2 | Keys: `RevealableKey.reveal_for_request()`; `REVEAL_APPROVED_PREFIXES = ("nova.ai.providers.",)` (`core/secret_store.py`, line 58) | The local server's per-session key is a **generated, in-memory** value that implements `RevealableKey`. It lives under `nova.ai.providers.local` (an approved prefix) and is never stored. The approved-prefix list is **not widened**. |
| C3 | ADR-0010 needs an HMAC key in Credential Manager for consent grants, but the secret store reveals values only to AI providers | Add `SecretStore.sign(name, data) -> bytes`: the store computes the HMAC itself and **never returns the key**. `nova.core.consent` calls only `sign`/`verify`. Tests prove the key is never returned. Degraded mode (no Credential Manager, for example on Linux CI): grants are **not persisted**; only "once" and "this session" are offered, in memory, and the UI says why. |
| C4 | `ChatEngine` uses fixed limits of `MAX_CONTEXT_MESSAGES = 20` and `MAX_CONTEXT_CHARS = 24_000` (`ai/chat.py`, lines 44-45) | Replace them with Context Manager budgets per model, with a conservative estimate of about 3 characters per token and a safety margin; the local server's `/tokenize` is used when it is available. Existing context tests stay and are re-pointed. |
| C5 | `ReplyPart` holds only `provider_id` (`ai/service.py`, line 32); `writer_name()` resolves names through the cloud presets (`runtime/chat_runtime.py`, line 181) | Add `ai_kind` (`local`/`cloud`) and `model` to `ReplyPart` and to history. Labels: "Local AI · `<model>`", "Cloud AI · `<service>`", "NOVA (not AI)". |
| C6 | `chat_messages` has no model or kind columns (schema v3 in `core/migrations.py`) | Schema **v4** adds `ai_kind` and `model` (nullable; old rows stay valid) plus the new tables (section 5). |
| C7 | `test_no_paid_or_local_llm_dependencies` forbids `ollama`, `llama-cpp` and `llama_cpp` in `pyproject.toml` | **No change needed.** `llama-server` is a pinned binary from the catalogue, not a Python package. The rule stays exactly as it is. |
| C8 | The architecture tests allow `ctypes` only under `ui/platform`; `subprocess` and `socket` are restricted | A new package `nova.platform` (Job Objects, process start, connection listing). **Narrow** rules: `ctypes` allowed in `ui/platform` and `nova/platform` only; `subprocess` only in `nova/platform/processes.py`; no `shell=True` anywhere. |
| C9 | Kernel modules can't use sensitive permissions (ADR-0005); `BUILTIN_MODULES` is empty | Unchanged. The broker serves subsystem services, not modules. |
| C10 | Sidebar pages are Chat, Memory (placeholder), Skills (placeholder) and Settings (`ui/viewmodels/layout.py`) | M8 adds **Settings cards** (Local AI, Permissions, Activity log) instead of new pages, so there is no layout or shortcut churn. |
| C11 | `privacy.local_only` blocks cloud providers in the router | It fits as is: a local model is allowed under `local_only`. Tests are extended. |
| C12 | The config loader rejects secret-looking keys | Also reject `consent`, `grant` and `permissions` keys in **every** section (ADR-0010), with tests. |

## 3. Base branch

M8 builds on M7. PR #3 (M4-M7 into `main`) is open, so there are two options:

- **(a, recommended)** The owner merges PR #3 first, and `m8-ai-brain` is created from `main`.
- **(b)** `m8-ai-brain` is created from `m7-chat-integration` at `560c380`. Its future PR
  then contains M4-M7 as well, until PR #3 is merged.

The owner decides. I will not merge anything.

## 4. Sub-steps

Each sub-step is one or a few small commits, with Linux checks before each commit and
Windows CI after each push. Each one ends with a short report; the owner may stop or
descope after any of them. Sizes: S (about 1-3 days), M (about 3-6 days).

### M8.1 ADRs (S)
- The owner accepts or amends ADR-0010, ADR-0011 and ADR-0012 (status: Proposed, then
  Accepted).
- New ADR-0013 (AI Brain: BrainService, labels, intent and planner contracts, model
  selection) and ADR-0014 (Model Manager: catalogue format, download flow, pinned
  binaries).
- Update `docs/roadmap.md` to the new numbering.
- **Files:** `docs/adr/0010`-`0014`, `docs/roadmap.md`.

### M8.2 Audit Log, Permission Broker, Action contract (M)
- **Files:**
  - `core/audit.py`: an append-only writer with a hash chain, `verify()`, retention and
    export;
  - `core/consent.py`: `ConsentRequest`, `Grant`, `PermissionBroker` (denied by default,
    scopes, durations, revocation, HMAC via C3, a prompt bridge interface with no Qt);
  - `core/actions.py`: `ActionRequest`, `RiskLevel`, `Origin`, `ActionResult`, schema
    validation, and an action **registry with no executors**;
  - `core/untrusted.py`: the F8 wrapper;
  - `core/secret_store.py`: `sign`/`verify` that keep the key inside the store;
  - `core/migrations.py`: schema v4 (section 5);
  - `core/config.py`: `[audit]` settings and the rejected keys (C12).
- **Tests:**
  - denied by default;
  - every non-UI source fails to grant: config, environment, command line, a database row
    with a bad or missing HMAC, and text claiming approval;
  - revocation takes effect at once;
  - every decision is audited before use;
  - the hash chain detects edits and deletes;
  - the degraded mode offers no persistence;
  - migration v3 to v4 on a realistic copy, with backup and rollback.
- **Architecture rules:**
  - only `core/consent.py` calls `secret_store.sign`/`verify`;
  - `nova.brain` may not import the secret store.

### M8.3 Resource Governor (S)
- **Files:** `platform/resources.py` (psutil sampling only while workers are active,
  inference slots, pressure state), `[resources]` config, a status panel row.
- **New dependency:** `psutil` (BSD-3-Clause; Windows wheels). This is the only new
  Python dependency in M8.
- **Tests:** slot queueing and refusal, pressure thresholds with a fake sampler, no
  sampling when idle (keeps the 2 % idle-CPU gate).

### M8.4 Process Supervisor, network layers, Model Manager (M)
- **Process Supervisor:** `platform/processes.py`. It is the only `subprocess` user:
  - Job Object with KILL_ON_JOB_CLOSE, a memory limit and CPU rate where supported;
  - hidden window, below-normal priority, a fixed argument builder;
  - a SHA-256 check of the binary before every start;
  - heartbeats, a restart budget and bounded shutdown.
- **Network enforcement (ADR-0011):** `platform/netguard.py`.
  - L1: the argument builder refuses URL and download options (`-hf`, `--model-url`,
    `--hf-*`).
  - L2: an audit-hook helper for NOVA's Python workers.
  - L3: a connection monitor (psutil `net_connections` per child every 2 s). Any
    non-loopback TCP connection or non-loopback UDP endpoint kills the worker, writes an
    audit record and marks the subsystem as failed.
  - L4: optional "Harden network" firewall rules (`New-NetFirewallRule`, run through an
    elevated helper started only after the user agrees to one UAC prompt). The rules are
    listed before they are applied, verified, and removable.
  - L5: an AppContainer spike that **writes a report and ships no code**.
- **Model Manager:** `platform/models.py`, with the catalogue in `platform/catalogue.toml`.
  - Every entry carries the exact file, revision, SHA-256, size, RAM needed, and the
    licence with its URL, verification date and restrictions (ADR-0012).
  - Discovery in `%LOCALAPPDATA%\NOVA\models\` (the optional Ollama discovery is
    **deferred**: it is not needed for the benchmark, and its updater is outside NOVA's
    control).
  - Downloads only after a `network.host` grant from the user, which shows the host,
    size, licence and free disk space. Streamed with resume, verified by hash, moved
    atomically, audited; never during unattended runs.
- **Tests:**
  - **Process lifetime:** a fake child (a small Python script) is killed when NOVA is
    killed (TerminateProcess).
  - **L3:** a test worker that connects out to `192.0.2.1` (a documentation-only address,
    as in M7) is killed and audited.
  - **L1:** the argument builder rejects the banned options.
  - **Downloads:** an in-process HTTP transport tests resume, hash mismatch and refusal
    without a grant, with no real network.
  - **L4:** tested in Windows CI, where the runner has admin rights, and on the owner's
    PC only if they choose to.

### M8.5 Local provider and the benchmark (M)
- **Files:**
  - `ai/providers/chat_completions.py`: `kind`, and loopback validation for `LOCAL` (C1);
  - `ai/providers/local.py`: a `LocalServer` lifecycle (start on demand through F5,
    `--host 127.0.0.1 --port <random>`, `--api-key <random per session>`,
    `--threads 4`, `--ctx-size` from the budget, unload when idle) and an ephemeral key
    (C2);
  - registration in the router as `ProviderKind.LOCAL`.
- **llama.cpp binary:** one pinned release of the official Windows CPU x64 build (MIT),
  with its SHA-256 recorded in the catalogue.
- **Benchmark:** `nova --benchmark-local` together with `scripts/bench-m8.ps1`.
  - Runs with an **isolated** home under `C:\nova-verify\bench-m8`, never the real NOVA
    folder. The models and the binary are downloaded there, only after the owner approves
    each download in the dialog.
  - For each of Qwen3-1.7B and Qwen3-4B (Q4_K_M), three runs each, it measures:
    - load time and RAM (peak and steady), with CPU % during generation;
    - first-token latency for about 200-token and about 2 000-token prompts;
    - generation tokens/s, and UI event-loop lag during generation;
    - unload time and RAM released.
  - It also runs a small English and Hindi/Hinglish answer-quality sample for the owner
    to judge (no automatic score).
  - Output: `bench-m8-report.md` and JSON. The owner picks the default and confirms or
    changes the provisional targets.
- **CI:** a scripted fake local server (in-process transport) only. CI never downloads a
  model.
- **Tests:**
  - the loopback-only URL rule (rejects `0.0.0.0`, `localhost`, other IPs and https
    look-alikes);
  - the server is started with a key, and requests without it are refused (fake server);
  - a crash or hang gives a degraded state and a fallback to the next provider or the
    offline reply;
  - `local_only` keeps local and blocks cloud.

### M8.6 Context Manager (M)
- **Files:** `brain/context.py` (token budget per model capability, newest-first
  selection, summary notes for dropped turns, source labels, F8 untrusted blocks,
  key-shaped text dropped with the M7 detector), and `ai/chat.py` delegating to it (C4).
- **Tests:** existing context behaviour kept, budgets for small and large models, key
  text never in the prompt (property test), untrusted text never in system messages.

### M8.7 Intent Router (S-M)
- **Files:** `brain/intent.py`.
  - Order: commands (existing), then deterministic rules, then the **local** small model
    with a JSON schema through llama-server's `response_format` / `json_schema`, then a
    fallback to chat.
  - Returns `{intent, slots, confidence, source}`. With no local model, rules only (never
    the cloud).
- **Fixtures:** at least 100 English and 30 Hindi/Hinglish utterances (written for
  NOVA; no third-party dataset).
- **Gate:** at least 90 % correct on the deterministic intents *(provisional target)*.
  Model-based intents are measured and reported only.

### M8.8 Planner: proposals only (S-M)
- **Files:** `brain/planner.py`.
  - Task text goes to the local model with the action schemas, producing a list of
    `ActionRequest` (at most 8 steps).
  - Validation is strict: an invalid result is rejected and reported, never "repaired".
- **Actions:** the registry holds **declarations only**. M8 registers no executor, so
  nothing can run.
- **User-facing:** `/plan <task>` shows the proposed steps labelled **"Plan (not
  executed): actions arrive in a later milestone"**.
- **Tests:**
  - invalid JSON, an unknown action, bad arguments or too many steps are each rejected;
  - untrusted origin forces `requires_approval`;
  - an architecture rule ensures that nothing in M8 imports an executor (none exists).

### M8.9 BrainService, labels and UI (M)
- **Brain:** `brain/service.py` (`BrainService` wraps `AIService`; model choice per task
  class within `local_only`, F3 and the user's order; never picks the cloud
  automatically). Also `ReplyPart.ai_kind`/`model` (C5) and history columns (C6).
- **UI contracts and view models (Qt-free):** local models, the download dialog,
  permissions list and revocation, the activity log, and indicators (F7: "model
  running", "downloading").
- **Widgets:**
  - `local_ai_card.py`: models, RAM needed, measured speed, download/load/unload;
  - `permissions_card.py`: grants, revoke, revoke all;
  - `activity_card.py`: recent audit entries, verify chain, export;
  - `consent_dialog.py`: an explicit approve button, no default, keyboard and Narrator
    friendly;
  - `indicators.py`: header indicators.
- **Tests:** view models, widgets (offscreen), UIA tree names on Windows CI, labels in
  history after a restart.

### M8.10 Verification, Windows 11, docs and report (S-M)
- `scripts/verify-m8.ps1`, modelled on `verify-m4-m7.ps1`: isolated home, a fake local
  server, every M8 check. It never downloads by default; `-WithModels` uses the benchmark
  folder only.
- `docs/windows-manual-checklist.md` gains an M8 section. A security note in the README
  documents the ADR-0011 limits and the Windows 10 support status.
- **G13:** the owner runs the script on Windows 11 (an evaluation VM, if it can be
  installed; otherwise NOT VERIFIED and risk R-R5).
- **The M8 report goes to the owner. M9 does not start automatically.**

## 5. Schema v4 (draft)

```sql
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, correlation_id TEXT NOT NULL,
  actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
  decision TEXT NOT NULL, outcome TEXT NOT NULL,
  prev_hash TEXT NOT NULL, row_hash TEXT NOT NULL
) STRICT;
CREATE TABLE consent_grants (
  id INTEGER PRIMARY KEY, permission TEXT NOT NULL, scope TEXT NOT NULL,
  requester TEXT NOT NULL, duration TEXT NOT NULL CHECK (duration IN ('until_revoked','until_date')),
  expires_at TEXT, granted_at TEXT NOT NULL, revoked_at TEXT, hmac TEXT NOT NULL
) STRICT;                       -- "once"/"session" grants are never stored
CREATE TABLE models (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, file TEXT NOT NULL, sha256 TEXT NOT NULL,
  installed_at TEXT, benchmark TEXT          -- JSON: measured numbers only
) STRICT;
ALTER TABLE chat_messages ADD COLUMN ai_kind TEXT CHECK (ai_kind IN ('local','cloud'));
ALTER TABLE chat_messages ADD COLUMN model TEXT;
```

The migration backs up first (existing behaviour). Tests cover a realistic v3 copy,
rollback on failure, and the existing refusal of databases from a newer version.

## 6. New configuration (draft)

```toml
[brain]       # intent_model = "", chat_model = "", plan_max_steps = 8
[models]      # folder = "" (default %LOCALAPPDATA%\NOVA\models), idle_unload_s = 300
[resources]   # llm_threads = 4, min_free_ram_mb = 2048, pressure_cpu_percent = 85
[audit]       # keep_days = 180
```

There are no permission, consent or grant keys anywhere (they are rejected). Model
choices made in the UI are saved as settings, as M7 does for providers.

## 7. Files expected to change

| New (all under `src/nova/` unless noted) | Changed |
|---|---|
| `core/audit.py`, `core/consent.py`, `core/actions.py`, `core/untrusted.py` | `core/secret_store.py` (sign/verify), `core/migrations.py` (v4), `core/storage.py` (audit, grants, models, history columns), `core/config.py` (sections, rejected keys) |
| `platform/__init__.py`, `platform/resources.py`, `platform/processes.py`, `platform/jobobject.py`, `platform/netguard.py`, `platform/models.py`, `platform/catalogue.toml` | `ai/providers/chat_completions.py` (kind, loopback), `ai/service.py` (`ReplyPart`), `ai/chat.py` (context delegation, labels) |
| `ai/providers/local.py` | `runtime/chat_runtime.py` (writer labels, local models), `runtime/ui_backend.py` (new cards) |
| `brain/__init__.py`, `brain/context.py`, `brain/intent.py`, `brain/planner.py`, `brain/service.py` | `ui/contracts.py`, `ui/viewmodels/settings.py`, `ui/widgets/settings_page.py`, `ui/widgets/header.py` |
| `ui/viewmodels/local_ai.py`, `ui/viewmodels/permissions.py`, `ui/widgets/local_ai_card.py`, `ui/widgets/permissions_card.py`, `ui/widgets/activity_card.py`, `ui/widgets/consent_dialog.py`, `ui/widgets/indicators.py` | `app.py` (wiring, `--benchmark-local`, diagnostics rows), `pyproject.toml` (`psutil` only), `uv.lock` |
| `tests/unit/test_audit.py`, `test_consent.py`, `test_actions.py`, `test_untrusted.py`, `test_resources.py`, `test_processes.py`, `test_netguard.py`, `test_models.py`, `test_local_provider.py`, `test_brain_context.py`, `test_brain_intent.py`, `test_brain_planner.py`, `test_brain_service.py`; `tests/integration/test_workers.py`; GUI tests for the new cards; `tests/fixtures/intent/*.jsonl` | `tests/unit/test_architecture.py` (narrowed rules; nothing deleted), existing context, label and migration tests (re-pointed, not weakened) |
| `scripts/verify-m8.ps1`, `scripts/bench-m8.ps1`, `.github/workflows/verify-m8.yml`, `docs/adr/0013-ai-brain.md`, `docs/adr/0014-model-management.md` | `.github/workflows/ci.yml` (new test groups), `docs/roadmap.md`, `docs/windows-manual-checklist.md`, `README.md` |

## 8. Security work in M8 (what is built, not postponed)

| Control | Where | Proof |
|---|---|---|
| Sensitive permissions denied by default; explicit, scoped, revocable, audited consent | M8.2, M8.9 | negative tests for each non-UI source; UI tests |
| Secrets unreachable from the Brain; no key in any prompt | M8.2, M8.6 | architecture rules; property test on context |
| HMAC key never leaves the secret store | M8.2 | `sign`/`verify` tests; repr and log sweeps |
| AI only proposes; no executor exists | M8.8 | architecture rule; planner tests |
| Workers: no network (L1-L3), optional L4, L5 report | M8.4 | kill-on-connect test; firewall rule test (Windows CI) |
| Loopback-only local server with a per-session key | M8.5 | URL validation tests; keyless request refused |
| Hash-pinned binaries and models; licence-verified catalogue | M8.4 | hash mismatch refused; catalogue schema test requires licence fields |
| Untrusted text never in system prompts and never a source of permissions | M8.6, M8.8 | tests |
| Downloads only with a grant, never unattended | M8.4 | tests |

## 9. Hardware risks for this PC, and how M8 handles them

| Risk | Handling |
|---|---|
| The 4B model is too slow (R-H1) | Benchmark first; the 1.7B model is a supported default; NOVA stays fully usable with no local model |
| Long prompts make the first token slow | Tight context budgets; summaries; the benchmark measures 200 and 2 000 tokens |
| RAM (24 GB) is shared with the desktop | One model loaded at a time; idle unload; a RAM check before load (F3) |
| A busy CPU makes the desktop feel slow | `--threads 4` (physical cores); below-normal priority; Job Object CPU rate (best effort) |
| No usable GPU | CPU builds only; no GPU code paths in M8 |
| Windows 11 cannot be tested on this PC (R-R5) | Evaluation VM if possible, otherwise NOT VERIFIED; Windows Server CI still runs on every push |

## 10. Estimate

About **5-7 weeks** of focused work, and about 25-35 commits. M8.4 and M8.9 are the
largest steps. The benchmark (M8.5) needs about an hour of the owner's time on the real
PC, plus the download time for about 4 GB (one binary and two models).

## 11. Decisions needed before implementation starts

1. **Base branch:** merge PR #3 first (recommended), or branch from `m7-chat-integration`.
2. **ADR-0010, ADR-0011 and ADR-0012:** accept as written, or amend (M8.1).
3. **Optional Ollama discovery deferred** (proposed). Confirm.
4. **Degraded mode without Credential Manager:** no persisted grants, only "once" and
   "this session" (proposed). Confirm.
5. **Settings cards instead of new pages** for Local AI, Permissions and Activity log
   (proposed). Confirm.
6. **Benchmark downloads:** the owner agrees to download one pinned llama.cpp CPU build
   and the Qwen3-1.7B and Qwen3-4B Q4_K_M files (about 4 GB, free, from GitHub and Hugging
   Face) into `C:\nova-verify\bench-m8` when M8.5 is reached. Each download is still
   approved separately in the dialog.
7. **Windows 11:** is a Windows 11 machine or VM available, or should G13 be reported as
   NOT VERIFIED for now?
