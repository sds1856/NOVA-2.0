"""Module API: manifests, states, and the scoped ModuleContext."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

import pytest

from nova.core.errors import EventBusError, PermissionDeniedError, RegistryError
from nova.core.events import Event, EventBus
from nova.core.module import (
    ALLOWED_TRANSITIONS,
    RESERVED_MODULE_NAMES,
    Module,
    ModuleContext,
    ModuleManifest,
    ModuleState,
    RestartPolicy,
    can_transition,
)
from nova.core.permissions import decide
from nova.core.registry import ServiceKey, ServiceRegistry
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor


@dataclass
class Kit:
    bus: EventBus
    registry: ServiceRegistry
    supervisor: TaskSupervisor
    storage: Storage

    def context(self, manifest: ModuleManifest, **options: object) -> ModuleContext:
        return ModuleContext(
            manifest=manifest,
            permissions=decide(manifest.permissions),
            options=options,
            bus=self.bus,
            registry=self.registry,
            supervisor=self.supervisor,
            storage=self.storage,
        )


@pytest.fixture
async def kit() -> AsyncIterator[Kit]:
    supervisor = TaskSupervisor()
    storage = Storage.in_memory()
    k = Kit(EventBus(supervisor), ServiceRegistry(), supervisor, storage)
    yield k
    await k.bus.close()
    await supervisor.cancel_all(timeout=1)
    await supervisor.wait_for_threads(0)
    storage.close()


# ---------------------------------------------------------------- manifest


def test_valid_manifest() -> None:
    manifest = ModuleManifest(
        "chat",
        requires=("memory",),
        permissions=("storage.own",),
        provides=("chat.history",),
        uses=("memory.store",),
        restart=RestartPolicy.ON_FAILURE,
    )
    assert manifest.problems() == []


@pytest.mark.parametrize(
    ("manifest", "problem"),
    [
        (ModuleManifest("Chat"), "invalid module name"),
        (ModuleManifest(""), "invalid module name"),
        (ModuleManifest("a.b"), "invalid module name"),
        (ModuleManifest("a:b"), "invalid module name"),
        (ModuleManifest("x" * 33), "invalid module name"),
        (ModuleManifest("kernel"), "reserved"),
        (ModuleManifest("health"), "reserved"),
        (ModuleManifest("chat", requires=("chat",)), "cannot require itself"),
        (ModuleManifest("chat", requires=("Bad",)), "invalid required module"),
        (ModuleManifest("chat", requires=("a", "a")), "twice"),
        (ModuleManifest("chat", provides=("voice.engine",)), "must start with 'chat.'"),
        (ModuleManifest("chat", provides=("chat",)), "invalid service name"),
        (ModuleManifest("chat", uses=("x",)), "invalid service name"),
        (
            ModuleManifest("chat", provides=("chat.h",), uses=("chat.h",)),
            "both provided and used",
        ),
        (ModuleManifest("chat", restart="always"), "RestartPolicy"),  # type: ignore[arg-type]
    ],
)
def test_manifest_problems(manifest: ModuleManifest, problem: str) -> None:
    assert any(problem in p for p in manifest.problems()), manifest.problems()


def test_event_namespaces_are_reserved_module_names() -> None:
    from nova.core.events import RESERVED_NAMESPACES

    assert RESERVED_NAMESPACES <= RESERVED_MODULE_NAMES


# ---------------------------------------------------------------- states


def test_every_state_has_transitions() -> None:
    assert set(ALLOWED_TRANSITIONS) == set(ModuleState)


@pytest.mark.parametrize(
    ("old", "new", "ok"),
    [
        (ModuleState.REGISTERED, ModuleState.STARTING, True),
        (ModuleState.STARTING, ModuleState.RUNNING, True),
        (ModuleState.RUNNING, ModuleState.STOPPING, True),
        (ModuleState.STOPPING, ModuleState.STOPPED, True),
        (ModuleState.STOPPED, ModuleState.STARTING, True),
        (ModuleState.FAILED, ModuleState.STARTING, True),
        (ModuleState.RUNNING, ModuleState.STARTING, False),
        (ModuleState.DISABLED, ModuleState.RUNNING, False),
        (ModuleState.STOPPED, ModuleState.RUNNING, False),
        (ModuleState.BLOCKED, ModuleState.RUNNING, False),
    ],
)
def test_transitions(old: ModuleState, new: ModuleState, ok: bool) -> None:
    assert can_transition(old, new) is ok


def test_module_requires_setup() -> None:
    class Incomplete(Module):  # pyright: ignore[reportImplicitAbstractClass]
        manifest = ModuleManifest("incomplete")

    with pytest.raises(TypeError):
        Incomplete()  # type: ignore[abstract]


# ---------------------------------------------------------------- context


async def test_storage_requires_the_permission(kit: Kit) -> None:
    without = kit.context(ModuleManifest("plain"))
    with pytest.raises(PermissionDeniedError, match=r"storage\.own"):
        _ = without.storage
    with_perm = kit.context(ModuleManifest("keeper", permissions=("storage.own",)))
    await with_perm.storage.set("k", 1)
    assert kit.storage.get_setting("module:keeper:k") == 1


async def test_context_bus_stamps_the_module_name(kit: Kit) -> None:
    got: list[Event] = []
    listener = kit.context(ModuleManifest("listener"))
    talker = kit.context(ModuleManifest("talker"))
    listener.bus.subscribe("talk.*", got.append)
    talker.bus.publish("talk.hello", {"n": 1})
    assert await kit.bus.drain(1)
    assert got[0].source == "talker"
    with pytest.raises(EventBusError, match="reserved"):
        talker.bus.publish("kernel.started")
    assert "talker" in repr(talker.bus)


async def test_module_cannot_unsubscribe_another_module(kit: Kit) -> None:
    a = kit.context(ModuleManifest("aaa"))
    b = kit.context(ModuleManifest("bbb"))
    sub = a.bus.subscribe("x", lambda e: None)
    with pytest.raises(EventBusError, match="another module"):
        await b.bus.unsubscribe(sub)
    await a.bus.unsubscribe(sub)


async def test_context_publish_threadsafe(kit: Kit) -> None:
    got: list[Event] = []
    ctx = kit.context(ModuleManifest("mod"))
    ctx.bus.subscribe("x", got.append)
    await ctx.run_blocking(ctx.bus.publish_threadsafe, "x", name="pub")
    for _ in range(50):
        if got:
            break
        await asyncio.sleep(0.01)
    assert got[0].source == "mod"


async def test_context_services_are_scoped(kit: Kit) -> None:
    class Thing:
        pass

    key = ServiceKey("provider.thing", Thing)
    thing = Thing()
    provider = kit.context(ModuleManifest("provider", provides=("provider.thing",)))
    user = kit.context(ModuleManifest("user", uses=("provider.thing",)))
    other = kit.context(ModuleManifest("other"))
    provider.services.register(key, thing)
    assert user.services.get(key) is thing
    with pytest.raises(RegistryError):
        other.services.get(key)


async def test_context_spawn_and_run_blocking_are_owned(kit: Kit) -> None:
    ctx = kit.context(ModuleManifest("worker"))
    task = ctx.spawn(asyncio.sleep(10), "tick")
    assert task.get_name() == "nova.worker.tick"
    assert kit.supervisor.tasks("worker") == [task]
    assert await ctx.run_blocking(sum, [1, 2], name="sum") == 3
    await kit.supervisor.cancel_owner("worker", 1)


def test_options_are_read_only_copies() -> None:
    supervisor = TaskSupervisor()
    original = {"greeting": "hi"}
    ctx = ModuleContext(
        manifest=ModuleManifest("opts"),
        permissions=decide(()),
        options=original,
        bus=EventBus(supervisor),
        registry=ServiceRegistry(),
        supervisor=supervisor,
        storage=Storage.in_memory(),
    )
    original["greeting"] = "changed"
    assert ctx.options["greeting"] == "hi"
    with pytest.raises(TypeError):
        ctx.options["x"] = 1  # type: ignore[index]
    assert ctx.logger.name == "nova.modules.opts"
    assert "opts" in repr(ctx)
