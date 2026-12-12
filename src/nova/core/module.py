"""The public module API: what a NOVA module is and what it can use (see docs/modules.md).

A module is a subclass of :class:`Module` with a :class:`ModuleManifest`. The kernel
creates a fresh instance every time it starts the module and calls, in order::

    setup(ctx) -> start() -> ... running ... -> stop() -> teardown()

Each hook has a timeout. Modules receive everything through :class:`ModuleContext`:
a scoped event bus, scoped services, their own namespaced storage (only with the
``storage.own`` permission), their options from config, a logger, and supervised
``spawn()`` / ``run_blocking()``. Modules never import each other or core internals.

All checks here are in-process misuse guards, not a security boundary or sandbox.
"""

from __future__ import annotations

import asyncio
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any, ClassVar

from nova.core.errors import EventBusError, PermissionDeniedError
from nova.core.events import EventBus, Handler, Subscription
from nova.core.module_storage import MODULE_NAME_PATTERN, ModuleStorage
from nova.core.permissions import Permission, PermissionSet
from nova.core.registry import SERVICE_NAME_PATTERN, ScopedServices, ServiceRegistry
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor

# Names the kernel or core use themselves (event namespaces, storage namespaces, owners).
RESERVED_MODULE_NAMES = frozenset(
    {
        "kernel",
        "module",
        "connectivity",
        "health",
        "core",
        "app",
        "nova",
        "config",
        "storage",
        "secrets",
        "events",
        "ui",
        "ai",
    }
)


class RestartPolicy(StrEnum):
    NEVER = "never"
    ON_FAILURE = "on_failure"


class ModuleState(StrEnum):
    REGISTERED = "REGISTERED"  # validated, not started yet
    DISABLED = "DISABLED"  # turned off by the user (or default)
    STARTING = "STARTING"
    RUNNING = "RUNNING"
    STOPPING = "STOPPING"
    STOPPED = "STOPPED"
    FAILED = "FAILED"  # invalid, or setup/start/a task failed
    BLOCKED = "BLOCKED"  # a module it requires is not running


_S = ModuleState
ALLOWED_TRANSITIONS: Mapping[ModuleState, frozenset[ModuleState]] = MappingProxyType(
    {
        _S.REGISTERED: frozenset({_S.STARTING, _S.DISABLED, _S.FAILED, _S.BLOCKED}),
        _S.DISABLED: frozenset({_S.STARTING, _S.BLOCKED}),
        _S.STARTING: frozenset({_S.RUNNING, _S.FAILED}),
        _S.RUNNING: frozenset({_S.STOPPING, _S.FAILED}),
        _S.STOPPING: frozenset({_S.STOPPED, _S.FAILED}),
        _S.STOPPED: frozenset({_S.STARTING, _S.DISABLED, _S.BLOCKED}),
        _S.FAILED: frozenset({_S.STARTING, _S.DISABLED, _S.BLOCKED}),
        _S.BLOCKED: frozenset({_S.STARTING, _S.DISABLED, _S.FAILED}),
    }
)


def can_transition(old: ModuleState, new: ModuleState) -> bool:
    return new in ALLOWED_TRANSITIONS[old]


@dataclass(frozen=True, slots=True)
class ModuleManifest:
    name: str
    version: str = "0.1.0"
    description: str = ""
    requires: tuple[str, ...] = ()
    permissions: tuple[str, ...] = ()
    provides: tuple[str, ...] = ()
    uses: tuple[str, ...] = ()
    enabled_by_default: bool = True
    restart: RestartPolicy = RestartPolicy.NEVER

    def problems(self) -> list[str]:
        """Everything wrong with this manifest on its own (empty if valid)."""
        found: list[str] = []
        if not MODULE_NAME_PATTERN.fullmatch(self.name):
            found.append(
                f"invalid module name {self.name[:40]!r}: use 1-32 chars of a-z, 0-9 and '_', "
                "starting with a letter"
            )
        elif self.name in RESERVED_MODULE_NAMES:
            found.append(f"module name '{self.name}' is reserved")
        for dep in self.requires:
            if not MODULE_NAME_PATTERN.fullmatch(dep):
                found.append(f"invalid required module name {dep[:40]!r}")
            elif dep == self.name:
                found.append("a module cannot require itself")
        if len(set(self.requires)) != len(self.requires):
            found.append("'requires' lists a module twice")
        for service in self.provides:
            if not SERVICE_NAME_PATTERN.fullmatch(service):
                found.append(f"invalid service name {service[:60]!r} in 'provides'")
            elif not service.startswith(f"{self.name}."):
                found.append(f"provided service '{service}' must start with '{self.name}.'")
        for service in self.uses:
            if not SERVICE_NAME_PATTERN.fullmatch(service):
                found.append(f"invalid service name {service[:60]!r} in 'uses'")
            elif service in self.provides:
                found.append(f"'{service}' is both provided and used")
        if not isinstance(self.restart, RestartPolicy):  # pyright: ignore[reportUnnecessaryIsInstance]
            found.append("'restart' must be a RestartPolicy")
        return found


