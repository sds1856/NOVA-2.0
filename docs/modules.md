# Writing a NOVA module

NOVA runs only its own built-in modules (no third-party plugins). This guide is for
contributors adding one. Background: ADR-0004 (kernel) and ADR-0005 (permissions).

## Minimal module

```python
# src/nova/modules/greeter/__init__.py
from nova.core.events import Event
from nova.core.module import Module, ModuleContext, ModuleManifest


class Greeter(Module):
    manifest = ModuleManifest(
        "greeter",
        description="Answers greeting events",
        permissions=("storage.own",),
    )

    async def setup(self, ctx: ModuleContext) -> None:
        self.ctx = ctx
        ctx.bus.subscribe("greeter.hello", self.on_hello)

    async def start(self) -> None:
        count = await self.ctx.storage.get("starts", 0)
        await self.ctx.storage.set("starts", count + 1)

    async def stop(self) -> None:
        await self.ctx.storage.set("clean_stop", True)

    async def on_hello(self, event: Event) -> None:
        self.ctx.bus.publish("greeter.reply", {"text": "hello"})
```

Then add it to `BUILTIN_MODULES` in `src/nova/modules/builtin.py`.

## Lifecycle

`setup(ctx)` -> `start()` -> running -> `stop()` -> `teardown()`. A fresh instance is
created for every start. Every hook must be `async def`, and each has a timeout
(`[kernel] start_timeout_s` / `stop_timeout_s`). After `stop()`, the kernel cancels the
module's remaining tasks, removes its subscriptions and unregisters its services.

States: `REGISTERED`, `DISABLED`, `STARTING`, `RUNNING`, `STOPPING`, `STOPPED`,
`FAILED`, `BLOCKED` (a required module is not running).

## Manifest

| Field | Meaning |
|---|---|
| `name` | `[a-z][a-z0-9_]{0,31}`; not a reserved name (`kernel`, `core`, `health`...) |
| `requires` | modules that must be running first |
| `permissions` | see ADR-0005; reserved permissions make the module invalid |
| `provides` / `uses` | service names (`<module>.<service>`); a used service must come from a required module |
| `enabled_by_default` | default on/off (config and the user's saved choice override it) |
| `restart` | `RestartPolicy.NEVER` (default) or `ON_FAILURE` |

## What the context gives you

- `ctx.bus`: `publish(topic, payload)`, `subscribe(pattern, handler)`; patterns are an
  exact topic, `prefix.*` or `*`. You cannot publish in `kernel.*`, `module.*`,
  `connectivity.*` or `health.*`. Payloads must be plain dicts without secrets.
- `ctx.storage` (needs `storage.own`): async `get`, `set`, `delete`, `keys` in your own
  namespace. Values are JSON, at most 64 KiB.
- `ctx.services`: `register(key, obj)` for services you `provide`; `get(key)` for
  services you `use`. Keys are `ServiceKey("greeter.api", GreeterApi)`.
- `ctx.spawn(coro, name)`: a supervised background task. If it crashes, the module is
  stopped and marked `FAILED` (or restarted with `ON_FAILURE`).
- `ctx.run_blocking(func, *args, name=...)`: blocking work on the worker pool. Never
  block the event loop; the watchdog warns about it.
- `ctx.options`: read-only options from `[modules.<name>.options]` in `config.toml`.
- `ctx.logger`: a logger named `nova.modules.<name>`. Never log message content or
  secrets.

## Rules (checked by tests)

- Import only `nova.core.module`, `nova.core.events`, `nova.core.registry`,
  `nova.core.permissions` and `nova.core.errors` from NOVA, plus your own package.
- Never import another module, `sqlite3`, `socket`, `subprocess`, `ctypes`, `keyring`,
  storage, the secret store, `nova.ai` or `nova.ui`.
- Never touch private attributes (`ctx._something`).
- No dynamic imports, `exec` or `eval`.
- Never create tasks with `asyncio.create_task`; use `ctx.spawn`.

These checks are misuse guards, not a sandbox (ADR-0005).

## Testing a module

See `tests/fixtures/modules.py` for examples, including deliberately broken modules,
and `tests/unit/test_module_manager.py` for how they are driven.
