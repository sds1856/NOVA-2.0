"""The core state shown in the window comes only from real snapshot values."""

from __future__ import annotations

import pytest

from nova.ui.contracts import Health, Phase
from nova.ui.viewmodels.core_state import CoreState, core_headline, core_state
from tests.ui.snapshots import kernel_status, snapshot


def test_exactly_the_five_approved_states() -> None:
    assert {s.value for s in CoreState} == {
        "booting",
        "idle",
        "degraded",
        "error",
        "shutting down",
    }  # no thinking / listening / speaking until a milestone adds the real feature


def test_no_snapshot_yet_is_booting() -> None:
    headline = core_headline(None)
    assert headline.state is CoreState.BOOTING
    assert headline.title == "Starting"


@pytest.mark.parametrize(
    ("phase", "state", "title"),
    [
        (Phase.STARTING, CoreState.BOOTING, "Starting"),
        (Phase.STOPPING, CoreState.SHUTTING_DOWN, "Shutting down"),
        (Phase.STOPPED, CoreState.SHUTTING_DOWN, "Stopped"),
        (Phase.FAILED, CoreState.ERROR, "Kernel failed"),
    ],
)
def test_phases(phase: Phase, state: CoreState, title: str) -> None:
    headline = core_headline(snapshot(phase=phase))
    assert (headline.state, headline.title) == (state, title)


def test_running_and_healthy_is_idle_with_real_module_counts() -> None:
    kernel = kernel_status({"a": "RUNNING", "b": "RUNNING", "c": "DISABLED"})
    headline = core_headline(snapshot(kernel=kernel))
    assert headline.state is CoreState.IDLE
    assert headline.title == "Ready"
    assert headline.detail == "All services OK · 2 of 3 modules running"


def test_a_degraded_service_is_degraded() -> None:
    services = {"storage": Health.OK, "secrets": Health.DEGRADED}
    headline = core_headline(snapshot(overall=Health.DEGRADED, services=services))
    assert headline.state is CoreState.DEGRADED
    assert headline.detail == "1 service needs attention"


def test_a_failed_or_blocked_module_is_degraded_even_if_services_are_ok() -> None:
    kernel = kernel_status({"a": "FAILED", "b": "BLOCKED", "c": "RUNNING"})
    headline = core_headline(snapshot(kernel=kernel))
    assert headline.state is CoreState.DEGRADED
    assert headline.detail == "2 modules not running"


def test_kernel_warnings_are_degraded() -> None:
    headline = core_headline(snapshot(kernel=kernel_status(warnings=("slow loop",))))
    assert headline.state is CoreState.DEGRADED
    assert headline.detail == "1 kernel warning"


def test_unknown_health_is_never_assumed_ok() -> None:
    headline = core_headline(snapshot(overall=Health.UNKNOWN, services={}))
    assert headline.state is CoreState.DEGRADED
    assert headline.detail == "health not reported yet"


def test_a_failed_service_is_an_error_naming_it() -> None:
    services = {"storage": Health.FAILED, "secrets": Health.DEGRADED, "config": Health.OK}
    headline = core_headline(snapshot(overall=Health.FAILED, services=services))
    assert headline.state is CoreState.ERROR
    assert headline.detail == "Failed: storage"


def test_core_state_matches_headline() -> None:
    snap = snapshot(phase=Phase.STOPPING)
    assert core_state(snap) is core_headline(snap).state
