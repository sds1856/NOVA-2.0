"""The status panel's content, mapped from snapshots without Qt (M4.7)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from nova.ui.contracts import (
    Health,
    ModuleInfo,
    NetworkState,
    NetworkStatus,
    Phase,
    ServiceStatus,
    StatusSnapshot,
)
from nova.ui.viewmodels.core_state import CoreState
from nova.ui.viewmodels.status_panel import (
    CORE_SERVICES,
    NOT_REPORTED,
    WAITING,
    StatusPanelModel,
    StatusRow,
    Tone,
    format_uptime,
    status_panel_model,
)
from tests.ui.snapshots import kernel_status, snapshot

ALL_SERVICES = tuple(name for name, _ in CORE_SERVICES)


def all_services(**overrides: tuple[Health, str]) -> tuple[ServiceStatus, ...]:
    return tuple(
        ServiceStatus(name, *overrides.get(name, (Health.OK, f"{name} fine")))
        for name in ALL_SERVICES
    )


def running(**changes: object) -> StatusSnapshot:
    base = replace(snapshot(kernel=kernel_status({"recorder": "RUNNING"})), services=all_services())
    return replace(base, **changes)  # type: ignore[arg-type]


def rows(model: StatusPanelModel) -> list[StatusRow]:
    return [row for section in model.sections for row in section.rows]


def all_text(model: StatusPanelModel) -> str:
    parts = [model.headline.title, model.headline.detail]
    for section in model.sections:
        parts.append(section.title)
        for row in section.rows:
            parts += [row.label, row.value, row.detail, row.accessible_text]
    return "\n".join(parts)


# ---------------------------------------------------------------- loading


def test_before_the_first_snapshot_everything_is_waiting() -> None:
    model = status_panel_model(None)
    assert model.headline.title == "Starting"
    assert model.tone is Tone.PENDING
    assert {row.value for row in rows(model)} == {WAITING}
    assert {row.tone for row in rows(model)} == {Tone.PENDING}
    assert "OK" not in all_text(model)


def test_the_waiting_layout_matches_the_live_one() -> None:
    """Same sections and rows, so the panel only updates text when status arrives."""
    waiting = status_panel_model(None)
    live = status_panel_model(running())
    assert [s.key for s in waiting.sections] == [s.key for s in live.sections]
    for before, after in zip(waiting.sections, live.sections, strict=True):
        assert [r.key for r in before.rows] == [r.key for r in after.rows]


def test_starting_without_a_kernel_says_so() -> None:
    model = status_panel_model(
        replace(snapshot(phase=Phase.STARTING), services=(), kernel=None, overall=Health.UNKNOWN)
    )
    assert model.row("overall").value == NOT_REPORTED
    assert model.row("phase").value == "Starting"
    assert model.row("kernel").value == "Not started yet"
    for key in ("modules", "events", "dropped", "workers"):
        assert model.row(key).value == NOT_REPORTED
        assert model.row(key).tone is Tone.PENDING
    for name in ALL_SERVICES:
        assert model.row(f"service:{name}").value == NOT_REPORTED


# ---------------------------------------------------------------- services


def test_all_services_are_listed_in_order() -> None:
    model = status_panel_model(running())
    services = next(s for s in model.sections if s.key == "services")
    assert [r.key for r in services.rows] == [f"service:{name}" for name in ALL_SERVICES]
    assert [r.label for r in services.rows] == [label for _, label in CORE_SERVICES]
    assert len(services.rows) == 9  # seven core services, the AI layer and resources


def test_a_missing_service_is_shown_as_not_reported() -> None:
    present = tuple(s for s in all_services() if s.name != "modules")
    model = status_panel_model(running(services=present))
    row = model.row("service:modules")
    assert (row.value, row.tone) == (NOT_REPORTED, Tone.PENDING)


def test_an_extra_service_is_listed_after_the_seven() -> None:
    extra = (*all_services(), ServiceStatus("voice", Health.DEGRADED, "not installed"))
    model = status_panel_model(running(services=extra))
    services = next(s for s in model.sections if s.key == "services")
    assert services.rows[-1] == StatusRow(
        "service:voice", "voice", "Degraded", Tone.WARNING, "not installed"
    )


@pytest.mark.parametrize(
    ("health", "value", "tone"),
    [
        (Health.OK, "OK", Tone.OK),
        (Health.DEGRADED, "Degraded", Tone.WARNING),
        (Health.FAILED, "Failed", Tone.ERROR),
        (Health.UNKNOWN, NOT_REPORTED, Tone.PENDING),
    ],
)
def test_service_health_and_reason(health: Health, value: str, tone: Tone) -> None:
    model = status_panel_model(running(services=all_services(storage=(health, "disk is slow"))))
    row = model.row("service:storage")
    assert (row.value, row.tone, row.detail) == (value, tone, "disk is slow")
    assert row.accessible_text == f"Storage: {value}. disk is slow"


# ---------------------------------------------------------------- overview and headline


@pytest.mark.parametrize(
    ("overall", "value", "tone"),
    [
        (Health.OK, "OK", Tone.OK),
        (Health.DEGRADED, "Degraded", Tone.WARNING),
        (Health.FAILED, "Failed", Tone.ERROR),
        (Health.UNKNOWN, NOT_REPORTED, Tone.PENDING),
    ],
)
def test_overall_health(overall: Health, value: str, tone: Tone) -> None:
    row = status_panel_model(running(overall=overall)).row("overall")
    assert (row.value, row.tone) == (value, tone)


@pytest.mark.parametrize(
    ("phase", "value"),
    [
        (Phase.STARTING, "Starting"),
        (Phase.RUNNING, "Running"),
        (Phase.STOPPING, "Stopping"),
        (Phase.STOPPED, "Stopped"),
        (Phase.FAILED, "Failed to start"),
    ],
)
def test_phase(phase: Phase, value: str) -> None:
    assert status_panel_model(running(phase=phase)).row("phase").value == value


@pytest.mark.parametrize(
    ("snap", "state", "tone"),
    [
        (running(), CoreState.IDLE, Tone.OK),
        (running(overall=Health.DEGRADED), CoreState.DEGRADED, Tone.WARNING),
        (running(overall=Health.FAILED), CoreState.ERROR, Tone.ERROR),
        (running(phase=Phase.FAILED), CoreState.ERROR, Tone.ERROR),
        (running(phase=Phase.STARTING), CoreState.BOOTING, Tone.PENDING),
        (running(phase=Phase.STOPPING), CoreState.SHUTTING_DOWN, Tone.NEUTRAL),
    ],
)
def test_headline_matches_the_core_state(
    snap: StatusSnapshot, state: CoreState, tone: Tone
) -> None:
    model = status_panel_model(snap)
    assert model.headline.state is state
    assert model.tone is tone


# ---------------------------------------------------------------- kernel


def test_a_running_kernel() -> None:
    kernel = replace(
        kernel_status({"recorder": "RUNNING", "clock": "RUNNING"}),
        events_published=12345,
        active_tasks=3,
        busy_threads=1,
        max_workers=4,
        max_loop_lag_ms=2.6,
    )
    model = status_panel_model(running(kernel=kernel))
    assert (model.row("kernel").value, model.row("kernel").tone) == ("Running", Tone.OK)
    assert model.row("modules").value == "2 of 2 running"
    assert model.row("events").value == "12,345 published"
    assert (model.row("dropped").value, model.row("dropped").tone) == ("0", Tone.OK)
    assert model.row("workers").value == "3 tasks · 1/4 busy"
    assert "event-loop lag up to 3 ms" in model.row("workers").detail
    with pytest.raises(KeyError):
        model.row("warnings")  # only listed when there are warnings


def test_dropped_events_are_a_warning() -> None:
    kernel = replace(kernel_status(), events_dropped=1234)
    row = status_panel_model(running(kernel=kernel)).row("dropped")
    assert (row.value, row.tone) == ("1,234", Tone.WARNING)
    assert "not delivered" in row.detail


def test_kernel_warnings_are_listed() -> None:
    kernel = kernel_status(warnings=("loop lag 900 ms", "slow handler"))
    row = status_panel_model(running(kernel=kernel)).row("warnings")
    assert (row.value, row.tone) == ("2", Tone.WARNING)
    assert row.detail == "loop lag 900 ms; slow handler"


def test_no_modules_installed() -> None:
    row = status_panel_model(running(kernel=kernel_status({}))).row("modules")
    assert (row.value, row.tone) == ("None installed", Tone.NEUTRAL)


def test_failed_and_blocked_modules_are_named_with_their_reason() -> None:
    kernel = replace(
        kernel_status(),
        modules=(
            ModuleInfo("recorder", "RUNNING"),
            ModuleInfo("clock", "FAILED", "start() raised TimeoutError"),
            ModuleInfo("alarm", "BLOCKED"),
        ),
    )
    row = status_panel_model(running(kernel=kernel)).row("modules")
    assert (row.value, row.tone) == ("1 of 3 running", Tone.WARNING)
    assert row.detail == "clock: failed (start() raised TimeoutError); alarm: blocked"


def test_disabled_modules_are_mentioned_but_not_a_problem() -> None:
    kernel = kernel_status({"recorder": "RUNNING", "extra": "DISABLED"})
    row = status_panel_model(running(kernel=kernel)).row("modules")
    assert (row.value, row.tone, row.detail) == ("1 of 2 running", Tone.OK, "extra: disabled")


@pytest.mark.parametrize(
    ("phase", "is_running", "value", "tone"),
    [
        (Phase.FAILED, False, "Failed to start", Tone.ERROR),
        (Phase.STOPPED, False, "Stopped", Tone.NEUTRAL),
        (Phase.STOPPING, False, "Stopped", Tone.NEUTRAL),
        (Phase.STARTING, False, "Starting", Tone.PENDING),
        (Phase.RUNNING, False, "Not running", Tone.ERROR),
        (Phase.RUNNING, True, "Running", Tone.OK),
    ],
)
def test_kernel_state(phase: Phase, is_running: bool, value: str, tone: Tone) -> None:
    kernel = replace(kernel_status(), running=is_running)
    row = status_panel_model(running(phase=phase, kernel=kernel)).row("kernel")
    assert (row.value, row.tone) == (value, tone)


# ---------------------------------------------------------------- network, privacy, about


@pytest.mark.parametrize(
    ("state", "targets", "value", "tone"),
    [
        (NetworkState.NOT_CHECKED, 0, "No network traffic", Tone.OK),
        (NetworkState.ONLINE, 2, "Online", Tone.OK),
        (NetworkState.OFFLINE, 2, "Offline", Tone.WARNING),
        (NetworkState.UNKNOWN, 2, "Not checked yet", Tone.PENDING),
    ],
)
def test_network(state: NetworkState, targets: int, value: str, tone: Tone) -> None:
    network = NetworkStatus(state, "1 of 2 targets reachable" if targets else "", targets)
    row = status_panel_model(running(network=network)).row("network")
    assert (row.value, row.tone) == (value, tone)
    if state is NetworkState.NOT_CHECKED:
        assert "sends nothing" in row.detail
    else:
        assert row.detail == "1 of 2 targets reachable"


def test_privacy() -> None:
    local = status_panel_model(running(local_only=True)).row("privacy")
    assert (local.value, local.tone) == ("Local only", Tone.OK)
    cloud = status_panel_model(running(local_only=False)).row("privacy")
    assert (cloud.value, cloud.tone) == ("Cloud allowed by settings", Tone.NEUTRAL)
    assert "nothing is sent" in cloud.detail


def test_version_and_uptime() -> None:
    model = status_panel_model(running(version="1.2.3", uptime_s=3725.0))
    assert model.row("version").value == "NOVA 2.0 1.2.3"
    assert model.row("uptime").value == "1 h 02 min"


@pytest.mark.parametrize(
    ("seconds", "text"),
    [
        (-5, "Less than a minute"),
        (0, "Less than a minute"),
        (59.9, "Less than a minute"),
        (60, "1 min"),
        (59 * 60 + 59, "59 min"),
        (3600, "1 h 00 min"),
        (86399, "23 h 59 min"),
        (86400 * 3 + 3600 * 4 + 120, "3 d 4 h"),
    ],
)
def test_format_uptime(seconds: float, text: str) -> None:
    assert format_uptime(seconds) == text


# ---------------------------------------------------------------- stability, honesty


def test_a_new_snapshot_with_nothing_new_maps_to_the_same_model() -> None:
    """Snapshots arrive every second; within the same minute (and the same rounded loop
    lag) the panel content is identical, so the widgets repaint nothing."""
    first = running(sequence=1, uptime_s=61.0, kernel=replace(kernel_status(), max_loop_lag_ms=2.4))
    second = running(
        sequence=2, uptime_s=62.0, kernel=replace(kernel_status(), max_loop_lag_ms=2.3)
    )
    assert status_panel_model(first) == status_panel_model(second)
    later = replace(second, uptime_s=121.0)
    assert status_panel_model(later) != status_panel_model(second)


def test_degraded_is_never_shown_as_ok() -> None:
    snap = running(
        overall=Health.DEGRADED,
        services=all_services(secrets=(Health.DEGRADED, "Credential Manager locked")),
    )
    model = status_panel_model(snap)
    assert model.row("overall").value == "Degraded"
    assert model.row("service:secrets").detail == "Credential Manager locked"
    assert model.headline.title == "Degraded"


def test_every_row_has_text_not_only_a_colour() -> None:
    for snap in (None, running(), running(overall=Health.FAILED, phase=Phase.FAILED)):
        for row in rows(status_panel_model(snap)):
            assert row.label
            assert row.value
