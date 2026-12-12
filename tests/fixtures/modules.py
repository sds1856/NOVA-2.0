"""Test modules: well-behaved ones and deliberately broken ones.

``make_module()`` builds a scripted module for unit tests. The named classes at the end are
used by the subprocess harness (``tests/fixtures/run_harness.py``).
"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Awaitable, Callable
from typing import Any

from nova.core.module import Module, ModuleContext, ModuleManifest, RestartPolicy

Hook = Callable[[ModuleContext], Awaitable[None]]

# Released by tests (always, at teardown) so nothing outlives a test.
RELEASE = threading.Event()


def make_module(
    name: str,
    *,
    log: list[str] | None = None,
    setup: Hook | None = None,
    start: Hook | None = None,
    stop: Hook | None = None,
    teardown: Hook | None = None,
    **manifest: Any,
) -> type[Module]:
    """A module whose hooks append ``<name>.<hook>`` to ``log`` and run optional callbacks."""
    events = log if log is not None else []

    class Scripted(Module):
        instances: int = 0

        def __init__(self) -> None:
            type(self).instances += 1
            self.ctx: ModuleContext | None = None

        def _ctx(self) -> ModuleContext:
            if self.ctx is None:
                raise RuntimeError("setup() was not called")
            return self.ctx

        async def setup(self, ctx: ModuleContext) -> None:
            self.ctx = ctx
            events.append(f"{name}.setup")
            if setup is not None:
                await setup(ctx)

        async def start(self) -> None:
            events.append(f"{name}.start")
            if start is not None:
                await start(self._ctx())

        async def stop(self) -> None:
            events.append(f"{name}.stop")
            if stop is not None:
                await stop(self._ctx())

        async def teardown(self) -> None:
            events.append(f"{name}.teardown")
            if teardown is not None and self.ctx is not None:
                await teardown(self.ctx)

    Scripted.manifest = ModuleManifest(name, **manifest)
    Scripted.__qualname__ = Scripted.__name__ = f"Scripted_{name}"
    return Scripted


async def hang(ctx: ModuleContext) -> None:
    await asyncio.sleep(3600)


async def refuse_cancellation() -> None:
    """Ignores cancellation until RELEASE is set."""
    while not RELEASE.is_set():
        try:
            await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            continue


async def hang_refusing(ctx: ModuleContext) -> None:
    await refuse_cancellation()


async def boom(ctx: ModuleContext) -> None:
    raise RuntimeError("boom")


# ---------------------------------------------------------------- harness modules


class Recorder(Module):
    """Writes to its own storage on start and on stop (proves no data is lost)."""

    manifest = ModuleManifest("recorder", permissions=("storage.own",))

    async def setup(self, ctx: ModuleContext) -> None:
        self.ctx = ctx

    async def start(self) -> None:
        await self.ctx.storage.set("started", True)
        count = await self.ctx.storage.get("runs", 0)
        await self.ctx.storage.set("runs", count + 1)

    async def stop(self) -> None:
        await self.ctx.storage.set("stopped", True)


class HangingStop(Module):
    manifest = ModuleManifest("hanging_stop")

    async def setup(self, ctx: ModuleContext) -> None:
        pass

    async def stop(self) -> None:
        await asyncio.sleep(3600)


class RefusingTask(Module):
    """Spawns a task that ignores cancellation (forever, in a subprocess)."""

    manifest = ModuleManifest("refusing_task")

    async def setup(self, ctx: ModuleContext) -> None:
        self.ctx = ctx

    async def start(self) -> None:
        self.ctx.spawn(refuse_cancellation(), "stubborn")


class StuckThread(Module):
    """Starts blocking work that never returns (in a subprocess): a stuck worker thread."""

    manifest = ModuleManifest("stuck_thread", permissions=("storage.own",))

    async def setup(self, ctx: ModuleContext) -> None:
        self.ctx = ctx

    async def start(self) -> None:
        await self.ctx.storage.set("before_stuck", True)
        self.ctx.spawn(self._block(), "blocker")

    async def _block(self) -> None:
        await self.ctx.run_blocking(RELEASE.wait, name="never_returns")


HARNESS_SCENARIOS: dict[str, tuple[type[Module], ...]] = {
    "clean": (Recorder,),
    "hanging_stop": (Recorder, HangingStop),
    "refusing_task": (Recorder, RefusingTask),
    "stuck_thread": (Recorder, StuckThread),
}

__all__ = [
    "HARNESS_SCENARIOS",
    "RELEASE",
    "RestartPolicy",
    "boom",
    "hang",
    "hang_refusing",
    "make_module",
    "refuse_cancellation",
]
