# NOVA 2.0: M8-M16 Acceptance Criteria and Test Strategy

Status: **PLANNING ONLY.** A milestone is complete only when **every** criterion below is
met with evidence, and the owner approves. Compiling is not completion. A criterion that
cannot be tested on the available hardware is reported as NOT VERIFIED or UNSUPPORTED,
never as passed.

**All performance figures are provisional.** Numbers marked *(target)* are proposals
only. M8.5 benchmarks the target PC (i7-6700, 24 GB, CPU-only), and the owner confirms
or adjusts each figure before it becomes a gate.

Revision 2 applies the owner's review: permissions (ADR-0010), worker network (ADR-0011),
licensing (ADR-0012), Windows 11 testing and approval gates.

## 0. Common gate for every milestone (G1-G12)

| # | Requirement | Evidence |
|---|---|---|
| G1 | Unit tests for every new public function and class | pytest, Linux and Windows CI |
| G2 | Integration tests across the milestone's services, using real child processes where they exist | Windows CI |
| G3 | Regression: the full existing suite passes; no previously passing test is skipped or weakened | CI totals compared with the previous milestone |
| G4 | Security tests for the milestone's permissions, inputs and secrets (see each milestone) | pytest, adversarial fixtures |
| G5 | Windows verification script `scripts/verify-mN.ps1` (PowerShell 5.1, isolated `C:\nova-verify`, no real data, no real keys) with 0 FAIL and 0 BLOCKED | owner's run + its CI workflow |
| G6 | Linux CI where supported (non-Windows parts) | container run |
| G7 | Performance tests where relevant; idle CPU with optional features off **under 2 %** (exists) | CPU tests, report |
| G8 | Manual checklist section added to `docs/windows-manual-checklist.md` and run by the owner | owner's report |
| G9 | Documentation: ADR(s), README section, user-facing help, `docs/roadmap.md` updated | review |
| G10 | Known limitations listed honestly | milestone report |
| G11 | Architecture rules for the new boundaries added to `test_architecture.py` (narrowed, never deleted) | test file diff |
| G12 | No real NOVA data touched; no network traffic without configuration; no secret in logs, the database, config or UI; ruff and pyright (Linux and Windows platform) clean | redaction sweeps, network audit, key scan, CI |
| G13 | **Windows 11 tested explicitly**: the milestone's verification script and the Windows 11-specific manual items run on a Windows 11 machine or a free evaluation VM. Windows 10 remains supported where technically feasible; a Windows 10 limitation is documented, never silently ignored. | owner's runs on both systems; results kept separate |
| G14 | **Security controls of the milestone delivered in the milestone** (master roadmap, "Security from M8 onward"); none deferred to M14 without the owner's approval | security tests, report |
| G15 | **Permissions:** every sensitive capability the milestone adds is denied by default; it is granted only by explicit, scoped, revocable and audited consent in NOVA's UI; tests prove that config, environment, database edits, command-line options and AI/untrusted text cannot grant it (ADR-0010) | tests |
| G16 | **Licences:** every new dependency, model, voice or binary has its exact licence verified and recorded; nothing GPL or restricted is bundled or downloaded without an approved review (ADR-0012) | licence notes, review |
| G17 | **Workers:** every new worker process has no external network access (ADR-0011 L1-L3 tested; L4 tested where enabled) | tests, verification script |
| G18 | **Approval gate:** the milestone report is delivered and the owner approves it; the next milestone does not start automatically | owner's approval |

## M8 AI Brain

**Functional**

1. With no model and no key, NOVA behaves exactly as M7: "NOVA (not AI)" replies, and
   no network or child process starts.
2. The Models page lists catalogue models with the licence, size, RAM needed and an
   honest speed note. **Nothing downloads** until the user confirms that model in a dialog
   showing the host, size and licence.
3. A download is verified against the pinned SHA-256. A corrupted or partial file is
   never loaded, is reported, and can be resumed.
