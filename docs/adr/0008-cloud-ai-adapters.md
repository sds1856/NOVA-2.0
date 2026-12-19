# ADR-0008: Cloud AI adapters (Groq, Gemini, OpenRouter free tiers)

- **Status:** Accepted (M6). Follows the approved Phase 01 hybrid-AI plan and ADR-0007.

## Context

NOVA needs real AI answers without paid services, vendor lock-in or hidden traffic. Free
cloud tiers exist, but their limits, models and terms change without notice, and some
accounts can silently become paid. The core must stay independent of any one service.

## Decision

**One adapter, data-only presets.** Groq, Gemini (through Google's compatible endpoint)
and OpenRouter all accept the common chat-completions HTTP API, so one adapter,
`nova.ai.providers.chat_completions.ChatCompletionsProvider`, serves all three. What
differs (address, default model, a model rule, the free-key page, a privacy note) is
data in `nova.ai.providers.presets`. Adding a compatible service is a new preset, not
new code. The HTTP client is `httpx` (BSD-3-Clause); no vendor SDK is used, so no
vendor library can add traffic, telemetry or paid features. Provider names exist only in
`nova.ai.providers` (an architecture test enforces this).

**Opt-in traffic.** A service is contacted only if all of these hold: it is listed in
`[ai] providers` (empty by default), its key is saved in Windows Credential Manager,
`privacy.local_only` is off, and the user asked something (or ran
`nova --test-provider`). A listed service without a key reports "not set up" and is never
contacted; the check reads Credential Manager only (at most every 30 s for the status).

**Keys.** Saved only with `nova --set-key <id>` (typed hidden) in Windows Credential
Manager under `ai/<id>`; never in config (a secret-like key there is dropped with a
warning), the database, logs or messages. The adapter reveals the key at the moment of
the request, through the existing misuse guard that allows only `nova.ai.providers.*`,
and sends it only in the `Authorization` header over HTTPS. Redirects are not followed.

**Errors.** Every HTTP status, timeout and connection failure is mapped to one of
NOVA's AI errors with a message written by NOVA; response bodies are read only to
classify (bounded to 16 KiB) and are never shown or logged, because services may echo
part of the key back.

| Answer | NOVA error | Router reaction |
|---|---|---|
| 401, 403, 400 mentioning an API key | `AuthFailedError` | paused until the key changes |
| 402 payment required | `QuotaExhaustedError` | paused; NOVA never pays |
| 404 | `ModelUnavailableError` | next service, short cooldown |
| 429 (daily allowance) | `QuotaExhaustedError` until UTC midnight | next service |
| 429 (rate) | `RateLimitedError` with `Retry-After` | next service, wait as asked |
| 5xx, read timeout | `ProviderUnavailableError` | one retry, then next service |
| connection failure | `NetworkOfflineError` | reported to the connectivity monitor |
| content filter | `ContentRejectedError` | not sent to another service |
| stream ends without its end marker | `ProviderUnavailableError` | partial reply kept, never continued elsewhere |

**No paid use.** OpenRouter models must end in `:free` (checked before sending). HTTP
402 pauses the service. The docs warn that adding a payment method (Groq) or using a
billed Google Cloud project (Gemini) can make use paid. Free limits are not promised:
the one documented stable number (OpenRouter's 50 free requests a day) is a local cap,
others can be set by the user with `daily_requests`.

**A fresh HTTP client per request.** A desktop assistant sends a few requests a minute,
so a new TLS connection is cheap, and there is no client to close across event loops or
at shutdown.

**Console first.** Until the chat window is wired (M7), `nova --ask` sends one message
and streams the reply, labelled with its writer: a service, or `NOVA, not AI`.

## Consequences

- Default NOVA still sends nothing; the CI network guard proves it for every test.
- Contract tests run the real adapter against an in-process mock; opt-in live tests
  (`LIVE_AI_TESTS=1`) use the user's saved keys and never run in CI.
- When a service renames a model, the user changes one setting; NOVA reports the 404
  clearly instead of failing silently.
- Privacy differs per service (Gemini's free tier may use messages for training); each
  listed service's note appears in `nova --diagnose` and `docs/ai-providers.md`.
