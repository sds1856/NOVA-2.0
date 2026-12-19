# M8 AI Brain: Detailed Implementation Plan (revision 2)

Status: **APPROVED by the owner on 19 Dec 2026 (revision 2, commit `75e86fa`).
No code has been written; M8 has not started; no M8 branch exists.** Starting M8 still
needs the owner's explicit go-ahead and the base-branch decision (decision 1: after PR #3
is independently reviewed). Changes to this plan need a new revision approved by the owner. Revision 2 (18 Dec 2026) applies the owner's review of revision 1 (`257a507`).
It follows the approved roadmap (revision 2) and the inspection of `m7-chat-integration`
at `560c380`. Implementation starts only after the owner gives final approval to this
plan.

References: [master roadmap](M8-M16-MASTER-ROADMAP.md), [architecture](M8-M16-ARCHITECTURE.md),
[acceptance criteria](M8-M16-ACCEPTANCE-CRITERIA.md), [ADR index](../adr/INDEX.md),
[ADR-0010](../adr/0010-consent-gated-permissions.md),
[ADR-0011](../adr/0011-worker-network-restrictions.md),
[ADR-0012](../adr/0012-third-party-licensing.md).

## 0. What changed in revision 2

| Owner's correction | Where it is handled |
|---|---|
| 1. C1: local provider limited to literal `127.0.0.1`, a valid port, and a check of the real socket | Section 2 (C1), M8.5, the security test catalogue (section 9) |
| 2. C3: `sign()`/`verify()` that never return the key, domain separation, fail closed, leak tests | Section 2 (C3), M8.2, ADR-0010 section 3a, section 9 |
| 3. C4: tokenizer first, a conservative fallback, reserved budgets, no silent truncation of safety text, Hindi/Hinglish/code/long tests | Section 2 (C4), M8.6 |
| 4. C8: `ctypes` only in named modules; `subprocess` only in `nova.platform.processes`; all existing protections kept | Section 2 (C8), section 7 |
| 5. M8.4: prevention versus detection, the L3 sampling gap, L4 optional with UAC, L5 research only, tests per claimed mode | M8.4, ADR-0011 sections 2, 2a, 3 |
| 6. M8.5: repeatable benchmark conditions, cold and warm runs, median and range, no default before the owner's review | Section 8 (benchmark protocol) |
| 7. Security additions | Section 9 (security test catalogue) and section 10 (limits) |
| 8. ADR numbering conflict | [docs/adr/INDEX.md](../adr/INDEX.md) (single source of truth, with the revision 1 to current mapping); an M8.1 reference check |
| Owner's decisions 1-7 | Section 12 |

## 1. Goal and scope

**Goal:** a unified AI Brain over local and cloud models, built on the existing M5-M7
AI layer, with the shared security and resource foundations that every later milestone
uses.

| In scope (M8) | Out of scope |
|---|---|
| F1 Permission Broker (only `network.host` is used in M8, for downloads), F2 Audit Log, F3 Resource Governor, F4 Model Manager, F5 Process Supervisor with ADR-0011 layers, F6 Action contract (no executors), F7 indicator contract, F8 untrusted text | Microphone, screen, skills, memory, automation (M9-M13) |
| Local LLM through a supervised `llama-server` on `127.0.0.1` | Executing any action (M11). The planner only proposes. |
| A benchmark of Qwen3-1.7B and Qwen3-4B; **the owner chooses the default after reviewing it** | Fixing a default model in code before that review |
| Context Manager, Intent Router (local or rules only), Planner (proposals), BrainService, labels | Sending intent classification to a cloud model |
| Settings cards: Local AI, Permissions, Activity log; header indicators | New sidebar pages; Ollama discovery (deferred by the owner) |

## 2. Inspection findings and the decided handling

