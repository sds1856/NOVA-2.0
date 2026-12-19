# ADR-0009: Chat integration (history, streaming, Stop, retry, AI services page)

- **Status:** Accepted (M7). Builds on ADR-0006 (desktop shell), ADR-0007 (AI layer) and
  ADR-0008 (cloud adapters). Supersedes ADR-0006's "the conversation is memory only and
  never reaches the backend" rule for the chat.

## Context

M4 shipped a chat window that answered nothing; M5 and M6 built an AI layer and free
cloud adapters reachable only from the console. M7 connects them under the permanent
rules: zero paid services, zero network traffic by default, keys only in Windows
Credential Manager, no fake AI answers, a Qt-free core, and a UI that reflects the real
backend.

## Decision

**Engine in the AI layer.** `nova.ai.chat.ChatEngine` (no Qt, no UI) turns one user
message into a stored, streamed reply through `AIService.reply()`. It saves the user's
message, then the reply while it streams (`streaming`, written at most once a second)
and finishes it as `complete`, `stopped` (the user pressed Stop), `interrupted` (the
connection broke or NOVA stopped) or `failed`. A reply message has one writer: an AI
service (`role = assistant`, with its id) or NOVA itself (`role = nova`: commands,
"AI is unavailable" explanations, error notes). If the router falls back mid-way, each
writer gets its own message, so no text is ever attributed to the wrong writer.

**Context.** The AI receives the earlier turns of the same conversation that an AI
answered completely, newest last, at most 20 messages and 24,000 characters (older
turns dropped first). Commands, NOVA's notes and stopped, cut-off or failed replies are
never sent.

**History.** Schema v3 adds `conversations` and `chat_messages` (STRICT, foreign keys
with cascade, role and state CHECK constraints). History is kept on this PC until the
user deletes it (one conversation, or all after an inline confirmation);
`[history] keep_days` (default 0 = keep) prunes unused conversations at start-up.
Start-up also marks replies left `streaming` by a crash or forced exit as `interrupted`.
Storage refuses to save a message containing a registered secret.

**Keys never enter the chat.** A message containing a saved key or anything shaped
like one (`sk-`, `gsk_`, `AIza`, tokens, private-key blocks) is refused before it is sent
or saved, with an explanation pointing to Settings > AI services.

**Threads.** The window never runs AI work. `ChatRuntime` (`nova.runtime`) takes
commands on the GUI thread, hands them to the kernel's event loop with
`KernelThread.call_soon` (`loop.call_soon_threadsafe`) and runs each reply as a
supervised task (`kernel.supervisor.spawn`). Updates go to listeners on the kernel
thread; the UI's `ChatBridge` re-emits them as a Qt signal, so widgets are touched only
on the GUI thread. A text update carries the whole reply so far (idempotent: a
conversation opened mid-reply shows the right text), and the runtime's live copy is
overlaid when a conversation is read while a reply streams.

**Stop, retry, one at a time.** Stop cancels the reply's task after marking it as the
user's choice: the part received is kept as `stopped`. Cancellation from shutdown marks
it `interrupted`. Retry answers the conversation's last question again, without storing
the question twice, only when the user presses it; NOVA never retries a reply by
itself. A conversation has at most one reply in progress; sending, retrying or deleting
is refused (with a reason) meanwhile.

**AI services page.** Settings > AI services lists the known services: on/off, order,
model, Save key / Remove key, and Check key. The order and models are saved in NOVA's
database (`ai:providers`, `ai:models`) and take precedence over `[ai]` in config.toml,
like the UI preferences (ADR-0006); a change rebuilds the router on the kernel thread
(`AIService.reconfigure`), and the old connections close once no reply is using them.
Keys go from a masked field (no copy, no context menu, emptied after every attempt)
through the backend straight to Windows Credential Manager, which stays the only
secret backend; nothing echoes a key back. Model names are validated by a trial build
that reads no key and sends nothing (so OpenRouter's free-only rule still applies).

**Network.** Unchanged defaults: nothing is contacted until a service is switched on
and has a key. Check key sends one request only when pressed and is refused with
`local_only`. The router still enforces `local_only` for chat.

**Honesty in the window.** Replies show the writer's name ("Groq", or "NOVA (not AI)"),
their state ("writing...", "stopped", "cut off", "failed"), and screen readers hear each
finished reply with its writer. With no service set up, the empty chat says so and NOVA
answers built-in commands only; nothing simulates an AI.

**Architecture guards.** The chat view model and widgets may reach NOVA only through
`nova.ui.contracts` and may not log, open a database or use the network (test). The AI
layer still imports no Qt, UI or runtime; provider names stay in `nova.ai.providers`;
only `secret_store.py` and `app.py` import the secret store (the runtime receives it as
a `KeyVault` protocol).

## Consequences

- Chat history is personal data stored unencrypted in `%LOCALAPPDATA%\NOVA\data\nova.db`
  (as the settings are); BitLocker protects it at rest. Deleting is explicit and
  immediate. This is the default chosen for M7; changing it (for example to "not saved
  by default") is a product decision for the user.
- Tests use scripted providers and a fake key vault only; no test sends a request or
  touches the real Credential Manager. Live tests stay opt-in (ADR-0008).
- A reply's text is copied once per streamed piece (whole-text updates); replies are
  small enough for this to be negligible, and it removes ordering bugs.
- Changing services while a reply streams lets that reply finish with the services it
  started with.
