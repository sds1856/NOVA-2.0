"""The live system status panel (M4.7): real values, honest states, few repaints."""

from __future__ import annotations

import io
import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, QThread, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from nova import app
from nova.core.health import ServiceState
from nova.core.redaction import REDACTOR
from nova.ui import platform
from nova.ui.contracts import Health, ModuleInfo, NetworkState, NetworkStatus, Phase
from nova.ui.main_window import MainWindow
from nova.ui.status_bridge import StatusBridge
from nova.ui.viewmodels.status_panel import CORE_SERVICES, NOT_REPORTED, WAITING, Tone
from nova.ui.widgets.status_panel import StatusPanel
from tests.fakes import memory_store_factory
from tests.gui.fakes import FakeBackend
from tests.gui.test_chat import PaintCounter
from tests.runtime.conftest import make_backend
from tests.ui.snapshots import kernel_status
from tests.ui.test_status_panel_model import running


@pytest.fixture
def panel(qapp: QApplication) -> Iterator[StatusPanel]:
    widget = StatusPanel()
    widget.resize(340, 900)
    widget.show()
    QApplication.processEvents()
    yield widget
    widget.close()
    widget.deleteLater()


@pytest.fixture
def window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MainWindow]:
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)
    win = MainWindow(FakeBackend())
    win.resize(1600, 900)
    win.show()
    QApplication.processEvents()
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


def panel_text(panel: StatusPanel) -> str:
    parts: list[str] = []
    for widget in [panel, *panel.findChildren(QWidget)]:
        parts += [widget.accessibleName(), widget.toolTip()]
        if isinstance(widget, QLabel):
            parts.append(widget.text())
    return "\n".join(parts)


# ---------------------------------------------------------------- content


def test_before_any_status_every_row_is_waiting(panel: StatusPanel) -> None:
    assert panel.headline.text() == "Starting"
    assert panel.headline_dot.tone is Tone.PENDING
    values = {
        row.value.text() for section in panel.sections.values() for row in section.rows.values()
    }
    assert values == {WAITING}


def test_the_panel_shows_every_field_of_a_snapshot(panel: StatusPanel) -> None:
    kernel = replace(
        kernel_status({"recorder": "RUNNING", "clock": "RUNNING"}),
        events_published=1284,
        events_dropped=0,
    )
    panel.apply_status(running(kernel=kernel, uptime_s=3725.0, version="0.1.0"))
    expected = {
        "overall": "OK",
        "phase": "Running",
        "kernel": "Running",
        "modules": "2 of 2 running",
        "events": "1,284 published",
        "dropped": "0",
        "network": "No network traffic",
        "privacy": "Local only",
        "version": "NOVA 2.0 0.1.0",
        "uptime": "1 h 02 min",
    }
    for key, value in expected.items():
        assert panel.row(key).value.text() == value, key
    for name, label in CORE_SERVICES:
        row = panel.row(f"service:{name}")
        assert (row.label.text(), row.value.text()) == (label, "OK")
    assert panel.headline.text() == "Ready"
    assert panel.headline_dot.tone is Tone.OK
    assert panel.row("uptime").accessibleName() == "Uptime: 1 h 02 min"


def test_problems_show_their_reason_and_ok_details_are_tooltips(panel: StatusPanel) -> None:
    from tests.ui.test_status_panel_model import all_services

    snap = running(
        overall=Health.DEGRADED,
        services=all_services(secrets=(Health.DEGRADED, "Credential Manager locked")),
    )
    panel.apply_status(snap)
    secrets = panel.row("service:secrets")
    assert secrets.value.text() == "Degraded"
    assert secrets.dot.tone is Tone.WARNING
    assert secrets.detail.isVisible()
    assert secrets.detail.text() == "Credential Manager locked"
    storage = panel.row("service:storage")
    assert not storage.detail.isVisible()
    assert storage.toolTip() == "storage fine"
    assert panel.headline.text() == "Degraded"


