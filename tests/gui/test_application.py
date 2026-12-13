"""The window session (in process, Qt offscreen platform): start-up, live status from
another thread, closing on shutdown, and start-up failures as ``UiUnavailableError``."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

import pytest
from PySide6.QtCore import QTimer, qWarning
from PySide6.QtWidgets import QApplication

from nova.ui import application
from nova.ui.contracts import Phase, StatusSnapshot, UiPreferences, UiUnavailableError
from nova.ui.main_window import MIN_SIZE, WINDOW_TITLE, MainWindow
from nova.ui.tray import Tray
from tests.gui.fakes import FakeBackend
from tests.ui.snapshots import snapshot

OFFSCREEN = {"QT_QPA_PLATFORM": "offscreen"}
GUARD_MS = 10_000


def run_window(
    qapp: QApplication, backend: FakeBackend, steps: Callable[[MainWindow], None]
) -> int:
    """``application.run`` with a guard: if the window does not close by itself within
    GUARD_MS, the event loop is stopped and the test fails (it can never hang)."""
    fired: list[bool] = []
    guard = QTimer()
    guard.setSingleShot(True)
    guard.setInterval(GUARD_MS)
    guard.timeout.connect(lambda: (fired.append(True), qapp.quit()))

    def on_shown(window: MainWindow) -> None:
        guard.start()
        steps(window)

    try:
        code = application.run(backend, on_shown=on_shown, environ=OFFSCREEN)
    finally:
        guard.stop()
    assert not fired, "the window did not close when NOVA stopped"
    return code


@pytest.mark.parametrize(
    ("environ", "platform_name", "problem"),
    [
        ({}, "win32", False),
        ({}, "linux", True),
        ({"DISPLAY": ":0"}, "linux", False),
        ({"WAYLAND_DISPLAY": "wayland-0"}, "linux", False),
        ({"QT_QPA_PLATFORM": "offscreen"}, "linux", False),
    ],
)
def test_display_problem(environ: dict[str, str], platform_name: str, problem: bool) -> None:
    assert (application.display_problem(environ, platform_name) is not None) is problem


def test_no_display_is_a_ui_unavailable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(application.sys, "platform", "linux")
    with pytest.raises(UiUnavailableError, match="no display"):
        application.run(FakeBackend(), environ={})


def test_window_shows_live_status_and_closes_when_nova_stops(qapp: QApplication) -> None:
    backend = FakeBackend(snapshot(phase=Phase.STARTING, sequence=1))
    seen: list[tuple[str, bool]] = []
    facts: dict[str, object] = {}

    def steps(window: MainWindow) -> None:
        facts["title"] = window.windowTitle()
        facts["min"] = window.minimumSize()
        facts["visible"] = window.isVisible()
        facts["icon"] = not window.windowIcon().isNull()
        facts["first"] = window.chat_page.headline.text()
        facts["listeners"] = backend.listener_count
        original = window.apply_status

        def record(snap: StatusSnapshot | None) -> None:
            original(snap)
            seen.append(
                (
                    window.chat_page.headline.text(),
                    threading.current_thread() is threading.main_thread(),
                )
            )

        window.apply_status = record  # type: ignore[method-assign]
        # Published from another thread, as the kernel thread does.
        backend.publish_from_thread(snapshot(phase=Phase.RUNNING, sequence=2))
        backend.publish_from_thread(snapshot(phase=Phase.STOPPING, sequence=3))

    code = run_window(qapp, backend, steps)

    assert code == 0
    assert facts["title"] == WINDOW_TITLE
    assert facts["min"] == MIN_SIZE
    assert facts["visible"] is True
    assert facts["icon"] is True
    assert facts["first"] == "Starting"
    assert facts["listeners"] == 1
    texts = [text for text, _ in seen]
    assert "Ready" in texts
    assert texts[-1] == "Shutting down"
    assert all(on_ui_thread for _, on_ui_thread in seen)  # widgets touched on the UI thread only
    assert backend.listener_count == 0  # unsubscribed when the window closed


def test_a_stop_requested_before_the_window_appeared_still_closes_it(
    qapp: QApplication,
) -> None:
    backend = FakeBackend(snapshot(phase=Phase.STOPPING))
    assert run_window(qapp, backend, lambda window: None) == 0


def test_closing_the_window_ends_the_session(qapp: QApplication) -> None:
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))

    def steps(window: MainWindow) -> None:
        QTimer.singleShot(0, window.close)  # the user closes the window

    assert run_window(qapp, backend, steps) == 0
    assert backend.listener_count == 0


def test_start_up_failure_is_ui_unavailable_and_restores_the_qt_log_handler(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(backend: object) -> MainWindow:
        raise RuntimeError("widget construction failed")

    monkeypatch.setattr(application, "MainWindow", broken)
    with pytest.raises(UiUnavailableError, match="RuntimeError: widget construction failed"):
        application.run(FakeBackend(), environ=OFFSCREEN)

    caplog.set_level(logging.DEBUG, logger="nova.ui.qt")
    qWarning("not routed any more")
    assert not [r for r in caplog.records if r.name == "nova.ui.qt"]


def test_the_wake_timer_keeps_python_signal_handlers_running(qapp: QApplication) -> None:
    """Python runs signal handlers only when Python code runs: the wake timer guarantees
    that every WAKE_INTERVAL_MS while Qt's event loop waits."""
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))
    timers: list[tuple[int, bool]] = []

    def steps(window: MainWindow) -> None:
        for timer in qapp.findChildren(QTimer):
            timers.append((timer.interval(), timer.isActive()))
        QTimer.singleShot(0, window.close)

    run_window(qapp, backend, steps)
    assert (application.WAKE_INTERVAL_MS, True) in timers


class _RecordingTray(Tray):
    made: list[Tray] = []  # noqa: RUF012 - test recorder

    def __init__(self, window: MainWindow, quit_app: Callable[[], None]) -> None:
        super().__init__(window, quit_app)
        _RecordingTray.made.append(self)

    @staticmethod
    def available() -> bool:
        return True


def test_tray_quit_ends_the_session_even_with_the_window_hidden(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(application, "Tray", _RecordingTray)
    _RecordingTray.made.clear()
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))

    def steps(window: MainWindow) -> None:
        tray = _RecordingTray.made[0]
        tray.toggle_window()  # Hide NOVA
        assert not window.isVisible()
        QTimer.singleShot(0, tray.quit_action.trigger)

    assert run_window(qapp, backend, steps) == 0
    assert backend.window_state is not None  # geometry saved on the way out


def test_no_tray_icon_when_turned_off(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(application, "Tray", _RecordingTray)
    _RecordingTray.made.clear()
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))
    backend.prefs = UiPreferences(tray_icon=False)
    run_window(qapp, backend, lambda w: QTimer.singleShot(0, w.close))
    assert _RecordingTray.made == []
