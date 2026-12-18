# ADR-0010: Consent-gated permissions and the Permission Broker

- **Status:** Proposed (M8-M16 planning, branch `m8-m16-planning`). Takes effect only when
  the owner accepts it at the start of M8. Once accepted, it **replaces the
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
  The F1 HMAC check reaches its key through a dedicated core function and never returns
  that key to callers.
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

Requests with no UI to show them are denied: headless runs, unattended automation, a
locked screen and prompt timeouts.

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

### 6. Trust model and limits

The broker runs inside NOVA's process. Like every in-process check, it stops mistakes
and stops AI output from acting on its own. It **does not stop malicious code running
as the same Windows user**: such code could edit NOVA's files, read its memory or use
its own access. The HMAC makes database tampering detectable, not impossible. The
Windows account boundary remains the real security boundary. M14 reviews this, and
ADR-0011 covers the worker processes.

## Consequences

- M8 implements the broker, the audit log, the HMAC grant store and the
  Settings > Permissions page **before** any sensitive capability exists. M9-M13 only
  register requesters and scopes.
- The ADR-0005 rule that kernel modules can't use sensitive permissions stays.
  Subsystems use the broker instead.
- Tests: denied by default; every non-UI source fails to grant (config, environment,
  database edits without a valid HMAC, model text, untrusted text); revocation takes
  effect at once; every decision is audited; there is no route from any subsystem to
  secrets.