class ModuleBus:
    """The event bus as a module sees it: everything it publishes carries its name."""

    __slots__ = ("_bus", "_owner")

    def __init__(self, bus: EventBus, owner: str) -> None:
        self._bus = bus
        self._owner = owner

    def publish(self, topic: str, payload: Mapping[str, Any] | None = None) -> int:
        return self._bus.publish(topic, payload, source=self._owner)

    def publish_threadsafe(self, topic: str, payload: Mapping[str, Any] | None = None) -> None:
        self._bus.publish_threadsafe(topic, payload, source=self._owner)

    def subscribe(self, pattern: str, handler: Handler) -> Subscription:
        return self._bus.subscribe(pattern, handler, owner=self._owner)

    async def unsubscribe(self, subscription: Subscription) -> None:
        if subscription.owner != self._owner:
            raise EventBusError(
                f"Module '{self._owner}' cannot remove another module's subscription"
            )
        await self._bus.unsubscribe(subscription)

    def __repr__(self) -> str:
        return f"ModuleBus(owner={self._owner!r})"


class ModuleContext:
    """Everything a running module may use. Created fresh for every start."""

    def __init__(
        self,
        *,
        manifest: ModuleManifest,
        permissions: PermissionSet,
        options: Mapping[str, Any],
        bus: EventBus,
        registry: ServiceRegistry,
        supervisor: TaskSupervisor,
        storage: Storage,
    ) -> None:
        self.name = manifest.name
        self.manifest = manifest
        self.permissions = permissions
        self.options: Mapping[str, Any] = MappingProxyType(dict(options))
        self.logger = logging.getLogger(f"nova.modules.{manifest.name}")
        self.bus = ModuleBus(bus, manifest.name)
        self.services: ScopedServices = registry.scoped(
            manifest.name, provides=manifest.provides, uses=manifest.uses
        )
        self._supervisor = supervisor
        self._storage = (
            ModuleStorage(storage, manifest.name)
            if permissions.has(Permission.STORAGE_OWN)
            else None
        )

    @property
    def storage(self) -> ModuleStorage:
        """This module's own storage. Needs the ``storage.own`` permission."""
        if self._storage is None:
            raise PermissionDeniedError(
                f"Module '{self.name}' does not have the 'storage.own' permission",
                detail="declare it in the module manifest",
            )
        return self._storage

    def spawn[T](self, coro: Coroutine[Any, Any, T], name: str) -> asyncio.Task[T]:
        """Start a supervised background task owned by this module."""
        return self._supervisor.spawn(coro, owner=self.name, name=name)

    async def run_blocking[T](self, func: Callable[..., T], /, *args: Any, name: str) -> T:
        """Run blocking work on the shared worker pool, without blocking the event loop."""
        return await self._supervisor.run_blocking(func, *args, owner=self.name, name=name)

    def __repr__(self) -> str:
        return f"ModuleContext(module={self.name!r})"


class Module(ABC):
    """Base class for every NOVA module. Subclasses set ``manifest``."""

    manifest: ClassVar[ModuleManifest]

    @abstractmethod
    async def setup(self, ctx: ModuleContext) -> None:
        """Prepare (subscribe, register services, load state). Keep ``ctx`` if needed."""

    async def start(self) -> None:  # noqa: B027 - optional hook
        """Begin work (e.g. spawn background tasks)."""

    async def stop(self) -> None:  # noqa: B027 - optional hook
        """Stop work and save state. The kernel cancels leftover tasks afterwards."""

    async def teardown(self) -> None:  # noqa: B027 - optional hook
        """Release resources. Called after stop(), and after a failed setup/start."""