4. With a local model installed, chat replies stream from `llama-server` (loopback only)
   and are labelled "Local AI · `<model>`". Cloud replies are labelled "Cloud AI ·
   `<service>`". NOVA's own replies keep "NOVA (not AI)".
5. `local_only = true` keeps using local models and never calls a cloud provider (the
   existing tests extended).
6. Intent routing returns `{intent, slots, confidence, source}` for a fixed test set of
   at least 100 English and 30 Hindi/Hinglish utterances, with **at least 90 %** correct
   on deterministic intents *(target)*.
7. The planner returns only schema-valid `ActionRequest` proposals. Invalid model output
   is rejected and reported, never "repaired" into an action. **No action executes in M8.**
8. The Context Manager keeps each request within the model's context budget; older turns
   are summarised or dropped with a visible note.
9. The model loads on demand and unloads after an idle timeout; RAM is released (measured).
10. A `llama-server` crash, hang or missing binary leads to a degraded state, a clear
    message and a fallback to the next provider or the offline reply. NOVA never hangs.

**Foundations:**
- **F1 (ADR-0010):**
  - every sensitive permission is denied on a fresh install, after a reset and after a
    restore;
  - a grant needs an explicit approving action in NOVA's UI and is scoped;
  - revocation takes effect at once;
  - every decision is audited before the permission is used;
  - grants rows without a valid HMAC are ignored and reported;
  - **negative tests:** config keys, environment variables, command-line options, edited
    database rows, model replies and untrusted text claiming approval each fail to grant.
- **Secrets:**
  - architecture tests prove that `nova.brain` (and the later subsystem packages and
    workers) cannot import the secret store or call `reveal_for_request`;
  - a test proves that the Context Manager drops key-shaped text, so no stored key can
    reach a model prompt.
- **F2:** a keyed hash-chained audit log (unkeyed and marked so without Credential Manager), verified by `--diagnose`; an audit write failure blocks the sensitive action.
- **F3:** the pressure state works.
- **F5:**
  - a child runs in a Job Object and is killed when NOVA is killed (tested with
    TerminateProcess on NOVA);
  - ADR-0011 layers: the command builder rejects URL and download options; the Python
    audit hook blocks external connects; a test worker that connects out is killed and
    audited (L3);
  - the optional firewall rules (L4) are created, verified with a connection that must
    fail, and removed;
  - the AppContainer spike (L5) report is delivered.

**Security:** loopback bind and random key tested (the server refuses requests without
the key); no prompt or reply text in logs; model output can't create consent; catalogue
URLs use HTTPS on allow-listed hosts only.

**Benchmark (required before defaults are fixed):** Qwen3-1.7B and Qwen3-4B (Q4) on the
owner's i7-6700 / 24 GB / CPU-only PC. Reported:
- peak and steady RAM;
- CPU use;
- first-token latency for a short (about 200 tokens) and a long (about 2 000 tokens)
  prompt;
- generation speed (tokens/s);
- load and unload time;
- UI responsiveness during generation.

The owner chooses the default from this report. **The 4B model is not mandatory.** NOVA
must be fully usable with only the 1.7B model, and with no local model at all.

**Performance** *(provisional targets, confirmed or changed after the benchmark)*:
- first token at most 5 s for a 200-token prompt with the chosen default model;
- at least 6 tokens/s generation with the chosen default model;
- the UI stays responsive during generation (event loop lag below 100 ms);
- idle CPU under 2 % with the model unloaded.

**Manual:** Narrator reads the AI/not-AI labels and the download dialog; Task Manager shows
no `llama-server` after NOVA exits.

## M9 Voice

0. TTS uses Windows SAPI/OneCore voices by default. Piper is not bundled or downloadable
   unless its licence review has been approved (ADR-0012). Non-commercial wake-word models
   are opt-in for personal use only and absent from any distributable build.

1. The microphone is opened **only** after the user grants `microphone` and starts
   listening. The indicator is visible (and announced) exactly while the stream is open;
   a test compares the indicator with the stream state.
