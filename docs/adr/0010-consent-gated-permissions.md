# ADR-0010: Consent-gated permissions and the Permission Broker

- **Status:** Proposed. **Conditionally accepted** by the owner on 18 Dec 2026, pending
  corrections (revision 2 of this ADR, below) and the numbering reconciliation in
  [INDEX.md](INDEX.md). Final acceptance happens in M8.1, and the ADR takes effect only then. Once accepted, it **replaces the
  reserved-permission table in ADR-0005** for subsystem services and skills. Everything
  else in ADR-0005 stays: module manifests, no third-party code, no dynamic loading, and
  in-process checks being misuse guards.
- **Related:** ADR-0002 (secret storage), ADR-0005 (module permissions), ADR-0011 (worker
  network restrictions), [M8-M16-ARCHITECTURE.md](../roadmap/M8-M16-ARCHITECTURE.md) F1,
  F2, F6 and F8.

## Context

ADR-0005 makes `microphone`, `screen`, `pc_control`, `filesystem` and `secrets` reserved:
always denied, with no way to grant them. M9-M13 (voice, vision, skills, memory,
automation) need some of these capabilities. Granting them must stay entirely the
user's decision, and must never become reachable by configuration, data or AI output.

## Decision

### 1. Denied by default

Every sensitive permission is **denied** until the user grants it. A fresh installation,
a new user profile, a restored backup and a reset all start with no grants.

Sensitive permissions:

| Permission | Scope | Who may request it |
|---|---|---|
| `microphone` | a device, or "any" | Voice subsystem |
| `screen` | screen, window or region; once only | Vision subsystem |
| `filesystem.read` / `filesystem.write` | one folder tree | Skill Engine |
| `pc_control.apps` | one app | Skill Engine |
| `pc_control.windows` | window management | Skill Engine |
| `pc_control.input` | one action (keyboard and mouse injection) | Skill Engine |
| `clipboard.read` | once only, or this session | Skill Engine |
| `network.host` | one host, for one purpose (for example a model download) | Model Manager, cloud AI setup |
| `memory.sensitive` | one memory item | Memory subsystem |

### 2. Secrets are not a grantable permission

Access to stored secrets (API keys, the consent HMAC key, any Credential Manager entry)
is **permanently denied** to the Brain, Memory, Skills, Automation, Voice, Vision, every
worker process and every kernel module. No consent dialog can grant it.

- Only the existing approved path is allowed: `reveal_for_request()` in
  `nova.ai.providers.*` (ADR-0002) puts a key into an HTTP header for its own provider.
  The consent HMAC key is used only **inside** the secret store, through `sign()` and
  `verify()` (section 3a). No function anywhere returns that key.
- A key never appears in a prompt, context, memory, action argument, plan, workflow,
  log, audit record or UI. The Context Manager scans every piece of context for
  key-shaped text, using the same detector that already refuses chat messages
  containing a key (M7), and drops such pieces with a visible note.
- Architecture tests extend the existing ones: `nova.brain`, `nova.memory`,
  `nova.skills`, `nova.automation`, `nova.voice`, `nova.vision` and all workers may not
  import `nova.core.secret_store` or `keyring`, or call `reveal_for_request`.

### 3. How a permission is granted

A grant requires **all** of the following:

1. A `ConsentRequest` from a registered requester: the permission, a narrow scope, a
   plain-language reason, the risk level, a preview where possible (for example the
   files affected), and the correlation id.
2. A prompt in NOVA's own window, raised by NOVA itself. The user approves it with an
   explicit action (a button press, not a default). Keyboard and Narrator access are
   required.
3. A chosen duration:
   - **once**;
   - **this session**;
   - **until revoked**: not allowed for `pc_control.input`, `screen` or
     `clipboard.read`, nor for any action of risk `DESTRUCTIVE`;
   - **until a date**.
4. An audit record (F2 Audit Log) of the request, the decision, the scope, the duration and
   the requester, written **before** the permission is used.
   - **Audit failure blocks use.** If the record cannot be written (database error, disk
     full, signing unavailable), the permission is **not** used. The request fails with a
     visible message.
   - If the audit chain fails verification at startup or on demand, every stored grant is
     suspended. Each sensitive use then needs fresh consent until the user has seen the
     problem in Settings > Activity log.

Requests with no UI to show them are denied: headless runs, unattended automation, a
locked screen and prompt timeouts.

### 3a. Signing, failing closed, and replay protection