def test_error_state(panel: StatusPanel) -> None:
    from tests.ui.test_status_panel_model import all_services

    snap = running(
        phase=Phase.FAILED,
        overall=Health.FAILED,
        kernel=None,
        services=all_services(kernel=(Health.FAILED, "start-up failed")),
    )
    panel.apply_status(snap)
    assert panel.headline.text() == "Kernel failed"
    assert panel.headline_dot.tone is Tone.ERROR
    assert panel.row("kernel").value.text() == "Failed to start"
    assert panel.row("service:kernel").detail.text() == "start-up failed"
    assert panel.row("events").value.text() == NOT_REPORTED


def test_module_problems_dropped_events_and_offline_network(panel: StatusPanel) -> None:
    kernel = replace(
        kernel_status(),
        modules=(ModuleInfo("recorder", "RUNNING"), ModuleInfo("clock", "FAILED", "timeout")),
        events_dropped=4,
    )
    network = NetworkStatus(NetworkState.OFFLINE, "0 of 1 target reachable", 1)
    panel.apply_status(running(kernel=kernel, network=network, overall=Health.DEGRADED))
    assert panel.row("modules").detail.text() == "clock: failed (timeout)"
    assert panel.row("dropped").value.text() == "4"
    assert panel.row("dropped").dot.tone is Tone.WARNING
    assert panel.row("network").value.text() == "Offline"
    assert panel.row("network").detail.text() == "0 of 1 target reachable"


def test_an_extra_service_gets_a_row_and_loses_it_again(panel: StatusPanel) -> None:
    from nova.ui.contracts import ServiceStatus
    from tests.ui.test_status_panel_model import all_services

    panel.apply_status(running(services=(*all_services(), ServiceStatus("voice", Health.OK, ""))))
    assert panel.row("service:voice").value.text() == "OK"
    panel.apply_status(running(services=all_services(), sequence=2))
    QApplication.processEvents()
    with pytest.raises(KeyError):
        panel.row("service:voice")
    assert len(panel.sections["services"].rows) == len(CORE_SERVICES)


def test_long_values_wrap_instead_of_being_cut_off(qapp: QApplication) -> None:
    widget = StatusPanel()
    widget.resize(288, 900)  # the narrow panel
    widget.show()
    try:
        from tests.ui.test_status_panel_model import all_services

        reason = "a very long reason " * 8
        widget.apply_status(running(services=all_services(storage=(Health.DEGRADED, reason))))
        QApplication.processEvents()
        viewport = widget.scroller.viewport().width()
        assert widget.body.width() <= viewport
        for section in widget.sections.values():
            for row in section.rows.values():
                assert row.geometry().right() <= widget.body.width()
    finally:
        widget.deleteLater()


# ---------------------------------------------------------------- secrets


def test_secret_values_never_reach_the_panel_widgets(qapp: QApplication, nova_home: Path) -> None:
    services = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )
    try:
        secret = "sk-test-widget-0123456789abcdefSECRET"  # dummy value
        REDACTOR.register(secret, "test key")
        services.health.set("secrets", ServiceState.DEGRADED, f"key {secret} rejected")
        backend, _ = make_backend(services)
        widget = StatusPanel()
        try:
            widget.apply_status(backend.refresh())
            text = panel_text(widget)
            assert "rejected" in text
            assert secret not in text
            assert "sk-test-widget" not in text
        finally:
            widget.deleteLater()
    finally:
        services.close()


# ---------------------------------------------------------------- updates and threads


def test_snapshots_from_another_thread_arrive_on_the_gui_thread(window: MainWindow) -> None:
    backend = FakeBackend()
    bridge = StatusBridge(backend)
    seen_threads: list[QThread] = []
    original = window.apply_status

    def apply(snapshot: object) -> None:
        seen_threads.append(QThread.currentThread())
        original(snapshot)  # type: ignore[arg-type]

    bridge.status.connect(apply)
    try:
        for sequence in range(1, 6):
            snap = running(sequence=sequence, uptime_s=60.0 * sequence)
            backend.publish_from_thread(snap)
        QTest.qWait(50)
        QApplication.processEvents()
        assert len(seen_threads) == 5
        assert all(thread is QApplication.instance().thread() for thread in seen_threads)  # type: ignore[union-attr]
        assert window.status_panel.row("uptime").value.text() == "5 min"
    finally:
        bridge.close()


