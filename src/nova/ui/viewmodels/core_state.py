"""The state of NOVA's core, as the window headline and (M4.5) the orb show it.

There are exactly five states, all derived from a real ``StatusSnapshot``: there is no
"thinking", "listening" or "speaking" state until a later milestone adds the real
feature behind it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nova.ui.contracts import Health, Phase, StatusSnapshot

PROBLEM_MODULE_STATES = frozenset({"FAILED", "BLOCKED"})


class CoreState(StrEnum):
    BOOTING = "booting"
    IDLE = "idle"  # running, everything OK
    DEGRADED = "degraded"  # running, but something needs attention
    ERROR = "error"  # a service or the kernel failed
    SHUTTING_DOWN = "shutting down"


@dataclass(frozen=True, slots=True)
class CoreHeadline:
    state: CoreState
    title: str
    detail: str


def problem_modules(snapshot: StatusSnapshot) -> tuple[str, ...]:
    if snapshot.kernel is None:
        return ()
    return tuple(m.name for m in snapshot.kernel.modules if m.state in PROBLEM_MODULE_STATES)


def core_state(snapshot: StatusSnapshot | None) -> CoreState:
    if snapshot is None or snapshot.phase is Phase.STARTING:
        return CoreState.BOOTING
    if snapshot.phase in (Phase.STOPPING, Phase.STOPPED):
        return CoreState.SHUTTING_DOWN
    if snapshot.phase is Phase.FAILED or snapshot.overall is Health.FAILED:
        return CoreState.ERROR
    if (
        snapshot.overall is not Health.OK
        or problem_modules(snapshot)
        or (snapshot.kernel is not None and snapshot.kernel.warnings)
    ):
        return CoreState.DEGRADED  # UNKNOWN health is shown, never assumed OK
    return CoreState.IDLE


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def core_headline(snapshot: StatusSnapshot | None) -> CoreHeadline:
    state = core_state(snapshot)
    if snapshot is None:
        return CoreHeadline(state, "Starting", "Waiting for the first status report")
    if state is CoreState.BOOTING:
        return CoreHeadline(state, "Starting", "Starting the kernel and modules")
    if state is CoreState.SHUTTING_DOWN:
        title = "Stopped" if snapshot.phase is Phase.STOPPED else "Shutting down"
        return CoreHeadline(state, title, "Stopping modules and saving data")
    if state is CoreState.ERROR:
        if snapshot.phase is Phase.FAILED:
            return CoreHeadline(state, "Kernel failed", "See the status panel and the log")
        failed = [s.name for s in snapshot.services if s.health is Health.FAILED]
        return CoreHeadline(state, "Service failure", "Failed: " + ", ".join(failed))
    if state is CoreState.DEGRADED:
        parts: list[str] = []
        attention = [s.name for s in snapshot.services if s.health is not Health.OK]
        if attention:
            verb = " needs attention" if len(attention) == 1 else " need attention"
            parts.append(_plural(len(attention), "service") + verb)
        modules = problem_modules(snapshot)
        if modules:
            parts.append(_plural(len(modules), "module") + " not running")
        if snapshot.kernel is not None and snapshot.kernel.warnings:
            parts.append(_plural(len(snapshot.kernel.warnings), "kernel warning"))
        if snapshot.overall is Health.UNKNOWN and not parts:
            parts.append("health not reported yet")
        return CoreHeadline(state, "Degraded", "; ".join(parts))
    kernel = snapshot.kernel
    detail = "All services OK"
    if kernel is not None:
        detail += f" · {kernel.modules_running} of {_plural(len(kernel.modules), 'module')} running"
    return CoreHeadline(state, "Ready", detail)
