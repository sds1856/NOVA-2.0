"""Service health report: every core service states OK, DEGRADED or FAILED, with a reason.

Failures are never hidden: anything that is not OK is shown at startup and in
``nova --diagnose``, and is logged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class ServiceState(StrEnum):
    OK = "OK"
    DEGRADED = "DEGRADED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class ServiceHealth:
    name: str
    state: ServiceState
    reason: str = ""
    notes: tuple[str, ...] = ()


@dataclass(slots=True)
class HealthReport:
    services: dict[str, ServiceHealth] = field(default_factory=lambda: {})

    def set(
        self,
        name: str,
        state: ServiceState,
        reason: str = "",
        notes: tuple[str, ...] = (),
    ) -> ServiceHealth:
        health = ServiceHealth(name, state, reason, notes)
        self.services[name] = health
        return health

    def get(self, name: str) -> ServiceHealth | None:
        return self.services.get(name)

    @property
    def problems(self) -> list[ServiceHealth]:
        return [s for s in self.services.values() if s.state is not ServiceState.OK]

    @property
    def overall(self) -> ServiceState:
        states = {s.state for s in self.services.values()}
        if ServiceState.FAILED in states:
            return ServiceState.FAILED
        if ServiceState.DEGRADED in states:
            return ServiceState.DEGRADED
        return ServiceState.OK