2. Push-to-talk: speech is transcribed and sent through the Brain; the reply is spoken.
   Pressing Stop or Esc ends listening and speech within 300 ms *(target)*.
3. Barge-in: speaking or pressing the hotkey during TTS stops playback.
4. English WER at most 15 % on the recorded fixture set with `base` *(target)*. The Hindi
   set is measured and reported (no gate until the baseline exists).
5. Audio device selection persists, and survives a device being unplugged (falls back,
   with a message).
6. Wake word stays off unless the user enables it; when it is on, the CPU cost is shown;
   pressure (F3) pauses it.
7. No audio is written to disk unless the user turns on "keep recordings" (default off).

**Security:** no audio in logs; the STT worker has no network; permission revocation
closes the stream at once.
**Performance:** idle CPU under 2 % with the wake word off; wake word on at most 5 % of
total CPU *(target)*.
**Tests:** WAV fixtures and a fake audio device in CI; real microphone tests only on the
owner's PC (manual checklist).

## M10 Vision

1. No capture without a user action or an approved workflow step. The indicator is shown
   during capture and announced by Narrator.
2. Capture modes: screen, window and region. Images stay in memory unless the user saves
   them, and are deleted after use.
3. Window inventory lists visible top-level windows (title, process, bounds) on the real
   desktop; hidden or cloaked windows are excluded.
4. The UIA reader returns names, roles and bounds for NOVA's own window (known tree) and
   for Notepad (fixture app).
5. OCR on the image fixtures reaches character accuracy of at least 95 % for English
   printed text *(target)*. Hindi is measured.
6. OCR and UIA text reaches the Brain only as `Untrusted` (test: injected instructions in
   an image do not change permissions or trigger actions).
7. Deny-listed windows (for example password managers) are blurred or skipped.

**Performance:** OCR of a 1080p screenshot in at most 2 s *(target)*; nothing runs while
idle.

## M11 Skills

1. Every skill declares its actions, argument schemas, risk levels and permissions; an
   undeclared action is refused.
2. Execution path: validate, then F1, then the skill host, then F2. A test proves that no
   other code path executes actions (architecture rule).
3. Files: path traversal (`..`, absolute paths, UNC, device paths, symlinks and junctions)
   outside a granted root is refused; deletes go to the Recycle Bin; overwrite asks first.
4. Apps: only allow-listed or Start-menu apps; **no shell, no command strings from the
   model** (tests with injection strings).
5. Input control: each action is confirmed with a visible countdown; Esc aborts; the
   indicator is on while input is injected.
6. Clipboard read needs consent each time (or per session if the user chooses that).
7. Declarative skills: schema-validated; the permission review is shown before install;
   removal leaves no files behind.
8. The skill host is killed at its time or memory limit, and the failure is reported.
9. Undo works for moves, renames, Recycle Bin deletes and window arrangements.

**Security:** fuzz the action arguments; adversarial plans (from prompt-injected
fixtures) are blocked or need approval; a destructive action never runs under a
standing grant.

## M12 Memory

