# ADR-0013: AI Brain (BrainService, labels, intent and planner contracts, model selection)

- **Status:** Proposed (M8.1). Awaits the owner's acceptance. Builds on ADR-0007 (AI
  layer), ADR-0008 (cloud adapters) and ADR-0009 (chat integration), and depends on
  ADR-0010 (consent), ADR-0011 (worker network) and ADR-0014 (model management).
- **Plan:** [M8 implementation plan](../roadmap/M8-IMPLEMENTATION-PLAN.md), steps M8.5-M8.9.

## Context

M5-M7 built an AI layer (router, fallback, quota, offline responder), free cloud
adapters and a chat that streams and stores replies. Every reply today comes from a
cloud service the user switched on, or from NOVA itself. M8 adds an optional local model
and a "brain" in front of the AI layer: one entry point that decides what kind of request
the user made, builds a context that fits the model, and can propose (never run) actions.

The permanent rules still apply: no paid services, no network traffic unless the user
set it up, keys only in Windows Credential Manager, no fake AI answers, and a Qt-free
core.

## Decision

### 1. One entry point, wrapping the AI layer

`nova.brain.service.BrainService` is the single entry point for the chat window and,
later, voice and automation. It **wraps** `AIService`; it does not replace the router,
the fallback chain, the circuit breaker or the quota tracker. `ChatEngine` keeps history,
streaming, Stop and Retry (ADR-0009) and asks the BrainService for each reply.

`nova.brain` imports no Qt, UI or runtime code, never imports `nova.core.secret_store` or
`keyring`, and never starts a process (architecture tests).

### 2. Model selection

- **Per task class:** `intent`, `chat`, `plan`, `summarise` (and `embed` later).
- **Limits:** `privacy.local_only`, the Resource Governor (F3), and the order the user
  chose in Settings. A local model is allowed under `local_only`; a cloud model is not.
- **No automatic cloud:** a cloud model is never chosen when the user is `local_only`,
  offline, or has no key saved for it. Intent classification is never sent to a cloud
  model.
- **No default local model in code.** Qwen3-1.7B and Qwen3-4B are benchmarked on the
  owner's PC first (M8.5, protocol in the plan's section 8). The owner chooses the
  default after reviewing the results. Until then, local AI shows as "not set up". The
  4B model is never mandatory; the 1.7B model stays a supported fallback.
- **Fallback** goes through the existing router chain and ends at the offline responder,
  which is labelled "NOVA (not AI)".

### 3. Local provider

The local model runs in `llama-server` (llama.cpp, MIT), a pinned binary started by the
Process Supervisor (ADR-0011) and reached through the existing OpenAI-compatible adapter
with `ProviderKind.LOCAL`:

- **Address:** only the literal `http://127.0.0.1:<port>` with a port of 1024-65535, no
  user or password, no path, query or fragment. Host names (including `localhost`), any
  other address, `0.0.0.0` and all IPv6 are refused. Cloud endpoints stay https-only.
- **At connect time:** no proxy settings (`trust_env=False`), no redirects, the real peer
  address must be `127.0.0.1:<port>`, and the listening socket must belong to NOVA's own
  `llama-server` process.
- **Key:** a random per-start API key generated in memory by `nova.ai.providers.local`,
  never stored, rotated on every start. The secret store's approved-caller list is not
  widened.

### 4. Context Manager

`nova.brain.context` replaces the fixed limits of ADR-0009 (20 messages, 24,000
characters) with a token budget:

```
context window
  - system and safety instructions (pinned, measured exactly)
  - response reserve (max_tokens for the task class)
  - action schemas (intent and plan calls only)
  - safety margin (5 % of the window)
  = room for the current message, then history (newest first), then optional context
```

- **Counting:** the model's own tokenizer first (`llama-server`'s `/tokenize` for the
  local model); otherwise an upper bound of UTF-8 bytes plus per-message overhead. There
  is no characters-per-token guess.
- **Nothing important is cut silently:** if the system and safety instructions don't fit,
  or the current message is too long, the request is **refused** with a visible reason.
  Dropped history turns are replaced by a visible note that is also sent to the model.
- **Untrusted text** (F8) goes only into delimited user-role blocks, never into the system
  message. Key-shaped text is dropped with a note (the M7 detector).

### 5. Intent Router

Order: command words, then deterministic rules, then the **local** model with a JSON
schema (`{intent, slots, confidence}`), then a fallback to chat or a clarifying question.
With no local model, rules only. Malformed or low-confidence model output falls back to
chat; it never creates an action or a permission.

### 6. Planner: proposals only

`nova.brain.planner` turns a task into at most 8 `ActionRequest`s (F6), validated
strictly against the action schemas. Invalid output is rejected and reported, never
"repaired". **No action executor exists in M8**; the registry holds declarations only
(architecture test). The user sees "Plan (not executed)". In M11 every proposed action
is checked again by the Permission Broker (ADR-0010) before anything can run.

### 7. Labels and history

`ReplyPart` and `chat_messages` (schema v4) gain `ai_kind` (`local` or `cloud`) and
`model`. The window shows "Local AI · `<model>`", "Cloud AI · `<service>`" or "NOVA (not
AI)", and the labels survive a restart.

## Consequences

- One place decides how each request is answered, and the user always sees who answered.
- The local model adds a child process, RAM use and a download; all of them are optional
  and need the user's approval (ADR-0014).
- Token counting depends on the model; the fallback is conservative and leaves less room
  for history, especially in Hindi (Devanagari uses 3 bytes per character).
- The planner is useful only once M11 adds executors; until then it shows plans only.

## Tests

The plan's section 9 lists them. In short: the strict local address rules and socket
checks (S21-S26), the budget with Hindi, Hinglish, code and long context on both
tokenizer paths, safety text that doesn't fit (refused, not cut), intent fixtures (at
least 100 English and 30 Hindi/Hinglish), malformed model output (S27-S29), labels after
a restart, and the architecture rules above.
