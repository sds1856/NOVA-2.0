"""The UI contracts: plain, frozen data that loads without Qt or the core."""

from __future__ import annotations

import dataclasses
import subprocess
import sys

import pytest

from nova.ui.contracts import (
    Health,
    KernelStatus,
    ModuleInfo,
    NetworkState,
    NetworkStatus,
    Phase,
    ServiceStatus,
    StatusSnapshot,
    UiPreferences,
)


def make_snapshot() -> StatusSnapshot:
    return StatusSnapshot(
        sequence=1,
        phase=Phase.RUNNING,
        overall=Health.OK,
        services=(ServiceStatus("storage", Health.OK, "nova.db"),),
        kernel=KernelStatus(
            running=True,
            modules=(ModuleInfo("a", "RUNNING"), ModuleInfo("b", "DISABLED")),
            events_published=3,
            events_dropped=0,
            active_tasks=2,
            busy_threads=0,
            max_workers=4,
            max_loop_lag_ms=1.5,
        ),
        network=NetworkStatus(NetworkState.NOT_CHECKED, "no targets", 0),
        local_only=False,
        app_name="NOVA 2.0",
        version="0.1.0",
        data_folder="C:/x",
        uptime_s=1.0,
    )


def test_snapshots_are_immutable() -> None:
    snapshot = make_snapshot()
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.sequence = 2  # type: ignore[misc]  # pyright: ignore[reportAttributeAccessIssue]
    assert isinstance(snapshot.services, tuple)


def test_modules_running_counts_running_modules_only() -> None:
    kernel = make_snapshot().kernel
    assert kernel is not None
    assert kernel.modules_running == 1


def test_preference_defaults_match_the_approved_ui_settings() -> None:
    prefs = UiPreferences()
    assert prefs.reduce_motion == "system"
    assert prefs.tray_icon is True
    assert {f.name for f in dataclasses.fields(UiPreferences)} == {"reduce_motion", "tray_icon"}


def test_contracts_load_without_qt_or_the_core() -> None:
    code = (
        "import sys, nova.ui.contracts\n"
        "bad = [m for m in sys.modules if m.startswith(('PySide6', 'shiboken6', 'nova.core'))]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)  # noqa: S603
