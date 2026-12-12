"""Module lifecycle management (see ADR-0004 and docs/modules.md).

* **Validation** before anything starts: manifest problems, duplicate names, requested
  permissions (reserved or unknown ones make the module invalid), missing dependencies,
  dependency cycles, and service declarations. Invalid modules are FAILED with a clear
  reason and never started; modules that need them are BLOCKED.
* **Order**: a deterministic topological order (alphabetical among equals). Modules start
  one at a time in that order and stop in reverse.
* **Hooks** (setup/start/stop/teardown) each run as a supervised task with a timeout, so a
  hook that hangs, or even ignores cancellation, can never stall the kernel.
* **Restart policy** (runtime failures only, i.e. a module's background task crashed):
  ``never`` leaves the module FAILED; ``on_failure`` restarts it with a fresh instance
  after 1 s, 2 s, 4 s..., at most ``max_restarts`` times per ``restart_window_s``.
  Failures during setup/start are not retried automatically.
* **Enable/disable**: the effective value is, highest first, the user's saved choice in the
  database (``kernel:module_enabled:<name>``), then ``[modules.<name>] enabled`` in config,
  then the module's own default. Disabling stops modules that depend on it first.
"""

from __future__ import annotations

import asyncio
import contextlib
import graphlib
import inspect
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from nova.core.config import KernelSettings, ModuleConfig
from nova.core.errors import ModuleError, NovaError
from nova.core.events import KERNEL_SOURCE, EventBus
from nova.core.module import (
    Module,
    ModuleContext,
    ModuleManifest,
    ModuleState,
    RestartPolicy,
    can_transition,
)
from nova.core.permissions import PermissionSet, decide
from nova.core.registry import ServiceRegistry
from nova.core.storage import Storage
from nova.core.tasks import CancellationReport, TaskSupervisor

logger = logging.getLogger("nova.core.modules")

ENABLED_KEY_PREFIX = "kernel:module_enabled:"
LIFECYCLE_PREFIX = "lifecycle."
SOURCE_SAVED = "saved setting"
SOURCE_CONFIG = "config"
SOURCE_DEFAULT = "module default"

Sleep = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class ModuleStatus:
    name: str
    version: str
    state: ModuleState
    reason: str
    enabled: bool
    enabled_source: str
    permissions: str
    requires: tuple[str, ...]
    restarts: int


@dataclass(frozen=True, slots=True)
class StopReport:
    stopped: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    tasks: CancellationReport = field(default_factory=CancellationReport)

    @property
    def ok(self) -> bool:
        return not self.problems and self.tasks.ok


@dataclass(eq=False)
class _Record:
    name: str
    cls: type[Module] | None
    manifest: ModuleManifest | None
    permissions: PermissionSet = field(default_factory=PermissionSet)
    options: Mapping[str, Any] = field(default_factory=lambda: {})
    state: ModuleState = ModuleState.REGISTERED
    reason: str = ""
    invalid: bool = False
    instance: Module | None = None
    enabled: bool = True
    enabled_source: str = SOURCE_DEFAULT
    failures: deque[float] = field(default_factory=lambda: deque[float]())
    restarts: int = 0

    @property
    def requires(self) -> tuple[str, ...]:
        return self.manifest.requires if self.manifest else ()