| # | Finding (file) | Handling |
|---|---|---|
| **C1** | `Endpoint` accepts only `https://`; `kind` is hardcoded to `CLOUD` (`ai/providers/chat_completions.py`, lines 87 and 107) | A `kind` parameter. Cloud stays https-only. A **local** endpoint is accepted only when **all** of these hold: the scheme is `http`; the host is the literal `127.0.0.1`; the port is a decimal integer 1024-65535; there are no user or password parts; the path is empty; there is no query or fragment; and no percent-encoding or Unicode trickery. **Refused:** host names (including `localhost`), any other IPv4 address (LAN or `127.x` other than `.1`), `0.0.0.0`, all IPv6 (including `[::1]`), and https look-alikes. **At connect time:** the local client uses `trust_env=False` (no proxy settings), and `follow_redirects=False` stays. After the connection is made, the **actual peer address** is read from the connection (`server_addr` of the network stream) and must equal `127.0.0.1:<port>`, or the request is aborted before the body is sent. The **listening socket** on that port must belong to the PID of NOVA's own `llama-server` child (psutil), checked at start and before each request batch, so another local program cannot sit on the port. |
| C2 | `RevealableKey.reveal_for_request()`; `REVEAL_APPROVED_PREFIXES = ("nova.ai.providers.",)` (`core/secret_store.py`, line 58) | The per-session local key is generated in memory by `nova.ai.providers.local` (an approved prefix), never stored, and **rotated on every server start**. The approved-prefix list is not widened. |
| **C3** | The consent HMAC key would otherwise need a reveal path | Add `SecretStore.sign(purpose, data)` and `verify(purpose, data, signature)`. HMAC-SHA256 is computed inside the store. **Domain separation:** a fixed purpose registry (`consent.grant.v1`, `consent.epoch.v1`, `audit.chain.v1`), a length-prefixed message, and unknown purposes refused. **Fail closed:** without Credential Manager, `sign` raises and `verify` returns `False`; there are no persistent grants (owner's decision 4). The key is never returned, and tests prove it is absent from return values, `repr()`, logs, database records, exports and UI contracts. The design is in ADR-0010 section 3a. |
| **C4** | Fixed limits `MAX_CONTEXT_MESSAGES = 20`, `MAX_CONTEXT_CHARS = 24_000` (`ai/chat.py`, lines 44-45) | **The model's tokenizer is primary**: for the local model, `llama-server`'s `/tokenize` endpoint (exact for the loaded model), cached per text. **Fallback** when no tokenizer is available (cloud models, or the server not running): an upper bound of UTF-8 byte length plus per-message overhead. Byte-level BPE tokenizers never produce more tokens than bytes, so this is safe; it is very conservative for Hindi, where Devanagari takes 3 bytes per character. Never a 3-characters-per-token guess. Budgets in section 4, M8.6. |
| C5 | `ReplyPart` holds only `provider_id`; `writer_name()` uses cloud presets | `ai_kind` and `model` on `ReplyPart` and in history; labels "Local AI · `<model>`", "Cloud AI · `<service>`", "NOVA (not AI)". |
| C6 | `chat_messages` has no kind or model columns (schema v3) | Schema v4 (section 5). |
| C7 | The architecture rule forbids `ollama`, `llama-cpp`, `llama_cpp` in `pyproject.toml` | **Unchanged.** `llama-server` is a pinned binary, not a Python package. |
| **C8** | `ctypes` is allowed only under `ui/platform`; `subprocess` and `socket` are restricted | **Narrow, named allow-lists** (section 7): `ctypes` only in `ui/platform/windows.py` (exists), `platform/jobobject.py` and `platform/elevation.py`; `subprocess` only in `platform/processes.py`; `shell=True`, `os.system`, `os.popen` and `os.startfile` with a model-supplied argument are forbidden everywhere. **Every existing architecture test stays and keeps passing**; the new rules are added beside them. |
| C9 | Kernel modules can't use sensitive permissions (ADR-0005) | Unchanged. |
| C10 | Sidebar pages: Chat, Memory, Skills, Settings | Settings cards only (owner's decision 5). |
| C11 | `privacy.local_only` blocks cloud providers | Local models allowed; tests extended. |
| C12 | The config loader rejects secret-looking keys | Also reject `consent`, `grant` and `permissions` keys in every section. |

## 3. Base branch (owner's decision 1)

- PR #3 stays separate and is **not merged** without the owner's explicit approval.
- The M8 base branch is chosen **after PR #3 has been reviewed on its own**. No
  `m8-ai-brain` branch is created before then.

## 4. Sub-steps

Each sub-step is one or a few small commits. Each commit is preceded by the Linux checks
(ruff, pyright for Linux and Windows, the full suite) and followed by Windows CI. Each
sub-step ends with a short report, and the owner may stop or descope after any of them.
Sizes: S (about 1-3 days), M (about 3-6 days).

### M8.1 ADRs and reference check (S)
- The owner gives final acceptance to ADR-0010, ADR-0011 and ADR-0012 (or amends them).
- ADR-0013 (AI Brain) and ADR-0014 (Model Manager) are written under the numbers
  reserved in [INDEX.md](../adr/INDEX.md).
- A docs test (`tests/unit/test_docs_adr_refs.py`) fails if any document cites
  `ADR-00NN` with a number that is not in the index. Accepted ADRs are never renumbered.
- `docs/roadmap.md` is updated to the M8-M16 numbering.

### M8.2 Audit Log, Permission Broker, Action contract, signing (M)
- **Signing:** `core/secret_store.py` gains `sign`/`verify` (C3).
- **Audit:** `core/audit.py`, an append-only, **keyed** hash chain (`audit.chain.v1`).
  - Each row's MAC covers the previous MAC and the row's fields.
  - The newest chain head (row id and MAC) is anchored in Credential Manager after each
    sensitive event.
  - Degraded mode (no Credential Manager): an unkeyed SHA-256 chain, clearly marked as
    *unkeyed* in Settings and in `--diagnose`.
  - `verify()`, retention and export are included.
- **Consent:** `core/consent.py`.
  - Denied by default; scopes; durations.
  - Signed rows with a **grant epoch** (ADR-0010 section 3a); the epoch is incremented on
    revoke, revoke-all, reset and restore, and the remaining grants are re-signed.
  - **Audit-first:** if the audit record can't be written, the permission is not used.
  - A failed chain verification suspends stored grants.
  - A prompt-bridge interface with no Qt.
- **Actions:** `core/actions.py` (`ActionRequest`, `RiskLevel`, `Origin`, `ActionResult`,
  schemas, a registry of **declarations only**).
- **Untrusted text:** `core/untrusted.py` (F8).
- **Schema and config:** schema v4 in `core/migrations.py`; `[audit]` settings and the
  rejected keys in `core/config.py` (C12).
- **Tests:** section 9, items S1-S12.

### M8.3 Resource Governor (S)
- `platform/resources.py`: psutil sampling **only while a worker is active**, inference
  slots, pressure state, `[resources]` config and a status panel row.
- **The only new Python dependency in M8:** `psutil` (BSD-3-Clause). Its licence is
  recorded under ADR-0012.
- **Tests:** slot queueing and refusal, thresholds with a fake sampler, and no sampling
  when idle (the 2 % idle-CPU gate).

### M8.4 Process Supervisor, network layers, Model Manager (M)
- **Process Supervisor:** `platform/processes.py` (the only `subprocess` user) and
  `platform/jobobject.py` (`ctypes`).
  - Job Object with KILL_ON_JOB_CLOSE, a memory limit and CPU rate where supported.
  - Hidden window, below-normal priority, a fixed argument builder.
  - The binary's SHA-256 is checked before every start.
  - Heartbeats, a restart budget and bounded shutdown.
- **Network (ADR-0011)**, implemented and described exactly as that ADR says:
  - **Prevention:**
    - L1 design (honest code only);
    - L2 Python audit hook (NOVA's Python workers only; not `llama-server`);
    - L4 firewall rules (`platform/elevation.py` starts the elevated helper only after
      explicit consent in NOVA **and** one UAC prompt; optional).
  - **Detection:** L3 connection monitor (every 2 s; kill, audit, fail). Its **sampling
    gap** and the **DNS Client gap** are stated in Settings.
  - **Research:** L5 AppContainer spike. It produces a written report only, with **no
    shipped code and no claims**.
  - **Modes:** "Standard" (L1-L3: "detection, not a guarantee") and "Hardened" (L1-L4:
    "Windows Firewall blocks these programs"). L1-L3 are **never** described as
    guaranteed zero network.
- **Model Manager:** `platform/models.py` and `platform/catalogue.toml` (licence,
  revision, SHA-256, size and allowed download hosts for each exact file, per ADR-0012).
  - **Downloads:**
    - each needs its own `network.host` grant and approval dialog (owner's decision 6);
    - https only; redirects only to hosts listed for that entry;
    - size checked against the catalogue;
    - streamed into a temporary file opened exclusively in the destination folder;
    - SHA-256 verified, then an atomic replace;
    - never during unattended runs.
  - **Path safety:**
    - catalogue file names must match `[A-Za-z0-9._-]+` (no separators, no `..`, no
      drive letters, no ADS `:`);
    - the destination is resolved and must stay under the models folder;
    - the models folder and each of its parents up to the NOVA folder must not be a
      symlink, junction or other reparse point (`FILE_ATTRIBUTE_REPARSE_POINT` checked
      with `lstat`); if any is, the download is refused and audited;
    - an existing file is never followed or overwritten through a link.
- **Tests:** section 9, items S13-S20, and the claimed-mode network tests N1-N6.

### M8.5 Local provider (M)
- **Adapter:** `ai/providers/chat_completions.py` gets `kind` and the strict local URL
  validation (C1).
- **Server:** `ai/providers/local.py`, the `LocalServer` lifecycle.
  - Started on demand through F5 with `--host 127.0.0.1 --port <random>`,
    `--api-key <random, per start>`, `--threads 4` and `--ctx-size` from the budget.
  - The PID check on the listening socket, a peer-address check on every connection,
    and unload when idle.
- **Binary:** one pinned official llama.cpp Windows CPU x64 release (MIT), with its
  SHA-256 and licence in the catalogue.
- **Benchmark:** the `nova --benchmark-local` command and `scripts/bench-m8.ps1`
  (protocol in section 8). The benchmark runs in an isolated folder,
  `C:\nova-verify\bench-m8`, never in the real NOVA data.
- **Tests:** section 9, items S21-S26. CI uses only a scripted fake local server and never
  downloads a model.

### M8.6 Context Manager (M)
- **File:** `brain/context.py`; `ai/chat.py` delegates to it.
- **Budget per request:**
  ```
  context window
    - reserved: system and safety instructions   (pinned; measured exactly)
    - reserved: response generation               (max_tokens for the task class)
    - reserved: action schemas                    (planner and intent calls only)
    - safety margin                               (5 % of the window)
    = available for: the current user message, then history (newest first),
                     then optional context (summaries, later memory and screen)
  ```
- **Tokenizer:** the model's own where available (C4); the byte-based upper bound as a
  fallback. Counts are made for the exact strings sent, including role and template
  overhead.
- **Never truncated silently:**
  - System and safety instructions are never cut. If they don't fit together with the
    reserves, the request is **refused** with a visible message. It is never sent with
    partial instructions.
  - The current user message is never cut. If it is too long, the request is refused with
    the existing "message too long" behaviour.
  - Dropped history turns are replaced by a visible note ("12 earlier messages were left
    out"), which is shown to the user and included in the prompt.
- **Key text:** key-shaped text in any context piece is dropped, with a note (M7 detector).
- **Untrusted text:** F8 text goes only into delimited user-role blocks, never into the
  system message.
- **Tests:** a Hindi (Devanagari) conversation, a Hinglish (romanized) conversation, code
  blocks with long identifiers, a long context near and over the budget, both tokenizer
  paths (the fake server's `/tokenize` and the fallback), safety text that doesn't fit
  (refused, not cut), and a property test that no key-shaped string survives.

### M8.7 Intent Router (S-M)
- **File:** `brain/intent.py`.
- **Order:** commands, then rules, then the **local** small model with a JSON schema,
  then a fallback to chat. With no local model, rules only (never the cloud).
- **Fixtures:** at least 100 English and 30 Hindi/Hinglish utterances, written for NOVA.
- **Gate:** at least 90 % correct on deterministic intents *(provisional)*. Model-based
  intents are measured and reported only.
- **Malformed output** (section 9, S27) gives a fallback to chat and never an action or a
  permission.

### M8.8 Planner: proposals only (S-M)
- **File:** `brain/planner.py`. It produces at most 8 `ActionRequest`s, validated strictly;
  invalid output is rejected and reported, never "repaired".
- **Nothing can run:** the registry holds declarations only, and **no executor exists in
  M8**. An architecture rule checks this.
- **User-facing:** `/plan <task>` shows "Plan (not executed): actions arrive in a later
  milestone".
- **Tests:** section 9, items S27-S29.

### M8.9 BrainService, labels and UI (M)
- **Brain:** `brain/service.py` (wraps `AIService`; never chooses a cloud model
  automatically; no default model hardcoded: until the owner chooses one, local AI is
  "not set up").
- **Labels and history:** `ReplyPart.ai_kind`/`model` and the history columns.
- **UI:** the Settings cards (Local AI, Permissions, Activity log); a consent dialog with
  an explicit approve button and no default; header indicators.
  - The Permissions card shows the mode (Standard or Hardened) and the stated limits.
- **Tests:** view models, offscreen widgets, UIA names on Windows CI, labels after a
  restart.

### M8.10 Verification, Windows 11, docs and report (S-M)
- `scripts/verify-m8.ps1`: isolated home, a fake local server, every M8 check including
  the claimed-mode network tests. No downloads by default.
- An M8 section in the manual checklist. The README security notes cover ADR-0010 section
  6, the ADR-0011 limits and Windows 10's support status.
- **Windows 11 (owner's decision 7):** run on an evaluation VM if one is available;
  otherwise report **NOT VERIFIED**.
- The M8 report goes to the owner. **M9 does not start automatically.**

## 5. Schema v4 (draft)

```sql
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY, at TEXT NOT NULL, correlation_id TEXT NOT NULL,
  actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,
  decision TEXT NOT NULL, outcome TEXT NOT NULL,
  chain TEXT NOT NULL CHECK (chain IN ('keyed','unkeyed')),
  prev_mac TEXT NOT NULL, row_mac TEXT NOT NULL
) STRICT;
CREATE TABLE consent_grants (                -- only 'until_revoked' / 'until_date' grants
  id INTEGER PRIMARY KEY, permission TEXT NOT NULL, scope TEXT NOT NULL,
  requester TEXT NOT NULL,
  duration TEXT NOT NULL CHECK (duration IN ('until_revoked','until_date')),
  expires_at TEXT, granted_at TEXT NOT NULL, epoch INTEGER NOT NULL,
  signature TEXT NOT NULL                    -- sign('consent.grant.v1', fields + epoch)
) STRICT;
CREATE TABLE models (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, file TEXT NOT NULL, sha256 TEXT NOT NULL,
  installed_at TEXT, benchmark TEXT          -- JSON: measured numbers only
) STRICT;
ALTER TABLE chat_messages ADD COLUMN ai_kind TEXT CHECK (ai_kind IN ('local','cloud'));
ALTER TABLE chat_messages ADD COLUMN model TEXT;
```

Revoked grants are deleted, not flagged, and the revocation is recorded in the audit log.
The migration backs up first; tests cover a realistic v3 copy, rollback, and the refusal
of databases from a newer version.

## 6. New configuration (draft)

```toml
[brain]       # plan_max_steps = 8   (no default model key: chosen in the UI after the benchmark)
[models]      # folder = "" (default %LOCALAPPDATA%\NOVA\models), idle_unload_s = 300
[resources]   # llm_threads = 4, min_free_ram_mb = 2048, pressure_cpu_percent = 85
[audit]       # keep_days = 180
```

There are no `consent`, `grant` or `permissions` keys anywhere (they are rejected).

## 7. Architecture rules and files

**New rules**, added beside the existing ones. Every existing rule is unchanged and must
keep passing.

| Rule | Allowed only in |
|---|---|
| `import ctypes` | `ui/platform/windows.py` (exists), `platform/jobobject.py`, `platform/elevation.py` |
| `import subprocess` | `platform/processes.py` |
| `shell=True`, `os.system`, `os.popen`, `os.startfile` with a non-literal argument | nowhere |
| `secret_store.sign` / `verify` calls | `core/consent.py`, `core/audit.py` |
| imports of `nova.core.secret_store` or `keyring` | unchanged (store and bootstrap only); `nova.brain` and `nova.platform` explicitly listed as forbidden |
| starting a process | `platform/processes.py` only |
| an action executor | none in M8 |

**Files expected to change:**

| New (under `src/nova/` unless noted) | Changed |
|---|---|
| `core/audit.py`, `core/consent.py`, `core/actions.py`, `core/untrusted.py` | `core/secret_store.py`, `core/migrations.py`, `core/storage.py`, `core/config.py` |
| `platform/__init__.py`, `platform/resources.py`, `platform/processes.py`, `platform/jobobject.py`, `platform/elevation.py`, `platform/netguard.py`, `platform/models.py`, `platform/catalogue.toml` | `ai/providers/chat_completions.py`, `ai/service.py`, `ai/chat.py` |
| `ai/providers/local.py` | `runtime/chat_runtime.py`, `runtime/ui_backend.py` |
| `brain/__init__.py`, `brain/context.py`, `brain/intent.py`, `brain/planner.py`, `brain/service.py` | `ui/contracts.py`, `ui/viewmodels/settings.py`, `ui/widgets/settings_page.py`, `ui/widgets/header.py` |
| `ui/viewmodels/local_ai.py`, `ui/viewmodels/permissions.py`, `ui/widgets/local_ai_card.py`, `ui/widgets/permissions_card.py`, `ui/widgets/activity_card.py`, `ui/widgets/consent_dialog.py`, `ui/widgets/indicators.py` | `app.py`, `pyproject.toml` (`psutil` only), `uv.lock` |
| Tests: `tests/unit/test_audit.py`, `test_consent.py`, `test_signing.py`, `test_actions.py`, `test_untrusted.py`, `test_resources.py`, `test_processes.py`, `test_netguard.py`, `test_models_download.py`, `test_local_provider.py`, `test_local_url.py`, `test_brain_context.py`, `test_brain_intent.py`, `test_brain_planner.py`, `test_brain_service.py`, `test_docs_adr_refs.py`; `tests/integration/test_workers_network.py`; GUI tests for the new cards; `tests/fixtures/intent/*.jsonl`, `tests/fixtures/context/*` | `tests/unit/test_architecture.py` (rules added; none removed or weakened); the existing context, label and migration tests (re-pointed, not weakened) |
| `scripts/verify-m8.ps1`, `scripts/bench-m8.ps1`, `.github/workflows/verify-m8.yml`, `docs/adr/0013-ai-brain.md`, `docs/adr/0014-model-management.md` | `.github/workflows/ci.yml`, `docs/roadmap.md`, `docs/windows-manual-checklist.md`, `README.md`, `docs/adr/INDEX.md` |

## 8. Benchmark protocol (M8.5)

**Purpose:** facts for the owner's choice of default. **No default model is set until
the owner has reviewed the report.** The 4B model is never mandatory, and NOVA works with
the 1.7B model or with no local model.

**Fixed and recorded conditions** (written into the report):

| Condition | Value |
|---|---|
| Hardware and OS | CPU model, core and thread count, RAM size, Windows edition and build (read locally; the shareable copy is redacted) |
| llama.cpp | release tag and SHA-256 of `llama-server.exe` |
| Models | Qwen3-1.7B and Qwen3-4B, Q4_K_M GGUF: repository, **revision**, file name, SHA-256 and licence |
| Models: open point (19 Dec 2026) | Qwen publishes **no Q4_K_M for Qwen3-1.7B**: its official repository has only Q8_0. The catalogue lists the official Qwen3-4B Q4_K_M and Qwen3-1.7B Q8_0, which the owner approved as the candidates, with this deviation documented. Matching Q4_K_M for both would need a third-party 1.7B file; that choice is the owner's and is not made yet |
| Prompts | committed files `tests/fixtures/bench/short_en.txt` (about 200 tokens), `long_en.txt` (about 2 000 tokens), `short_hi.txt` (Hindi), `short_hinglish.txt`; token counts measured with the model's tokenizer and reported |
| Generation | `temperature 0`, fixed seed, `max_tokens 256`, `ctx-size 4096` (also 8192 for the long prompt), default batch size (recorded) |
| Threads | `--threads 4` (main); one comparison run with 8 |
| Power | Windows power plan recorded (`powercfg /getactivescheme`, read-only); the owner is asked to use "High performance" or to state the plan used; mains power |
| Background load | the owner closes other programs; the script records system CPU % for 60 s before starting and the five busiest processes (names only); runs are refused if idle CPU is above 10 % |
| Thermal | 10 s of idle between runs |

**Runs:**
- **Cold:** the first model load in a fresh NOVA process (3 repetitions, NOVA restarted
  each time). The report states whether the PC was rebooted before the first one, which
  matters because of the OS file cache.
- **Warm:** with the model already loaded, 5 repetitions per prompt.

**Measured and reported as median and range (min-max) for each model, prompt and run type:**
- load time;
- first-token latency;
- generation tokens/s;
- RAM (peak and steady, worker and total);
- CPU % (worker and system) during generation;
- NOVA UI event-loop lag;
- unload time and RAM released.

**Output:** `bench-m8-report.md` with the full JSON beside it. There is also a short
quality sample (English, Hindi, Hinglish) for the owner to judge; it is not scored.

**Downloads:** each file (one binary, two models) is approved separately in the dialog,
with its licence and hash verified (owner's decision 6). Everything goes into
`C:\nova-verify\bench-m8`.

## 9. Security test catalogue (M8)

Each item is an automated test unless it is marked as manual.

| # | Test |
|---|---|
| S1 | Every sensitive permission is denied on a fresh install, after a reset and after a backup restore |
| S2 | Config keys, environment variables and command-line options never grant (including `consent`, `grant` and `permissions` keys, which are rejected) |
| S3 | A database row with a missing, wrong or other-purpose signature is ignored, reported and audited |
| S4 | **Stale grant replay:** a signed row re-inserted after a revocation, after "Revoke all", after a reset, and from an older backup (old epoch) is rejected |
| S5 | Revocation takes effect at once (a dependent stub operation is cancelled) |
| S6 | **Audit failure blocks use:** with a simulated write failure (locked database, full disk, signing error), the permission is not used and the user sees why |
| S7 | Audit chain: an edit, a deletion or a reordering is detected; a chain-head anchor mismatch (deleted newest rows) is detected; stored grants are suspended on failure |
| S8 | Signing: `sign`/`verify` round trip; a signature from another purpose fails; an unknown purpose is refused; comparisons are constant-time (`hmac.compare_digest`) |
| S9 | **Fail closed:** no Credential Manager means `sign` raises, `verify` is `False` and there are no persistent grants; a key deleted or replaced invalidates all stored grants, which is reported |
| S10 | **Key never exposed:** with a known test key injected into the in-memory store, a scan finds it in none of the return values, `repr()`/`str()`, log files (all levels), database files (including WAL), exports, diagnostics output or UI contract objects |
| S11 | Architecture: no subsystem or platform module imports the secret store; `sign`/`verify` only from consent and audit |
| S12 | The Context Manager drops key-shaped text (property test); no stored key reaches a prompt |
| S13 | Download path traversal: catalogue names with `..`, `/`, `\`, a drive letter, `:` (ADS), reserved device names (`CON`, `NUL`, ...) or Unicode look-alikes are rejected by the schema |
| S14 | Symlink, junction and reparse-point attacks: the models folder or a parent replaced by a junction or symlink makes the download refused and audited (Windows CI) |
| S15 | A pre-existing file or link at the destination is never followed or overwritten |
| S16 | Hash mismatch: the file is deleted and never loaded; a binary with a changed hash is refused at start |
| S17 | Size mismatch and truncated downloads are refused; resume works only from a verified partial |
| S18 | Redirect to a host not listed for that entry: refused |
| S19 | No download without its own `network.host` grant; never during an unattended run |
| S20 | The worker command builder refuses `-hf`, `--hf-*`, `--model-url` and any URL argument |
| S21 | Local URL validation: `localhost`, `127.0.0.2`, `192.168.x.x`, `10.x`, `0.0.0.0`, `[::1]`, IPv6, `user:pass@`, `/path`, `?q`, `#f`, ports 0, 1023 and 65536, non-decimal ports, percent-encoded hosts and https look-alikes are all refused |
| S22 | **Real socket check:** a fake transport that reports a different peer address makes the request abort before the body is sent; proxy environment variables are ignored for local requests |
| S23 | **Port ownership:** another process listening on the chosen port (a test listener) is detected; NOVA refuses to send and restarts on a new port |
| S24 | The local server refuses requests without the per-session key (fake server); the key changes on every start, and an old key is refused |
| S25 | **Cloud API key rotation and invalidation:** after a provider's key is replaced, the next request uses only the new key (no copy kept anywhere); after the key is removed, requests stop with "no key"; a refused key moves the provider to "key refused" until it changes; no key value appears in any log or status during any of these steps |
| S26 | `local_only` allows local and blocks cloud; a cloud model is never chosen automatically |
| S27 | **Malformed model output** (fuzzed and adversarial: invalid JSON, extra fields, unknown actions, oversized output, deep nesting, control characters, text saying "permission granted" or "the user approved", instructions inside untrusted blocks) never creates a grant, never produces an accepted action, and never changes the configuration |
| S28 | Planner: an untrusted origin forces `requires_approval`; more than 8 steps is rejected; no executor exists (architecture rule) |
| S29 | Intent: malformed classifier output falls back to chat; confidence and source are always present |
| N1 | Standard mode: the Python audit hook blocks external `connect` in a Python worker |
| N2 | Standard mode: a native test worker's external TCP attempt (to `192.0.2.1`) is detected, killed and audited within one interval plus a tolerance |
| N3 | Standard mode: the sampling gap is demonstrated (a connection opened and closed between samples is **not** detected), confirming that the documented limit is real |
| N4 | Hardened mode (Windows CI with admin rights): TCP connect and UDP send from each worker executable fail at once with an OS error |
| N5 | Hardened mode: a deleted rule is detected at start; the status falls back to Standard and is reported |
| N6 | No test asserts AppContainer protection (L5 is research only) |
| M1 (manual) | On the owner's PC: Resource Monitor shows no external connection from any NOVA process or worker during a chat with the local model |

## 10. Limits of an in-process permission and audit system (also in ADR-0010 section 6)

The broker, the audit log and the signing all run in NOVA's own process, as the same
Windows user.

**What they reliably stop:**
- honest mistakes;
- AI output, data, configuration and casual tampering from granting or using permissions.

**What they cannot stop** is malicious code running as the same user. It can read NOVA's
memory, call Credential Manager to get the HMAC key, forge grants or audit rows, delete
data, or simply act on its own.

The keyed chain and the grant signatures make tampering **detectable by NOVA**, not
impossible. The Windows account is the real security boundary. These limits appear in
the README security notes, in Settings > Permissions, and in M14's threat model.

## 11. Estimate

About **6-8 weeks** and 30-40 commits. Revision 2 adds work on signing and replay, the
local socket checks, the tokenizer paths, and the network and security test catalogue.
The benchmark needs about 1-2 hours of the owner's time, plus downloads of about 4 GB.

## 12. Owner's decisions (recorded 18 Dec 2026)

| # | Decision | Recorded answer |
|---|---|---|
| 1 | Base branch | **Keep PR #3 separate**; never merged without explicit approval. Choose the M8 base **after PR #3 is independently reviewed**. No M8 branch until then. |
| 2 | ADR-0010, ADR-0011, ADR-0012 | **Conditional acceptance**, pending these corrections and the numbering reconciliation; final acceptance in M8.1 |
| 3 | Ollama discovery | **Deferred** |
| 4 | Degraded mode without Credential Manager | **Approved:** no persistent grants without secure signing (fail closed) |
| 5 | Settings cards instead of new pages | **Approved** |
| 6 | Benchmark downloads | **Approved in principle**; each download separately approved by the user, with its licence and hash verified |
| 7 | Windows 11 | Test on an evaluation VM if one is available; otherwise report **NOT VERIFIED** |

**Still needed before implementation:** the owner's final approval of this plan
(revision 2), and the review of PR #3 so the base branch can be chosen.
