"""The orb's states driven by NOVA's real status backend (automated counterpart of the
Windows manual checklist, step 6.4).

The real ``CoreUiBackend`` builds each snapshot from the real health registry and the
lifecycle phase; the window shows it. Each state must appear exactly when the backend
reports it, with the same description for screen readers, and never as decoration.
Watching the orb by eye on a real Windows desktop stays a manual check.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import QApplication

from nova import app
from nova.core.health import ServiceState
from nova.runtime.ui_backend import CoreUiBackend
from nova.ui import platform
from nova.ui.contracts import Phase
from nova.ui.main_window import MainWindow
from nova.ui.viewmodels.core_state import CoreState
from nova.ui.widgets.announce import watch_announcements
from nova.ui.widgets.orb import STATE_DESCRIPTIONS
from tests.gui.test_settings import start


@pytest.fixture(autouse=True)
def _still(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)


class Lifecycle:
    def __init__(self) -> None:
        self.phase = Phase.STARTING

    def __call__(self) -> Phase:
        return self.phase


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    core = start()
    yield core
    core.close()


def backend_for(services: app.CoreServices, lifecycle: Lifecycle) -> CoreUiBackend:
    return CoreUiBackend(
        health=services.health,
        kernel=app.create_kernel(services, ()),
        connectivity=services.connectivity,
        settings=services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=app.APP_NAME,
        version="test",
        phase=lifecycle,
        config_file=services.paths.config_file,
        config_sources=services.config.sources,
        config_problems=(),
    )


def show(window: MainWindow, backend: CoreUiBackend) -> tuple[CoreState, str, str]:
    """Refresh from the backend as the GUI does; what the orb and its reader now say."""
    window.apply_status(backend.refresh())
    QApplication.processEvents()
    orb = window.chat_page.orb
    node = QAccessible.queryAccessibleInterface(orb)
    assert node is not None
    assert node.text(QAccessible.Text.Name) == "NOVA core"
    return orb.state, node.text(QAccessible.Text.Description), orb.toolTip()


def test_the_orb_follows_the_real_backend_through_every_state(
    qapp: QApplication, services: app.CoreServices
) -> None:
    lifecycle = Lifecycle()
    backend = backend_for(services, lifecycle)
    window = MainWindow(backend)
    window.resize(1440, 900)
    window.show()
    heard: list[str] = []
    stop = watch_announcements(lambda text, _assertive: heard.append(text))
    try:
        assert window.chat_page.orb.state is CoreState.BOOTING  # before any snapshot

        steps: list[tuple[str, CoreState]] = []

        lifecycle.phase = Phase.STARTING
        steps.append(("kernel starting", show(window, backend)[0]))

        lifecycle.phase = Phase.RUNNING
        steps.append(("running, all services OK", show(window, backend)[0]))

        services.health.set("storage", ServiceState.DEGRADED, "database is slow")
        steps.append(("a service degraded", show(window, backend)[0]))

        services.health.set("storage", ServiceState.OK, "ok again")
        steps.append(("recovered", show(window, backend)[0]))

        services.health.set("storage", ServiceState.FAILED, "database lost")
        steps.append(("a service failed", show(window, backend)[0]))

        services.health.set("storage", ServiceState.OK, "ok again")
        lifecycle.phase = Phase.STOPPING
        steps.append(("shutting down", show(window, backend)[0]))

        assert steps == [
            ("kernel starting", CoreState.BOOTING),
            ("running, all services OK", CoreState.IDLE),
            ("a service degraded", CoreState.DEGRADED),
            ("recovered", CoreState.IDLE),
            ("a service failed", CoreState.ERROR),
            ("shutting down", CoreState.SHUTTING_DOWN),
        ]
        # Each change of health is announced once, naming what happened.
        assert any(text.startswith("NOVA: Degraded") for text in heard), heard
        assert any("storage" in text for text in heard), heard
    finally:
        stop()
        window.close()


@pytest.mark.parametrize(
    ("phase", "problem", "expected"),
    [
        (Phase.STARTING, None, CoreState.BOOTING),
        (Phase.RUNNING, None, CoreState.IDLE),
        (Phase.RUNNING, ServiceState.DEGRADED, CoreState.DEGRADED),
        (Phase.RUNNING, ServiceState.FAILED, CoreState.ERROR),
        (Phase.STOPPING, None, CoreState.SHUTTING_DOWN),
    ],
)  # fmt: skip
def test_each_state_is_described_to_screen_readers(
    qapp: QApplication,
    services: app.CoreServices,
    phase: Phase,
    problem: ServiceState | None,
    expected: CoreState,
) -> None:
    lifecycle = Lifecycle()
    lifecycle.phase = phase
    if problem is not None:
        services.health.set("connectivity", problem, "probe trouble")
    backend = backend_for(services, lifecycle)
    window = MainWindow(backend)
    window.resize(1440, 900)
    window.show()
    try:
        state, description, tooltip = show(window, backend)
        assert state is expected
        assert description == STATE_DESCRIPTIONS[expected]
        assert tooltip == description
    finally:
        window.close()


def test_a_healthy_running_nova_is_never_shown_degraded_or_failed(
    qapp: QApplication, services: app.CoreServices
) -> None:
    lifecycle = Lifecycle()
    lifecycle.phase = Phase.RUNNING
    backend = backend_for(services, lifecycle)
    window = MainWindow(backend)
    window.resize(1440, 900)
    window.show()
    try:
        seen = {show(window, backend)[0] for _ in range(10)}  # ten refreshes, as every second
        assert seen == {CoreState.IDLE}
    finally:
        window.close()
