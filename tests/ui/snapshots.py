"""Builders for ``StatusSnapshot`` values in UI tests (Qt-free)."""

from __future__ import annotations

from nova.ui.contracts import (
    Health,
    KernelStatus,
    ModuleInfo,
    NetworkState,
    NetworkStatus,
    Phase,
    ServiceStatus,
    StatusSnapshot,
)

SERVICE_NAMES = ("config", "logging", "storage", "secrets", "connectivity")


def kernel_status(
    modules: dict[str, str] | None = None, warnings: tuple[str, ...] = ()
) -> KernelStatus:
    infos = tuple(ModuleInfo(name, state, "") for name, state in (modules or {}).items())
    return KernelStatus(
        running=True,
        modules=infos,
        events_published=3,
        events_dropped=0,
        active_tasks=1,
        busy_threads=0,
        max_workers=4,
        max_loop_lag_ms=2.5,
        warnings=warnings,
    )


def snapshot(
    *,
    phase: Phase = Phase.RUNNING,
    overall: Health = Health.OK,
    services: dict[str, Health] | None = None,
    kernel: KernelStatus | None = None,
    sequence: int = 1,
) -> StatusSnapshot:
    health = services or dict.fromkeys(SERVICE_NAMES, Health.OK)
    return StatusSnapshot(
        sequence=sequence,
        phase=phase,
        overall=overall,
        services=tuple(
            ServiceStatus(n, h, "" if h is Health.OK else "x") for n, h in health.items()
        ),
        kernel=kernel_status() if kernel is None else kernel,
        network=NetworkStatus(NetworkState.NOT_CHECKED, "", 0),
        local_only=True,
        app_name="NOVA 2.0",
        version="0.1.0",
        data_folder="C:/Users/test/AppData/Local/NOVA",
        uptime_s=12.0,
    )
