# ADR-0004: Kernel, event bus, module lifecycle and bounded exit

- **Status:** Accepted (M3)

## Context

NOVA's features (chat, voice, memory, vision, PC control) arrive as separate modules in
later milestones. They need one place that starts and stops them in a safe order, lets
them talk without importing each other, and never lets one broken module hang or crash
the app. The core must stay independent of AI providers and of Qt.

## Decision

### Kernel

`nova.core.kernel.Kernel` owns four parts, all on one asyncio event loop:

| Part | File | Job |
|---|---|---|
| Task supervisor | `core/tasks.py` | every background task and blocking call, with an owner |
| Event bus | `core/events.py` | publish/subscribe between modules and the kernel |
| Service registry | `core/registry.py` | typed services that modules share |
| Module manager | `core/module_manager.py` | validation, order, lifecycle, restarts, on/off |

Start order: supervisor (+ loop-lag watchdog), bus, registry, modules in dependency
order, then the connectivity bridge (`connectivity.changed` events; the monitor still
sends **no traffic** unless targets are configured, see ADR-0003), then `kernel.started`.

### Modules

- NOVA runs **only its own built-in modules**, listed explicitly in
  `nova/modules/builtin.py`. No plugin discovery, no dynamic imports, no third-party
  modules (enforced by architecture tests).
- Validation happens before anything starts: manifest problems, duplicate names,
  permissions (ADR-0005), missing dependencies, dependency cycles and service
  declarations. An invalid module is `FAILED` and never instantiated; modules that need
  it are `BLOCKED`.
- Order: a deterministic topological order (alphabetical among equals). Modules start
  one at a time and stop in reverse order.
- Each hook (`setup`, `start`, `stop`, `teardown`) runs as its own supervised task with
  a timeout, so a hook that hangs, or even ignores cancellation, cannot stall the kernel.
- Restart policy (runtime crashes of a module's background task only): `never`, or
  `on_failure` with 1 s, 2 s, 4 s backoff and at most `max_restarts` per
  `restart_window_s` (default 3 per 60 s). Each start creates a fresh instance.
- On/off: the user's saved choice in the database (`kernel:module_enabled:<name>`) wins
  over `[modules.<name>] enabled` in config, which wins over the module's default.

### Event bus

- One bounded queue (`[kernel] event_queue_size`, default 1000) and one consumer task per
  subscription: a slow subscriber never delays the publisher or anyone else.
- **Overflow:** the new event is dropped for the full subscriber only. Every drop is
  counted (`nova --diagnose` shows them); a WARNING is logged when a burst of drops
  starts and an INFO line with the total when the queue is back to half full. Drops are
  never published as events (that could feed back into the overflow).
- Handlers have a timeout; after `handler_failure_limit` consecutive failures the
  subscription is removed (and logged).
- `kernel`, `module`, `connectivity` and `health` topics are reserved for the kernel.
- Payloads are read-only copies; secret objects are refused anywhere inside them, and
  payloads are never logged.

### Bounded shutdown

`Kernel.stop()` is idempotent and bounded by `[kernel] shutdown_timeout_s` (default
15 s): publish `kernel.stopping` -> stop modules in reverse -> drain events -> stop the
connectivity monitor -> close the bus and cancel every remaining task -> wait for busy
worker threads until the deadline. The `ShutdownSummary` lists hook problems, tasks that
refused to stop (name, owner, age, source line) and worker threads still running.

`nova --run` closes its event loop with a bounded wait: unlike `asyncio.run()`, a task
that ignores cancellation is abandoned after 1 s instead of hanging the exit.

Signals: Ctrl+C (SIGINT), SIGTERM and Ctrl+Break (SIGBREAK, Windows) request a graceful
shutdown. The signal handler only schedules work on the event loop (no logging, no
locks: it can interrupt code that holds a lock). After the first Ctrl+C the handler
restores Python's default SIGINT handler, so a second Ctrl+C raises `KeyboardInterrupt`:
`nova --run` stops waiting, still closes storage and the log, prints
`NOVA 2.0 interrupted.` and exits with **130** (128 + SIGINT, the shell convention).
Repeated SIGTERM or Ctrl+Break are ignored; the shutdown is bounded anyway. A second
Ctrl+C never triggers the `os._exit()` path below (the deadline has not passed); if a
worker thread is stuck in a call that never returns, Python still waits for it at exit,
so the bounded way out in that case is to let the first shutdown reach its deadline.

`nova --run` exit codes: **0** clean shutdown; **1** stopped with problems (module failed,
hook timeout, task refused to stop, forced exit); **2** data folder unusable; **130**
second Ctrl+C during shutdown. This extends the original M3 acceptance criterion
("0 when clean, 1 on problems") with the two cases it did not cover; the meaning of 0 and
1 is unchanged.

### The `os._exit()` rule

Python cannot stop a thread. A worker thread that never returns (for example blocked in
a driver call) is non-daemon, so Python would wait for it **forever** at exit. For that
case only, `nova.app.run_headless` uses `os._exit()`:

1. **Only after the shutdown deadline**: the kernel has waited for busy worker threads
   until `shutdown_timeout_s` expired.
2. **Only when confirmed**: after the event loop has closed, the bootstrap re-checks that
   at least one non-daemon worker thread is still alive. A stuck *task* never triggers
   it (tasks are abandoned when the loop closes).
3. **Data first**: storage is closed (waiting at most 2 s if the stuck thread holds the
   database; every write is already its own committed SQLite transaction, so committed
   data is safe either way), then the log is flushed and closed, then stdout/stderr are
   flushed. Only then `os._exit(1)`.
4. It is logged as `FORCED EXIT` with the thread names, and exit code 1 says "problems".

The kernel itself never calls `os._exit`; an architecture test allows it only in
`nova/app.py`. Subprocess tests on Linux (SIGINT, SIGTERM) and Windows CI (Ctrl+Break)
check bounded exit times, that data written at start and during shutdown is in the
database with an `ok` integrity check, that `FORCED EXIT` appears only in the stuck-thread
scenario, and (with an `atexit` marker) that `os._exit` ran only there.

### Trust model

Every check in the kernel (scoped services, reserved topics, namespaced storage,
permissions) is an **in-process misuse guard, not a security boundary** or sandbox:
Python code in the same process can bypass any of them. They catch honest mistakes and
make intent visible; safety against malicious code comes from loading only NOVA's own
reviewed modules (ADR-0005).

## Consequences

- One broken module cannot stop NOVA from starting or exiting, and every problem is
  reported instead of hidden.
- Modules can be added in later milestones without changing the core.
- A blocking call in a module must use `ctx.run_blocking()`; the watchdog warns when the
  event loop is blocked longer than `loop_lag_warning_ms`.
