"""ModuleManager: validation, ordering, bounded lifecycle, restarts, enable/disable."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field

import pytest

from nova.core.config import KernelSettings, ModuleConfig
from nova.core.errors import ModuleError
from nova.core.events import Event, EventBus
from nova.core.module import Module, ModuleContext, ModuleManifest, ModuleState, RestartPolicy
from nova.core.module_manager import ENABLED_KEY_PREFIX, ModuleManager
from nova.core.registry import ServiceKey, ServiceRegistry
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor
from tests.fixtures.modules import (
    RELEASE,
    boom,
    hang,
    hang_refusing,
    make_module,
    refuse_cancellation,
)

FAST = KernelSettings(
    start_timeout_s=0.3, stop_timeout_s=0.3, shutdown_timeout_s=3, restart_window_s=60
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    storage: Storage = field(default_factory=Storage.in_memory)
    supervisor: TaskSupervisor = field(default_factory=TaskSupervisor)
    registry: ServiceRegistry = field(default_factory=ServiceRegistry)
    clock: FakeClock = field(default_factory=FakeClock)
    sleeps: list[float] = field(default_factory=lambda: [])
    managers: list[ModuleManager] = field(default_factory=lambda: [])
    bus: EventBus | None = None

    async def fake_sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        await asyncio.sleep(0)

    def manager(
        self,
        modules: Sequence[type[Module]],
        *,
        settings: KernelSettings = FAST,
        config: dict[str, ModuleConfig] | None = None,
        real_clock: bool = False,
    ) -> ModuleManager:
        if self.bus is None:
            self.bus = EventBus(self.supervisor)
        mgr = ModuleManager(
            modules,
            settings=settings,
            module_config=config or {},
            storage=self.storage,
            bus=self.bus,
            registry=self.registry,
            supervisor=self.supervisor,
            clock=time.monotonic if real_clock else self.clock,
            sleep=self.fake_sleep,
        )
        self.supervisor.on_failure = mgr.on_task_failure
        self.managers.append(mgr)
        return mgr


@pytest.fixture
async def env() -> AsyncIterator[Env]:
    e = Env()
    yield e
    for mgr in e.managers:
        await mgr.stop_all()
    if e.bus is not None:
        await e.bus.close()
    await e.supervisor.cancel_all(timeout=1)
    RELEASE.set()  # let deliberately stubborn tasks end before the test loop closes
    await asyncio.sleep(0.1)
    await e.supervisor.wait_for_threads(time.monotonic() + 1)
    e.storage.close()


def states(mgr: ModuleManager) -> dict[str, ModuleState]:
    return {s.name: s.state for s in mgr.statuses()}


def reason(mgr: ModuleManager, name: str) -> str:
    return next(s.reason for s in mgr.statuses() if s.name == name)


async def eventually(cond: Callable[[], bool], timeout: float = 3.0) -> None:
    end = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


# ================================================================== order


async def test_dependency_order_start_and_reverse_stop(env: Env) -> None:
    log: list[str] = []
    mods = [
        make_module("top", log=log, requires=("middle",)),
        make_module("zeta", log=log),
        make_module("middle", log=log, requires=("base",)),
        make_module("base", log=log),
        make_module("alpha", log=log),
    ]
    mgr = env.manager(mods)
    assert mgr.order == ("alpha", "base", "zeta", "middle", "top")
    await mgr.start_all()
    assert [e for e in log if e.endswith(".start")] == [
        "alpha.start", "base.start", "zeta.start", "middle.start", "top.start",
    ]  # fmt: skip
    assert set(states(mgr).values()) == {ModuleState.RUNNING}
    log.clear()
    report = await mgr.stop_all()
    assert report.ok
    assert report.stopped == ("top", "middle", "zeta", "base", "alpha")
    assert log[:2] == ["top.stop", "top.teardown"]
    assert set(states(mgr).values()) == {ModuleState.STOPPED}


async def test_hooks_run_in_order_with_fresh_context(env: Env) -> None:
    log: list[str] = []
    seen: list[ModuleContext] = []

    async def remember(ctx: ModuleContext) -> None:
        seen.append(ctx)

    mgr = env.manager([make_module("solo", log=log, setup=remember, enabled_by_default=True)])
    await mgr.start_all()
    await mgr.stop_all()
    assert log == ["solo.setup", "solo.start", "solo.stop", "solo.teardown"]
    assert seen[0].name == "solo"


# ================================================================== validation


@pytest.mark.parametrize(
    "permission", ["secrets", "microphone", "screen", "pc_control", "filesystem"]
)
async def test_reserved_permission_makes_module_invalid(env: Env, permission: str) -> None:
    log: list[str] = []
    spy = make_module("spy", log=log, permissions=("storage.own", permission))
    user = make_module("user", log=log, requires=("spy",))
    mgr = env.manager([spy, user])
    await mgr.start_all()
    assert states(mgr) == {"spy": ModuleState.FAILED, "user": ModuleState.BLOCKED}
    assert f"permission denied: '{permission}': reserved" in reason(mgr, "spy")
    assert "requires 'spy', which is FAILED" in reason(mgr, "user")
    assert log == []  # never instantiated, never set up
    assert spy.instances == 0  # type: ignore[attr-defined]


async def test_unknown_permission_invalid(env: Env) -> None:
    mgr = env.manager([make_module("odd", permissions=("admin",))])
    await mgr.start_all()
    assert "unknown permission" in reason(mgr, "odd")


async def test_invalid_manifest_and_classes(env: Env) -> None:
    class NoManifest(Module):
        async def setup(self, ctx: ModuleContext) -> None:
            pass

    class NotAModule:
        manifest = ModuleManifest("fake")

    mods: list[type[Module]] = [
        make_module("Bad"),
        make_module("kernel"),
        NoManifest,
        NotAModule,  # type: ignore[list-item]
        make_module("twin"),
        make_module("twin"),
    ]
    mgr = env.manager(mods)
    await mgr.start_all()
    st = {s.name: (s.state, s.reason) for s in mgr.statuses()}
    assert st["twin"][0] is ModuleState.RUNNING
    failed = {n: r for n, (s, r) in st.items() if s is ModuleState.FAILED}
    assert any("invalid module name" in r for r in failed.values())
    assert any("reserved" in r for r in failed.values())
    assert failed["?NoManifest"] == "the class has no ModuleManifest"
    assert failed["?NotAModule"] == "not a NOVA Module class"
    assert any("duplicate module name 'twin'" in r for r in failed.values())
    healthy, text = mgr.summary()
    assert not healthy
    assert "failed" in text


async def test_missing_dependency(env: Env) -> None:
    mgr = env.manager([make_module("lonely", requires=("ghost",))])
    await mgr.start_all()
    assert "requires unknown module(s): ghost" in reason(mgr, "lonely")


async def test_dependency_cycle(env: Env) -> None:
    mods = [
        make_module("cyc_a", requires=("cyc_b",)),
        make_module("cyc_b", requires=("cyc_a",)),
        make_module("after", requires=("cyc_a",)),
        make_module("fine"),
    ]
    mgr = env.manager(mods)
    await mgr.start_all()
    st = states(mgr)
    assert st["cyc_a"] is ModuleState.FAILED
    assert st["cyc_b"] is ModuleState.FAILED
    assert "dependency cycle" in reason(mgr, "cyc_a")
    assert st["after"] is ModuleState.BLOCKED
    assert st["fine"] is ModuleState.RUNNING


async def test_service_declarations_validated(env: Env) -> None:
    mods = [
        make_module("prov", provides=("prov.api",)),
        make_module("dup", provides=("dup.api",)),
        make_module("needy", uses=("nobody.api",)),
        make_module("sneaky", uses=("prov.api",)),  # uses it without requiring it
        make_module("proper", uses=("prov.api",), requires=("prov",)),
    ]
    mgr = env.manager(mods)
    await mgr.start_all()
    assert "which no module provides" in reason(mgr, "needy")
    assert "does not require it" in reason(mgr, "sneaky")
    assert states(mgr)["proper"] is ModuleState.RUNNING


async def test_services_shared_and_removed_with_owner(env: Env) -> None:
    class Api:
        pass

    key = ServiceKey("prov.api", Api)
    got: list[Api] = []

    async def register(ctx: ModuleContext) -> None:
        ctx.services.register(key, Api())

    async def use(ctx: ModuleContext) -> None:
        got.append(ctx.services.get(key))

    mgr = env.manager(
        [
            make_module("prov", setup=register, provides=("prov.api",)),
            make_module("user", setup=use, uses=("prov.api",), requires=("prov",)),
        ]
    )
    await mgr.start_all()
    assert len(got) == 1
    assert env.registry.has("prov.api")
    await mgr.stop_all()
    assert not env.registry.has("prov.api")


async def test_config_for_unknown_module_warns(env: Env) -> None:
    mgr = env.manager([], config={"ghost": ModuleConfig(enabled=True)})
    assert mgr.warnings == ["config for unknown module 'ghost' ignored"]
    healthy, text = mgr.summary()
    assert healthy
    assert "no modules installed" in text


# ================================================================== start failures


async def test_setup_failure_cleans_up_and_blocks_dependents(env: Env) -> None:
    log: list[str] = []

    async def partial_then_boom(ctx: ModuleContext) -> None:
        ctx.bus.subscribe("x", lambda e: None)
        ctx.spawn(asyncio.sleep(3600), "leftover")
        await boom(ctx)

    mgr = env.manager(
        [
            make_module("broken", log=log, setup=partial_then_boom),
            make_module("needs", log=log, requires=("broken",)),
            make_module("other", log=log),
        ]
    )
    await mgr.start_all()
    assert states(mgr) == {
        "broken": ModuleState.FAILED,
        "other": ModuleState.RUNNING,
        "needs": ModuleState.BLOCKED,
    }
    assert reason(mgr, "broken") == "setup() failed: RuntimeError: boom"
    assert "broken.teardown" in log
    assert env.supervisor.tasks("broken") == []
    assert env.bus is not None
    assert all(not s.active for s in env.bus.stats().subscriptions if s.owner == "broken")


async def test_setup_timeout(env: Env) -> None:
    mgr = env.manager([make_module("slow", setup=hang)])
    start = time.monotonic()
    await mgr.start_all()
    assert time.monotonic() - start < 2
    assert reason(mgr, "slow") == "setup() did not finish within 0.3s"


async def test_start_hook_ignoring_cancellation_is_still_bounded(env: Env) -> None:
    mgr = env.manager([make_module("stubborn", start=hang_refusing)])
    start = time.monotonic()
    await mgr.start_all()
    assert time.monotonic() - start < 2
    assert states(mgr)["stubborn"] is ModuleState.FAILED
    assert "start() did not finish" in reason(mgr, "stubborn")
    assert "task refused to stop: nova.stubborn.lifecycle.start" in reason(mgr, "stubborn")


async def test_non_async_hook_is_reported(env: Env) -> None:
    class SyncSetup(Module):
        manifest = ModuleManifest("syncy")

        def setup(self, ctx: ModuleContext) -> None:  # type: ignore[override]  # pyright: ignore[reportIncompatibleMethodOverride]
            pass

    mgr = env.manager([SyncSetup])
    await mgr.start_all()
    assert reason(mgr, "syncy") == "setup() must be declared 'async def'"


async def test_constructor_failure(env: Env) -> None:
    class Explodes(Module):
        manifest = ModuleManifest("explodes")

        def __init__(self) -> None:
            raise ValueError("ctor")

        async def setup(self, ctx: ModuleContext) -> None:
            pass

    mgr = env.manager([Explodes])
    await mgr.start_all()
    assert reason(mgr, "explodes") == "could not be created: ValueError: ctor"


# ================================================================== stop problems


async def test_hanging_stop_is_bounded_and_reported(env: Env) -> None:
    log: list[str] = []
    mgr = env.manager([make_module("hangs", log=log, stop=hang), make_module("ok", log=log)])
    await mgr.start_all()
    start = time.monotonic()
    report = await mgr.stop_all()
    assert time.monotonic() - start < 2
    assert not report.ok
    assert report.problems == ("hangs: stop() did not finish within 0.3s",)
    assert states(mgr)["hangs"] is ModuleState.STOPPED
    assert "hangs.teardown" in log  # teardown still runs
    assert "ok.stop" in log


async def test_refusing_task_reported_at_stop(env: Env) -> None:
    async def spawn_refuser(ctx: ModuleContext) -> None:
        ctx.spawn(refuse_cancellation(), "stubborn")

    mgr = env.manager([make_module("refuser", start=spawn_refuser)])
    await mgr.start_all()
    await asyncio.sleep(0.05)
    start = time.monotonic()
    report = await mgr.stop_all()
    assert time.monotonic() - start < 2
    assert not report.tasks.ok
    assert report.tasks.refused[0].name == "nova.refuser.stubborn"
    assert any("task refused to stop: nova.refuser.stubborn" in p for p in report.problems)


async def test_deadline_reached_skips_hooks(env: Env) -> None:
    log: list[str] = []
    mgr = env.manager([make_module("late", log=log)], real_clock=True)
    await mgr.start_all()
    report = await mgr.stop_all(deadline=time.monotonic() - 1)
    assert "late.stop" not in log
    assert "late: stop() skipped: the shutdown deadline was reached" in report.problems
    assert states(mgr)["late"] is ModuleState.STOPPED


async def test_events_announce_lifecycle(env: Env) -> None:
    got: list[Event] = []
    mgr = env.manager([make_module("good"), make_module("bad", setup=boom)])
    assert env.bus is not None
    env.bus.subscribe("module.*", got.append, owner="test")
    await mgr.start_all()
    await mgr.stop_all()
    assert await env.bus.drain(1)
    seen = [(e.topic, e.payload["name"]) for e in got]
    assert ("module.started", "good") in seen
    assert ("module.failed", "bad") in seen
    assert ("module.stopped", "good") in seen
    assert all(e.source == "kernel" for e in got)


# ================================================================== enable / disable


async def test_enabled_precedence_database_over_config_over_default(env: Env) -> None:
    env.storage.set_setting(ENABLED_KEY_PREFIX + "saved_off", False)
    env.storage.set_setting(ENABLED_KEY_PREFIX + "saved_on", True)
    mods = [
        make_module("saved_off"),
        make_module("saved_on", enabled_by_default=False),
        make_module("cfg_off"),
        make_module("default_off", enabled_by_default=False),
        make_module("plain"),
    ]
    config = {
        "saved_off": ModuleConfig(enabled=True),  # database wins
        "saved_on": ModuleConfig(enabled=False),  # database wins
        "cfg_off": ModuleConfig(enabled=False),
    }
    mgr = env.manager(mods, config=config)
    await mgr.start_all()
    st = {s.name: (s.state, s.enabled_source) for s in mgr.statuses()}
    assert st["saved_off"] == (ModuleState.DISABLED, "saved setting")
    assert st["saved_on"] == (ModuleState.RUNNING, "saved setting")
    assert st["cfg_off"] == (ModuleState.DISABLED, "config")
    assert st["default_off"] == (ModuleState.DISABLED, "module default")
    assert st["plain"] == (ModuleState.RUNNING, "module default")


async def test_non_bool_saved_value_is_ignored(env: Env) -> None:
    env.storage.set_setting(ENABLED_KEY_PREFIX + "weird", "no")
    mgr = env.manager([make_module("weird")])
    await mgr.start_all()
    assert states(mgr)["weird"] is ModuleState.RUNNING


async def test_disable_cascades_and_persists_then_enable_restarts_fresh(env: Env) -> None:
    log: list[str] = []
    base = make_module("base", log=log)
    top = make_module("top", log=log, requires=("base",))
    mgr = env.manager([base, top])
    await mgr.start_all()

    status = await mgr.set_enabled("base", False)
    assert status.state is ModuleState.DISABLED
    assert states(mgr)["top"] is ModuleState.BLOCKED
    assert log.index("top.stop") < log.index("base.stop")  # dependents stop first
    assert env.storage.get_setting(ENABLED_KEY_PREFIX + "base") is False

    await mgr.set_enabled("base", True)
    assert states(mgr) == {"base": ModuleState.RUNNING, "top": ModuleState.RUNNING}
    assert base.instances == 2  # type: ignore[attr-defined]
    assert top.instances == 2  # type: ignore[attr-defined]

    # The choice survives a restart of the manager.
    await mgr.stop_all()
    env.storage.set_setting(ENABLED_KEY_PREFIX + "top", False)
    again = env.manager([make_module("base"), make_module("top", requires=("base",))])
    await again.start_all()
    assert states(again)["top"] is ModuleState.DISABLED


async def test_set_enabled_errors(env: Env) -> None:
    mgr = env.manager([make_module("spy", permissions=("secrets",)), make_module("fine")])
    with pytest.raises(ModuleError, match="invalid"):
        await mgr.set_enabled("spy", True)
    with pytest.raises(ModuleError, match="Unknown module"):
        await mgr.set_enabled("ghost", True)
    await mgr.stop_all()
    with pytest.raises(ModuleError, match="shutting down"):
        await mgr.set_enabled("fine", False)


# ================================================================== restarts


def crashing_module(name: str, policy: RestartPolicy, log: list[str]) -> type[Module]:
    async def spawn_crash(ctx: ModuleContext) -> None:
        async def crash() -> None:
            await asyncio.sleep(0.01)
            raise RuntimeError("worker died")

        ctx.spawn(crash(), "worker")

    return make_module(name, log=log, start=spawn_crash, restart=policy)


async def test_restart_on_failure_with_backoff_and_limit(env: Env) -> None:
    log: list[str] = []
    crasher = crashing_module("crasher", RestartPolicy.ON_FAILURE, log)
    dependent = make_module("dependent", log=log, requires=("crasher",))
    mgr = env.manager([crasher, dependent])
    await mgr.start_all()
    await eventually(lambda: "not restarted" in reason(mgr, "crasher"))
    assert env.sleeps == [1.0, 2.0, 4.0]
    assert crasher.instances == 4  # type: ignore[attr-defined]  # first start + 3 restarts
    status = next(s for s in mgr.statuses() if s.name == "crasher")
    assert status.restarts == 3
    assert status.state is ModuleState.FAILED
    assert "3 restarts within 60s already" in status.reason
    assert states(mgr)["dependent"] is ModuleState.BLOCKED
    assert dependent.instances == 4  # type: ignore[attr-defined]  # restarted with it


async def test_restart_window_expires(env: Env) -> None:
    log: list[str] = []
    settings = FAST.model_copy(update={"max_restarts": 1, "restart_window_s": 10})
    crasher = crashing_module("crasher", RestartPolicy.ON_FAILURE, log)
    mgr = env.manager([crasher], settings=settings)

    async def advance_clock(delay: float) -> None:
        env.sleeps.append(delay)
        env.clock.now += 11  # every restart happens after the window expired
        await asyncio.sleep(0)

    mgr._sleep = advance_clock  # pyright: ignore[reportPrivateUsage]
    await mgr.start_all()
    await eventually(lambda: crasher.instances >= 4)  # type: ignore[attr-defined]
    assert set(env.sleeps) == {1.0}  # the window resets, so the backoff does too
    await mgr.stop_all()


async def test_never_policy_leaves_module_failed(env: Env) -> None:
    log: list[str] = []
    crasher = crashing_module("crasher", RestartPolicy.NEVER, log)
    mgr = env.manager([crasher, make_module("dependent", requires=("crasher",))])
    await mgr.start_all()
    await eventually(lambda: states(mgr)["crasher"] is ModuleState.FAILED)
    await asyncio.sleep(0.05)
    assert reason(mgr, "crasher") == "task 'worker' crashed: RuntimeError"
    assert crasher.instances == 1  # type: ignore[attr-defined]
    assert env.sleeps == []
    assert states(mgr)["dependent"] is ModuleState.BLOCKED
    assert "crasher.stop" in log  # it was stopped cleanly


async def test_failures_during_shutdown_are_ignored(env: Env) -> None:
    log: list[str] = []
    mgr = env.manager([crashing_module("crasher", RestartPolicy.ON_FAILURE, log)])
    await mgr.start_all()
    await mgr.stop_all()
    mgr.on_task_failure("crasher", "worker", RuntimeError("late"))
    await asyncio.sleep(0.05)
    assert env.sleeps == []
    mgr.on_task_failure("ghost", "worker", RuntimeError("unknown owner"))


async def test_statuses_and_summary(env: Env) -> None:
    mgr = env.manager([make_module("keeper", permissions=("storage.own", "network"))])
    await mgr.start_all()
    (status,) = mgr.statuses()
    assert status.permissions == "network (declared only), storage.own"
    assert status.version == "0.1.0"
    assert status.enabled
    assert mgr.state("keeper") is ModuleState.RUNNING
    assert mgr.summary() == (True, "1 running")
    with pytest.raises(ModuleError):
        mgr.state("ghost")