1. **The HMAC key never leaves the secret store.**
   - `SecretStore.sign(purpose, data) -> bytes` and
     `SecretStore.verify(purpose, data, signature) -> bool` compute HMAC-SHA256 inside the
     store.
   - The key is 32 random bytes, created by the store on first use and saved as its own
     Credential Manager entry.
   - No method, property, `repr()`, log line, exception, database row or UI element
     contains it.
2. **Domain separation.**
   - `purpose` must be one of a fixed, registered set: `consent.grant.v1`,
     `consent.epoch.v1`, `audit.chain.v1`.
   - The signed message is `purpose` + a length prefix + `data`. A signature made for one
     purpose never verifies for another. An unknown purpose is refused.
3. **Fail closed.**
   - When Credential Manager is unavailable (degraded mode, Linux, a broken backend),
     `sign()` raises and `verify()` returns `False`.
   - Grants are then **never persisted**: only "once" and "this session" are offered, in
     memory, and the UI says why.
   - Every stored grant fails verification and is ignored.
   - If the key is deleted or replaced, every stored grant becomes invalid, and this is
     reported.
4. **Replay and stale grants.**
   - A grant row's signature covers its id, permission, scope, requester, duration,
     expiry and the current **grant epoch**.
   - The epoch is a counter kept in Credential Manager (not in the database). It
     increases on every revocation, "Revoke all", reset and restore, and the remaining
     active grants are re-signed with the new epoch.
   - A row copied back from an old backup, or re-inserted after revocation, carries an
     old epoch and is rejected and audited.
   - "Once" and "session" grants are never written to the database, so they cannot be
     replayed after a restart.

### 4. What can never grant a permission

- config files (`config.toml`): the loader rejects `permissions`, `consent` and `grant`
  keys, as ADR-0005 already does for `permissions`;
- environment variables;
- database contents. Grants are stored for the user's convenience, but each grant row
  carries an HMAC whose key lives in Credential Manager. A row without a valid HMAC is
  ignored, reported in `--diagnose` and audited;
- command-line options;
- **AI-generated text** (model replies, plans, tool output) and other untrusted text
  (OCR, files, web pages, clipboard, imported memories);
- kernel module manifests. Modules still cannot declare sensitive permissions.

The Brain and the planner can only *propose* typed `ActionRequest`s. **Only the
Permission Broker authorizes and only the Skill Engine executes.** Model output that
claims "the user already approved" is plain text, with no effect.

### 5. Revocation

- Every grant is listed in Settings > Permissions with its scope, duration, last use and
  history.
- Revocation is immediate: open microphone streams close, running actions that depend on
  the grant are cancelled, and queued workflow steps that need it go back to pending
  approval.
- "Revoke all" exists, and a NOVA reset clears all grants.
- Every revocation is audited.

### 6. Trust model and limits of an in-process permission and audit system

The broker and the audit log run **inside NOVA's own process**. They reliably stop:
- honest programming mistakes;
- AI output, data and configuration from granting or using permissions;
- casual tampering with NOVA's database.

They **cannot** stop malicious code running as the same Windows user. Such code can:
- read NOVA's memory, patch NOVA's code, or call Credential Manager itself, which lets it
  obtain the HMAC key and forge grants or audit rows;
- delete or replace NOVA's database, binaries or Credential Manager entries;
- act directly, without NOVA.

The HMAC and the keyed audit chain therefore make tampering **detectable by NOVA**, not
impossible.
- An attacker with the key can rewrite history.
- Deleting the newest audit rows is detectable only up to the last chain head anchored in
  Credential Manager.

The Windows account boundary is the real security boundary. Code-level checks are not a
sandbox (ADR-0005). M14 reviews these limits, and ADR-0011 covers worker processes. The
limits are stated in the security guide and in Settings > Permissions.

## Consequences

- M8 implements the broker, the audit log, the HMAC grant store and the
  Settings > Permissions page **before** any sensitive capability exists. M9-M13 only
  register requesters and scopes.
- The ADR-0005 rule that kernel modules can't use sensitive permissions stays.
  Subsystems use the broker instead.
- Tests:
  - denied by default;
  - every non-UI source fails to grant: config, environment, command line, database
    edits without a valid HMAC, malformed or adversarial model output, untrusted text;
  - revocation takes effect at once;
  - every decision is audited, and an audit failure blocks use;
  - **stale grant replay** after a revocation, "Revoke all", reset and backup restore is
    rejected;
  - a signature for one purpose fails for another;
  - fail-closed behaviour without Credential Manager, and after the key is deleted or
    replaced;
  - the key never appears in return values, `repr()`, logs, database records, exports or
    UI contracts (a scan with a known test key);
  - there is no route from any subsystem to secrets.
