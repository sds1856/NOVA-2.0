# ADR-0003: Privacy-first connectivity monitoring

- **Status:** Accepted (M2)

## Context

NOVA must keep working offline and show whether AI providers are reachable. The Phase 01
promise is that **NOVA makes no network calls except to AI providers the user
configured**. Pinging a public server (a DNS resolver, a search engine) would break that
promise and tell a third party when this PC is online.

## Decision

- **Default: no targets, state `UNKNOWN`, zero network traffic.** No public probe hosts,
  ever, and no background task is started.
- **Probes only to explicitly configured targets** (`[connectivity] targets`), and from
  M6 automatically to the hosts of the providers the user configured. A probe is a plain
  TCP connect to `host:port` (default 443) with a timeout; no data is sent.
- Timing: every 30 s while online; while offline, exponential backoff 5 s, 10 s, 20 s ...
  up to 60 s; immediate re-check on request (e.g. a "retry" button).
- **Passive signals:** from M5 the AI router reports real network failures and successes,
  so the state changes without waiting for the next probe.
- Targets must be `host`, `host:port` or `[ipv6]:port`; URLs are rejected.
- The monitor can never crash NOVA: probe and listener errors are caught and logged.
- It runs on asyncio with no Qt dependency; M3 forwards changes to the event bus, M4 runs
  it in the Qt event loop.

## Consequences

- Until providers are configured, NOVA cannot tell online from offline. Nothing in NOVA
  needs the internet before then, so nothing is lost.
- Tests include a network guard that fails any test making a non-loopback connection or
  DNS lookup, and a test proving the default startup and `--diagnose` open no connections.
