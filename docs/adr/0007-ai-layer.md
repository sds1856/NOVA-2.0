# ADR-0007: AI layer (provider interface, router, quota, offline responder)

- **Status:** Accepted (M5). Follows the approved Phase 01 hybrid-AI plan. Cloud adapters: [ADR-0008](0008-cloud-ai-adapters.md).

## Context

NOVA must answer with AI while staying free, local-first and resilient: free cloud tiers
are small and change without notice, the PC may be offline, and the user may forbid
cloud AI altogether. The core must never depend on, or special-case, any one provider.

## Decision

**One interface.** Every AI backend implements `nova.ai.provider.AIProvider`: an id,
a display name, a kind (`cloud` sends the conversation over the internet, `local` never
leaves the PC), capabilities, `chat()` (an async stream of text chunks),
`health_check()` (never raises), optional `list_models()` and `aclose()`.

**Normalized types and errors.** Adapters translate vendor formats to `ChatMessage`,
`ChatOptions` and `ChatChunk`, and every failure to one normalized error. Each error
carries the router's policy:

| Error | Retry once | Try next provider | Provider skipped (cooldown) |
|---|---|---|---|
| `RateLimitedError` | no | yes | until `retry_after` |
| `QuotaExhaustedError` | no | yes | until the provider's reset time |
| `AuthFailedError` | no | yes | until its key changes |
| `ProviderUnavailableError` | yes | yes | short, growing cooldown |
| `ModelUnavailableError` | no | yes | short, growing cooldown |
| `NetworkOfflineError` | no | yes (local providers) | none: connectivity decides |
| `ContentRejectedError` | no | **no** | none |

A refused message is not shopped around to other providers. A reply that fails part-way
keeps the part received (`ReplyInterruptedError`) and is never silently continued by
another provider; the user decides whether to retry.

**Router** (M5.2). An ordered fallback chain from configuration; a per-provider circuit
breaker; one retry with backoff for transient errors, then the next provider; no silent
retry loops. With `privacy.local_only = true` the router never calls a `cloud` provider.
Real network failures and successes are reported to the connectivity monitor. Cloud
providers are skipped as "offline" only while the monitor actively checks (targets
configured) and says OFFLINE, because its probes later clear that state; without checks
(the default) one failed request must not lock cloud AI out, so each provider's own
cooldown handles it.

**Quota tracker** (M5.3). Counts requests per provider per day in the local database,
so NOVA can switch provider before a hard free-tier limit; each provider's counter
resets on its own schedule.

**Offline Responder** (M5.4). Rule-based, no AI, always available: built-in commands
(`/help`, `/status`, `/time`, ...) work offline, and any other message gets a clear "AI
is unavailable" answer saying why. It never pretends to be an AI.

**AI service** (M5.5). `nova.ai.service.AIService` is the one entry point: a command
goes to the Offline Responder (never to a provider), any other message to the router,
and "no provider can answer" becomes the Offline Responder's explanation. Each reply
part names its writer (a provider id, or `None` for NOVA itself). The service reports
its health as the `ai` entry in the status panel and `nova --diagnose`. M5 configures no
provider: the cloud adapters (M6) and their `[ai]` settings come next.

**Placement.** `nova.ai` is a core component (the module name `ai` is reserved). It
imports the core only: never Qt, the UI, the runtime or feature modules. Provider names
appear only in `nova.ai.providers`; secrets are read only there (to build a request's
authorization), never logged, never shown. The scripted provider used by the tests is a
test double and is not part of NOVA.

## Consequences

- NOVA starts and runs with zero providers configured: chat then answers from the
  Offline Responder, and the status says why.
- M5 adds no network code and no dependency; adapters (M6) add `httpx`.
- Message text is the user's private data: `repr()` of a message or chunk shows only
  its length, and the AI layer never logs message text.