def test_many_threads_publishing_never_break_the_panel(window: MainWindow) -> None:
    backend = FakeBackend()
    bridge = StatusBridge(backend)
    bridge.status.connect(window.apply_status)
    try:

        def publish_many(base: int) -> None:
            for i in range(20):
                backend.publish(running(sequence=base * 100 + i, uptime_s=60.0 * i))

        threads = [threading.Thread(target=publish_many, args=(base,)) for base in range(1, 5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        QTest.qWait(50)
        QApplication.processEvents()
        # The highest sequence wins, whatever order the threads ran in.
        assert window.status_panel.row("uptime").value.text() == "19 min"
    finally:
        bridge.close()


def test_an_older_snapshot_never_replaces_a_newer_one(window: MainWindow) -> None:
    window.apply_status(running(sequence=5, overall=Health.OK))
    window.apply_status(running(sequence=3, overall=Health.FAILED))
    assert window.status_panel.row("overall").value.text() == "OK"
    assert window.chat_page.headline.text() == "Ready"
    window.apply_status(running(sequence=6, overall=Health.DEGRADED))
    assert window.status_panel.row("overall").value.text() == "Degraded"


def test_the_panel_never_polls(window: MainWindow) -> None:
    assert window.status_panel.findChildren(QTimer) == []


# ---------------------------------------------------------------- repaints


def test_an_unchanged_status_repaints_nothing(panel: StatusPanel) -> None:
    """A snapshot every second with nothing new (same minute of uptime, same rounded
    loop lag): no widget is touched and nothing repaints."""
    panel.apply_status(running(sequence=1, uptime_s=61.0))
    QApplication.processEvents()
    counter = PaintCounter(panel, *panel.findChildren(QWidget))
    for sequence in range(2, 12):
        assert panel.apply_status(running(sequence=sequence, uptime_s=60.0 + sequence)) == 0
        QApplication.processEvents()
    assert not any(counter.counts.values())


def test_a_change_repaints_only_its_row(panel: StatusPanel) -> None:
    panel.apply_status(running(sequence=1, uptime_s=61.0))
    QApplication.processEvents()
    uptime = panel.row("uptime")
    others = [
        row
        for section in panel.sections.values()
        for row in section.rows.values()
        if row is not uptime
    ]
    watched = [w for row in others for w in (row, *row.findChildren(QWidget))]
    counter = PaintCounter(*watched, *uptime.findChildren(QWidget))
    assert panel.apply_status(running(sequence=2, uptime_s=125.0)) == 1
    QApplication.processEvents()
    assert counter.counts[uptime.value] >= 1
    assert not any(counter.counts[w] for w in watched)


def test_a_hidden_panel_repaints_nothing(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)
    win = MainWindow(FakeBackend())
    win.resize(1000, 700)  # compact layout: the status panel is a closed drawer
    win.show()
    QApplication.processEvents()
    try:
        assert not win.status_shown
        panel = win.status_panel
        counter = PaintCounter(panel, *panel.findChildren(QWidget))
        for sequence in range(1, 5):
            win.apply_status(running(sequence=sequence, uptime_s=600.0 * sequence))
            QApplication.processEvents()
        assert not any(counter.counts.values())
        assert panel.row("uptime").value.text() == "40 min"  # but it is up to date
    finally:
        win.close()
        win.deleteLater()


def test_paint_counter_sees_real_paints(panel: StatusPanel) -> None:
    """Guard for the tests above: the counter does count a real repaint."""
    counter = PaintCounter(panel.headline)
    panel.headline.repaint()
    assert counter.counts[panel.headline] == 1
    assert isinstance(counter, QObject)