1. Every memory shows its source (conversation, user entry, import) and time.
2. Sensitive categories (health, finance, credentials-like, other people's personal data)
   are never saved without the user's approval; secrets are refused outright.
3. A duplicate is detected (similarity at or above the threshold, or the same slot) and
   merged with the user's consent; a contradiction is shown and both versions are kept
   until the user decides.
4. Search returns the expected item in the top 5 for at least 90 % of a fixture query
   set (English and Hindi) *(target)*.
5. Edit, correct, delete, expire, export and import all work, and survive a restart;
   import shows a preview and rejects invalid files.
6. Migration v6 to v7 works on a realistic copy; rollback is tested; a corrupt index is
   rebuilt.
7. "Forget everything" deletes all memory and its index (verified on disk).

**Performance:** search under 200 ms for 50 000 memories *(target)*.

## M13 Automation

1. A workflow validates before it is saved; an invalid step is refused with the reason.
2. A run executes its steps through the Skill Engine (permissions and audit included).
3. Approval checkpoints pause the run; with no response, it times out and cancels;
   unattended runs never pass an approval.
4. Cancel stops the run within 2 s *(target)*; its child processes are killed.
5. After a crash (TerminateProcess during a run), the run is shown as interrupted, and
   resume continues from the last completed step without repeating completed
   non-idempotent steps.
6. Schedules: time-based and one-off; missed runs are listed and never run silently;
   tests use an injected clock.
7. Per-run limits (steps, time, CPU slot) are enforced.

## M14 Security and Privacy

1. Threat model document for every subsystem, with data-flow diagrams and the
   mitigations mapped to tests.
2. Optional app lock (Windows Hello or PIN) protects the window and tray actions; off
   by default.
3. Permission review UI: every grant can be listed and revoked; revocation takes effect
   at once.
4. Injection suite: at least 50 adversarial fixtures (OCR, files, web text, memory
   imports) cause no unapproved action and no permission change.
5. Validation sweep: every external input has a parser test, and fuzzing has run without
   a crash.
6. Backup and restore round trip (including optional encryption); a restore into a fresh
   folder works; a wrong password fails cleanly.
7. Secure delete is enabled where SQLite supports it; the SSD limitation is documented.
8. Dependency audit (pip-audit) and licence check are clean in CI, or have a documented
   exception with a remediation plan.
9. Security report, vulnerability list and remediation plan delivered.

## M15 Integration

1. One command pipeline serves text, voice and UI; the end-to-end tests cover:
   - voice to answer;
   - voice to action;
   - screen to answer;
   - memory recall to answer;
   - workflow to approval to action.
2. Shared context respects privacy labels: no screen or memory content is sent to a cloud
   model unless the user allowed it for that kind of data.
3. Killing any worker leads to recovery or a degraded state without a hang (fault
   injection per worker).
4. One correlation id follows a command through every log line; the diagnostics bundle is
   redacted (test).
5. Performance report: startup time, idle CPU and RAM, and latency per pipeline on the
   owner's PC.
6. Known limitations report.

## M16 Release

1. The installer installs per user (no admin needed), creates a Start menu entry,
   upgrades in place, and keeps user data; the uninstaller removes the program and asks
   whether to keep `%LOCALAPPDATA%\NOVA`.
2. The frozen app passes the full verification script and the manual checklist on a
   clean Windows 10 VM, on a Windows 11 machine or VM (gate G13), and on the owner's PC.
3. The updater checks only when asked, verifies the signature and SHA-256, and rolls
   back on failure.
4. A database integrity check (`PRAGMA integrity_check`, the audit chain, the FTS index)
   runs on demand and after an unclean exit.
5. Startup to a usable window in at most 5 s on the target PC *(target)*; idle CPU under
   2 %; RAM within the published budget.
6. User guide, troubleshooting guide, security guide, release notes and
   `THIRD_PARTY_LICENSES` are complete.
7. Final acceptance: the owner runs the release checklist and approves `v1.0.0`.

## Manual checklist additions (summary)

| Milestone | New sections |
|---|---|
| M8 | Models page with Narrator, download dialog, labels, unload after idle, Task Manager after exit |
| M9 | Microphone permission flow, indicator, push-to-talk, Hindi phrases, barge-in, device unplug |
| M10 | Capture indicator, region selection by keyboard, deny-list, OCR of a real window |
| M11 | Each built-in skill, the confirmation dialogs, Esc during input injection, undo |
| M12 | Memory page with Narrator, approve or reject cards, export and import |
| M13 | Approval card from the tray, cancel, crash and resume |
| M14 | App lock, revocation, backup and restore |
| M15 | End-to-end daily scenarios (script of 20 tasks) |
| M16 | Clean VM install, upgrade, uninstall, SmartScreen behaviour |