class ModuleManager:
    def __init__(
        self,
        modules: Sequence[type[Module]],
        *,
        settings: KernelSettings,
        module_config: Mapping[str, ModuleConfig],
        storage: Storage,
        bus: EventBus,
        registry: ServiceRegistry,
        supervisor: TaskSupervisor,
        clock: Callable[[], float] = time.monotonic,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._config = module_config
        self._storage = storage
        self._bus = bus
        self._registry = registry
        self._supervisor = supervisor
        self._clock = clock
        self._sleep = sleep
        self._records: dict[str, _Record] = {}
        self._order: list[str] = []
        self._lock = asyncio.Lock()
        self._stopping = False
        self.warnings: list[str] = []
        self._validate(modules)

    # ================================================================== validation

    def _invalid(self, rec: _Record, reason: str) -> None:
        rec.invalid = True
        rec.state = ModuleState.FAILED
        rec.reason = reason
        logger.error("Module %s is invalid and will not start: %s", rec.name, reason)

    def _validate(self, modules: Sequence[type[Module]]) -> None:
        for cls in modules:
            manifest = getattr(cls, "manifest", None)
            if not (isinstance(cls, type) and issubclass(cls, Module)):  # pyright: ignore[reportUnnecessaryIsInstance]
                key = f"?{getattr(cls, '__name__', type(cls).__name__)}"
                rec = _Record(key, None, None)
                self._records[key] = rec
                self._invalid(rec, "not a NOVA Module class")
                continue
            if not isinstance(manifest, ModuleManifest):
                key = f"?{cls.__name__}"
                rec = _Record(key, cls, None)
                self._records[key] = rec
                self._invalid(rec, "the class has no ModuleManifest")
                continue
            if manifest.name in self._records:
                key = f"?{cls.__name__}"
                rec = _Record(key, cls, manifest)
                self._records[key] = rec
                self._invalid(rec, f"duplicate module name '{manifest.name}'")
                continue
            rec = _Record(manifest.name, cls, manifest)
            self._records[manifest.name] = rec
            problems = manifest.problems()
            if problems:
                self._invalid(rec, "; ".join(problems))
                continue
            rec.permissions = decide(manifest.permissions)
            if not rec.permissions.ok:
                denied = ", ".join(str(d) for d in rec.permissions.denied)
                self._invalid(rec, f"permission denied: {denied}")
                continue
            cfg = self._config.get(manifest.name)
            rec.options = dict(cfg.options) if cfg else {}

        valid = {n: r for n, r in self._records.items() if not r.invalid}
        for rec in valid.values():
            missing = [d for d in rec.requires if d not in self._records]
            if missing:
                self._invalid(rec, f"requires unknown module(s): {', '.join(missing)}")

        self._check_cycles()
        self._check_services()
        self._order = self._topological_order()
        for name in self._config:
            if name not in self._records:
                msg = f"config for unknown module '{name}' ignored"
                self.warnings.append(msg)
                logger.warning(msg)
        for name in self._order:
            self._resolve_enabled(self._records[name])

    def _graph(self) -> dict[str, tuple[str, ...]]:
        return {
            n: tuple(d for d in r.requires if d in self._records and not self._records[d].invalid)
            for n, r in self._records.items()
            if not r.invalid
        }

    def _check_cycles(self) -> None:
        while True:
            try:
                graphlib.TopologicalSorter(self._graph()).prepare()
            except graphlib.CycleError as exc:
                cycle: list[str] = list(exc.args[1])
                path = " -> ".join(reversed(cycle))
                for name in set(cycle):
                    self._invalid(self._records[name], f"dependency cycle: {path}")
            else:
                return

    def _check_services(self) -> None:
        providers: dict[str, str] = {}
        for name in sorted(self._records):
            rec = self._records[name]
            if rec.invalid or rec.manifest is None:
                continue
            for service in rec.manifest.provides:
                if service in providers:
                    self._invalid(
                        rec, f"service '{service}' is already provided by '{providers[service]}'"
                    )
                    break
                providers[service] = name
        for name in sorted(self._records):
            rec = self._records[name]
            if rec.invalid or rec.manifest is None:
                continue
            for service in rec.manifest.uses:
                provider = providers.get(service)
                if provider is None:
                    self._invalid(rec, f"uses '{service}', which no module provides")
                    break
                if provider not in rec.requires:
                    self._invalid(
                        rec, f"uses '{service}' from '{provider}' but does not require it"
                    )
                    break

    def _topological_order(self) -> list[str]:
        sorter = graphlib.TopologicalSorter(self._graph())
        sorter.prepare()
        order: list[str] = []
        while sorter.is_active():
            ready = sorted(sorter.get_ready())
            order.extend(ready)
            sorter.done(*ready)
        return order

    def _resolve_enabled(self, rec: _Record) -> None:
        if rec.manifest is None:  # pragma: no cover - only valid records are resolved
            return
        saved: object = None
        try:
            saved = self._storage.get_setting(ENABLED_KEY_PREFIX + rec.name)
        except NovaError as exc:
            logger.error("Cannot read the saved on/off setting of %s: %s", rec.name, exc)
        cfg = self._config.get(rec.name)
        if isinstance(saved, bool):
            rec.enabled, rec.enabled_source = saved, SOURCE_SAVED
        elif cfg is not None and cfg.enabled is not None:
            rec.enabled, rec.enabled_source = cfg.enabled, SOURCE_CONFIG
        else:
            rec.enabled, rec.enabled_source = rec.manifest.enabled_by_default, SOURCE_DEFAULT

    # ================================================================== queries

    @property
    def order(self) -> tuple[str, ...]:
        return tuple(self._order)

    def state(self, name: str) -> ModuleState:
        return self._record(name).state

    def _record(self, name: str) -> _Record:
        rec = self._records.get(name)
        if rec is None:
            raise ModuleError(f"Unknown module '{name}'")
        return rec

    def statuses(self) -> list[ModuleStatus]:
        names = self._order + sorted(n for n in self._records if n not in self._order)
        result: list[ModuleStatus] = []
        for name in names:
            rec = self._records[name]
            m = rec.manifest
            result.append(
                ModuleStatus(
                    name=name,
                    version=m.version if m else "?",
                    state=rec.state,
                    reason=rec.reason,
                    enabled=rec.enabled and not rec.invalid,
                    enabled_source=rec.enabled_source,
                    permissions=rec.permissions.describe(),
                    requires=rec.requires,
                    restarts=rec.restarts,
                )
            )
        return result

    def _dependents(self, name: str) -> list[str]:
        """Valid modules that (transitively) require ``name``, in start order."""
        affected = {name}
        result: list[str] = []
        for other in self._order:
            if other != name and any(d in affected for d in self._records[other].requires):
                affected.add(other)
                result.append(other)
        return result

    # ================================================================== state changes

    def _set_state(self, rec: _Record, new: ModuleState, reason: str = "") -> None:
        old = rec.state
        if new is not old and not can_transition(old, new):
            raise ModuleError(f"Internal error: module '{rec.name}' cannot go from {old} to {new}")
        rec.state = new
        rec.reason = reason
        if new is not old:
            log = logger.error if new is ModuleState.FAILED else logger.info
            log(
                "Module %s: %s -> %s%s",
                rec.name,
                old.value,
                new.value,
                f" ({reason})" if reason else "",
            )

    def _announce(self, topic: str, rec: _Record) -> None:
        if self._bus.closed:
            return
        try:
            self._bus.publish(
                topic,
                {"name": rec.name, "state": rec.state.value, "reason": rec.reason},
                source=KERNEL_SOURCE,
            )
        except NovaError as exc:  # pragma: no cover - defensive
            logger.error("Could not announce %s for %s: %s", topic, rec.name, exc)

    # ================================================================== hooks

    async def _run_hook(
        self, rec: _Record, phase: str, call: Callable[[], object], timeout: float
    ) -> str | None:
        """Run one lifecycle hook as its own task. Returns a problem description or None."""
        if timeout <= 0:
            return f"{phase}() skipped: the shutdown deadline was reached"
        try:
            coro = call()
        except Exception as exc:
            return f"{phase}() failed: {type(exc).__name__}: {exc}"
        if not inspect.iscoroutine(coro):
            return f"{phase}() must be declared 'async def'"
        hook: Coroutine[Any, Any, object] = coro  # pyright: ignore[reportUnknownVariableType]
        task = self._supervisor.spawn(hook, owner=rec.name, name=LIFECYCLE_PREFIX + phase)
        done, _ = await asyncio.wait({task}, timeout=timeout)
        if not done:
            task.cancel()  # if it ignores cancellation, cancel_owner()/cancel_all() report it
            return f"{phase}() did not finish within {timeout:g}s"
        if task.cancelled():
            return f"{phase}() was cancelled"
        exc = task.exception()
        if exc is not None:
            return f"{phase}() failed: {type(exc).__name__}: {exc}"
        return None

    async def _cleanup(self, rec: _Record, timeout: float) -> CancellationReport:
        await self._bus.unsubscribe_owner(rec.name, timeout=max(min(timeout, 1.0), 0.01))
        report = await self._supervisor.cancel_owner(rec.name, timeout=max(timeout, 0.01))
        self._registry.unregister_owner(rec.name)
        rec.instance = None
        return report

    # ================================================================== start

    async def start_all(self) -> None:
        async with self._lock:
            for name in self._order:
                await self._start_if_possible(self._records[name])

    async def _start_if_possible(self, rec: _Record) -> None:
        if rec.invalid or rec.state is ModuleState.RUNNING or self._stopping:
            return
        if not rec.enabled:
            self._set_state(rec, ModuleState.DISABLED, f"turned off ({rec.enabled_source})")
            return
        for dep in rec.requires:
            dep_rec = self._records[dep]
            if dep_rec.state is not ModuleState.RUNNING:
                self._set_state(
                    rec, ModuleState.BLOCKED, f"requires '{dep}', which is {dep_rec.state.value}"
                )
                return
        await self._start(rec)

    async def _start(self, rec: _Record) -> None:
        if rec.cls is None or rec.manifest is None:  # pragma: no cover - invalid never starts
            raise ModuleError(f"Internal error: module '{rec.name}' is not startable")
        self._set_state(rec, ModuleState.STARTING)
        timeout = self._settings.start_timeout_s
        problem: str | None = None
        try:
            instance = rec.cls()
        except Exception as exc:
            problem = f"could not be created: {type(exc).__name__}: {exc}"
        else:
            rec.instance = instance
            ctx = ModuleContext(
                manifest=rec.manifest,
                permissions=rec.permissions,
                options=rec.options,
                bus=self._bus,
                registry=self._registry,
                supervisor=self._supervisor,
                storage=self._storage,
            )
            problem = await self._run_hook(rec, "setup", lambda: instance.setup(ctx), timeout)
            if problem is None:
                problem = await self._run_hook(rec, "start", instance.start, timeout)
            if problem is not None:
                teardown = await self._run_hook(
                    rec, "teardown", instance.teardown, self._settings.stop_timeout_s
                )
                if teardown:
                    problem += f"; {teardown}"
        if problem is not None:
            report = await self._cleanup(rec, self._settings.stop_timeout_s)
            problem += "".join(f"; task refused to stop: {t}" for t in report.refused)
            self._set_state(rec, ModuleState.FAILED, problem)
            self._announce("module.failed", rec)
            return
        self._set_state(rec, ModuleState.RUNNING)
        self._announce("module.started", rec)

    # ================================================================== stop

    async def _stop(
        self, rec: _Record, deadline: float, failed_reason: str | None = None
    ) -> tuple[list[str], CancellationReport]:
        """Stop a RUNNING module. Ends STOPPED, or FAILED if ``failed_reason`` is given."""
        problems: list[str] = []
        self._set_state(rec, ModuleState.STOPPING)
        instance = rec.instance
        if instance is not None:
            for phase, call in (("stop", instance.stop), ("teardown", instance.teardown)):
                budget = min(self._settings.stop_timeout_s, deadline - self._clock())
                problem = await self._run_hook(rec, phase, call, budget)
                if problem:
                    problems.append(f"{rec.name}: {problem}")
        budget = max(min(self._settings.stop_timeout_s, deadline - self._clock()), 0.05)
        report = await self._cleanup(rec, budget)
        problems += [f"{rec.name}: task refused to stop: {t}" for t in report.refused]
        problems += [f"{rec.name}: task error while stopping: {e}" for e in report.errors]
        if failed_reason is not None:
            self._set_state(rec, ModuleState.FAILED, failed_reason)
            self._announce("module.failed", rec)
        else:
            self._set_state(rec, ModuleState.STOPPED, "; ".join(problems))
            self._announce("module.stopped", rec)
        return problems, report

    async def _stop_dependents(self, name: str, deadline: float) -> None:
        for dep_name in reversed(self._dependents(name)):
            dep = self._records[dep_name]
            if dep.state is ModuleState.RUNNING:
                await self._stop(dep, deadline)
                self._set_state(dep, ModuleState.BLOCKED, f"requires '{name}', which stopped")

    async def stop_all(self, deadline: float | None = None) -> StopReport:
        """Stop every running module in reverse start order, within ``deadline``."""
        self._stopping = True
        if deadline is None:
            deadline = self._clock() + self._settings.shutdown_timeout_s
        stopped: list[str] = []
        problems: list[str] = []
        tasks = CancellationReport()
        async with self._lock:
            for name in reversed(self._order):
                rec = self._records[name]
                if rec.state is not ModuleState.RUNNING:
                    continue
                found, report = await self._stop(rec, deadline)
                stopped.append(name)
                problems += found
                tasks = tasks.merge(report)
        for problem in problems:
            logger.warning("Shutdown problem: %s", problem)
        return StopReport(tuple(stopped), tuple(problems), tasks)

    # ================================================================== failures and restarts

    def on_task_failure(self, owner: str, task_name: str, exc: BaseException) -> None:
        """TaskSupervisor hook: a module's background task crashed."""
        if self._stopping or task_name.startswith(LIFECYCLE_PREFIX):
            return
        rec = self._records.get(owner)
        if rec is None or rec.state is not ModuleState.RUNNING:
            return
        reason = f"task '{task_name}' crashed: {type(exc).__name__}"
        with contextlib.suppress(NovaError):
            self._supervisor.spawn(
                self._handle_failure(owner, reason), owner="kernel", name=f"recover.{owner}"
            )

    async def _handle_failure(self, name: str, reason: str) -> None:
        rec = self._records[name]
        async with self._lock:
            if rec.state is not ModuleState.RUNNING or self._stopping:
                return
            deadline = self._clock() + self._settings.shutdown_timeout_s
            await self._stop_dependents(name, deadline)
            await self._stop(rec, deadline, failed_reason=reason)
            if rec.manifest is None or rec.manifest.restart is not RestartPolicy.ON_FAILURE:
                return
            now = self._clock()
            window = self._settings.restart_window_s
            while rec.failures and now - rec.failures[0] > window:
                rec.failures.popleft()
            if len(rec.failures) >= self._settings.max_restarts:
                self._set_state(
                    rec,
                    ModuleState.FAILED,
                    f"{reason}; not restarted: {len(rec.failures)} restarts within "
                    f"{window:g}s already",
                )
                return
            rec.failures.append(now)
            delay = float(2 ** (len(rec.failures) - 1))
        logger.warning("Restarting module %s in %gs (%s)", name, delay, reason)
        await self._sleep(delay)
        async with self._lock:
            if self._stopping or self.state(name) is not ModuleState.FAILED:
                return
            rec.restarts += 1
            await self._start_if_possible(rec)
            if rec.state is ModuleState.RUNNING:
                for dep_name in self._dependents(name):
                    await self._start_if_possible(self._records[dep_name])

    # ================================================================== enable / disable

    async def set_enabled(self, name: str, enabled: bool) -> ModuleStatus:
        """Turn a module on or off now, and remember the choice in the database."""
        rec = self._record(name)
        if rec.invalid:
            raise ModuleError(
                f"Module '{name}' is invalid and cannot be turned on or off", detail=rec.reason
            )
        if self._stopping:
            raise ModuleError("NOVA is shutting down")
        self._storage.set_setting(ENABLED_KEY_PREFIX + name, enabled)
        rec.enabled, rec.enabled_source = enabled, SOURCE_SAVED
        async with self._lock:
            deadline = self._clock() + self._settings.shutdown_timeout_s
            if not enabled:
                await self._stop_dependents(name, deadline)
                if rec.state is ModuleState.RUNNING:
                    await self._stop(rec, deadline)
                self._set_state(rec, ModuleState.DISABLED, f"turned off ({SOURCE_SAVED})")
            else:
                await self._start_if_possible(rec)
                if rec.state is ModuleState.RUNNING:
                    for dep_name in self._dependents(name):
                        await self._start_if_possible(self._records[dep_name])
        return next(s for s in self.statuses() if s.name == name)

    # ================================================================== health

    def summary(self) -> tuple[bool, str]:
        """(healthy, one-line summary) for the health report."""
        if not self._records:
            return True, "no modules installed (built-in modules arrive in later milestones)"
        counts: dict[ModuleState, int] = {}
        for rec in self._records.values():
            counts[rec.state] = counts.get(rec.state, 0) + 1
        text = ", ".join(f"{n} {s.value.lower()}" for s, n in sorted(counts.items()))
        healthy = not (counts.get(ModuleState.FAILED) or counts.get(ModuleState.BLOCKED))
        return healthy, text
