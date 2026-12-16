"""The Settings page (M4.8, Qt offscreen): sections, the two approved preferences,
saving through the backend, failures, the read-only configuration and no secrets."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTextEdit,
    QWidget,
)

from nova import app
from nova.core.redaction import REDACTOR
from nova.runtime.ui_backend import CoreUiBackend
from nova.ui import application, platform
from nova.ui.contracts import (
    ConfigEntry,
    ConfigSection,
    Phase,
    SaveResult,
    UiPreferences,
)
from nova.ui.main_window import MainWindow
from nova.ui.tray import Tray
from nova.ui.widgets import settings_page
from nova.ui.widgets.settings_page import SettingsPage
from tests.fakes import memory_store_factory
from tests.gui.fakes import FAKE_CONFIGURATION, FakeBackend
from tests.gui.test_application import run_window
from tests.ui.snapshots import snapshot

SYSTEM_REDUCED: list[bool] = [False]


@pytest.fixture(autouse=True)
def _system_motion(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    SYSTEM_REDUCED[0] = False
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: SYSTEM_REDUCED[0])


@pytest.fixture
def tray_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Tray, "available", staticmethod(lambda: True))


def make_window(backend: FakeBackend | CoreUiBackend) -> MainWindow:
    win = MainWindow(backend)
    win.resize(1600, 980)
    win.show()
    win.show_page("settings")
    QApplication.processEvents()
    return win


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(snapshot(phase=Phase.RUNNING))


@pytest.fixture
def window(qapp: QApplication, backend: FakeBackend) -> Iterator[MainWindow]:
    win = make_window(backend)
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


@pytest.fixture
def page(window: MainWindow) -> SettingsPage:
    return window.settings_page


def card_titles(page: SettingsPage) -> list[str]:
    return [card.title.text() for card in page.findChildren(settings_page.Card)]


def page_text(widget: QWidget) -> str:
    parts: list[str] = []
    for child in [widget, *widget.findChildren(QWidget)]:
        parts += [child.accessibleName(), child.accessibleDescription(), child.toolTip()]
        if isinstance(child, (QLabel, QAbstractButton)):
            parts.append(child.text())
    return "\n".join(parts)


# ---------------------------------------------------------------- layout


def test_the_page_has_the_six_sections_in_order(page: SettingsPage) -> None:
    assert card_titles(page) == [
        "Appearance",
        "Animation and Accessibility",
        "System Preferences",
        "AI services",
        "Configuration",
        "Privacy and Connectivity",
    ]


def test_ctrl_4_opens_settings(window: MainWindow) -> None:
    window.show_page("chat")
    QTest.keyClick(window, Qt.Key.Key_4, Qt.KeyboardModifier.ControlModifier)
    QApplication.processEvents()
    assert window.stack.currentWidget() is window.settings_page


def test_active_read_only_and_later_features_are_labelled(page: SettingsPage) -> None:
    badges = [b.text() for b in page.findChildren(settings_page.Badge)]
    assert "Active" in badges
    assert "Read-only" in badges
    assert badges.count("Later milestone") == 2  # voice input and memory
    text = page_text(page)
    assert "Reserved for later milestones" in text
    assert "AI providers and API keys" not in text  # no longer "later": its own card


def test_only_the_approved_preferences_and_ai_services_have_controls(
    page: SettingsPage,
) -> None:
    from nova.ui.widgets.controls import Segment, ToggleSwitch

    rows = page.providers.rows.values()
    toggles = page.findChildren(ToggleSwitch)
    segments = page.findChildren(Segment)
    assert toggles == [page.tray, *(row.switch for row in rows)]
    assert sorted(s.text() for s in segments) == ["Off", "On", "System"]
    fields = {row.key_field for row in rows} | {row.model_field for row in rows}
    assert set(page.findChildren(QLineEdit)) == fields  # only in the AI services card
    assert page.findChildren(QTextEdit) == []
    assert page.findChildren(QPlainTextEdit) == []


def test_the_page_scrolls_in_a_small_window(window: MainWindow) -> None:
    window.resize(1000, 700)
    QApplication.processEvents()
    bar = window.settings_page.scroller.verticalScrollBar()
    assert bar.maximum() > 0


# ---------------------------------------------------------------- reduce motion


def test_the_controls_show_the_loaded_state(qapp: QApplication) -> None:
    backend = FakeBackend()
    backend.prefs = UiPreferences("off", False)
    backend.saved = True
    win = make_window(backend)
    try:
        page = win.settings_page
        assert page.motion.value == "off"
        assert page.motion.segments["off"].isChecked()
        assert page.tray.isChecked() is False
        assert page.motion_row.source.text() == "Saved in NOVA"
        assert page.reset_button.isEnabled()
    finally:
        win.close()


def test_choosing_on_saves_and_stops_the_orb(window: MainWindow, backend: FakeBackend) -> None:
    page = window.settings_page
    assert not window.chat_page.orb.machine.reduced_motion
    page.motion.segments["on"].click()
    assert backend.saves == [UiPreferences("on", True)]
    assert window.chat_page.orb.machine.reduced_motion
    assert window.chat_page.conversation.reduced_motion
    assert "Reduced" in page.motion_row.summary.text()
    assert page.motion_row.source.text() == "Saved in NOVA"
    assert page.motion_row.message.text() == ""


def test_system_follows_windows_and_off_overrides_it(
    window: MainWindow, backend: FakeBackend
) -> None:
    page, orb = window.settings_page, window.chat_page.orb
    SYSTEM_REDUCED[0] = True
    window.refresh_motion()
    assert orb.machine.reduced_motion  # "system" + Windows animations off
    assert "orb is still" in page.motion_row.summary.text()
    page.motion.segments["off"].click()
    assert not orb.machine.reduced_motion
    assert "Full motion" in page.motion_row.summary.text()
    page.motion.segments["system"].click()
    assert orb.machine.reduced_motion
    SYSTEM_REDUCED[0] = False
    window.refresh_motion()
    assert not orb.machine.reduced_motion
    assert "orb animates" in page.motion_row.summary.text()
    assert [p.reduce_motion for p in backend.saves] == ["off", "system"]


def test_clicking_the_current_choice_saves_nothing(
    page: SettingsPage, backend: FakeBackend
) -> None:
    page.motion.segments["system"].click()
    assert backend.saves == []


def test_arrow_keys_move_between_choices(page: SettingsPage, backend: FakeBackend) -> None:
    first = page.motion.segments["system"]
    first.setFocus(Qt.FocusReason.TabFocusReason)
    QTest.keyClick(first, Qt.Key.Key_Right)
    assert page.motion.value == "on"
    QTest.keyClick(page.motion.segments["on"], Qt.Key.Key_Right)
    assert page.motion.value == "off"
    QTest.keyClick(page.motion.segments["off"], Qt.Key.Key_Left)
    assert page.motion.value == "on"
    assert [p.reduce_motion for p in backend.saves] == ["on", "off", "on"]


def test_the_controls_have_accessible_names(page: SettingsPage) -> None:
    assert page.motion.segments["on"].accessibleName() == "Reduce motion: On"
    assert page.tray.accessibleName().startswith("Tray icon")
    assert page.reset_button.accessibleName() or page.reset_button.text()
    assert page.motion.segments["system"].focusPolicy() != Qt.FocusPolicy.NoFocus


# ---------------------------------------------------------------- tray icon


def test_without_a_notification_area_the_tray_switch_is_disabled(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Tray, "available", staticmethod(lambda: False))
    win = make_window(FakeBackend())
    try:
        assert not win.settings_page.tray.isEnabled()
        assert "no notification area" in win.settings_page.tray_row.summary.text()
    finally:
        win.close()


@pytest.mark.usefixtures("tray_available")
def test_the_tray_switch_saves_and_says_what_it_does(qapp: QApplication) -> None:
    backend = FakeBackend()
    win = make_window(backend)
    try:
        page = win.settings_page
        assert page.tray.isEnabled()
        page.tray.click()
        assert backend.saves == [UiPreferences("system", False)]
        assert "No tray icon" in page.tray_row.summary.text()
        QTest.keyClick(page.tray, Qt.Key.Key_Space)
        assert backend.saves[-1] == UiPreferences("system", True)
        assert "notification area" in page.tray_row.summary.text()
    finally:
        win.close()


class _RecordingTray(Tray):
    made: list[_RecordingTray] = []  # noqa: RUF012 - test recorder
    hidden: list[_RecordingTray] = []  # noqa: RUF012 - test recorder

    def __init__(self, window: MainWindow, quit_app: Callable[[], None]) -> None:
        super().__init__(window, quit_app)
        _RecordingTray.made.append(self)

    def hide(self) -> None:
        _RecordingTray.hidden.append(self)
        super().hide()

    @staticmethod
    def available() -> bool:
        return True


def test_turning_the_tray_off_and_on_removes_and_adds_the_icon(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(application, "Tray", _RecordingTray)
    monkeypatch.setattr(settings_page, "Tray", _RecordingTray)
    _RecordingTray.made.clear()
    _RecordingTray.hidden.clear()
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))
    seen: list[int] = []

    def steps(window: MainWindow) -> None:
        page = window.settings_page
        seen.append(len(_RecordingTray.made))  # shown at start (tray_icon = true)
        page.tray.click()  # off
        seen.append(len(_RecordingTray.hidden))
        page.tray.click()  # on again
        seen.append(len(_RecordingTray.made))
        QTimer.singleShot(0, window.close)

    assert run_window(qapp, backend, steps) == 0
    assert seen == [1, 1, 2]
    assert [p.tray_icon for p in backend.saves] == [False, True]


# ---------------------------------------------------------------- failures


def test_a_failed_save_puts_the_control_back_and_explains(
    window: MainWindow, backend: FakeBackend
) -> None:
    page = window.settings_page
    backend.fail_saves = True
    page.motion.segments["on"].click()
    assert page.motion.value == "system"
    assert page.motion.segments["system"].isChecked()
    assert "Could not save the setting" in page.motion_row.message.text()
    assert page.motion_row.message.isVisible()
    assert not window.chat_page.orb.machine.reduced_motion
    backend.fail_saves = False
    page.motion.segments["on"].click()
    assert page.motion_row.message.text() == ""


def test_a_backend_that_raises_does_not_crash_the_window(
    window: MainWindow, backend: FakeBackend, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(preferences: UiPreferences) -> SaveResult:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(backend, "save_preferences", boom)
    page = window.settings_page
    page.motion.segments["off"].click()
    assert page.motion.value == "system"
    assert "could not be changed" in page.motion_row.message.text()
    assert window.isVisible()


def test_saved_values_that_could_not_be_used_are_shown(qapp: QApplication) -> None:
    class Problems(FakeBackend):
        def preference_state(self):  # type: ignore[override]
            return replace(super().preference_state(), problems=("The saved 'x' was not valid.",))

    win = make_window(Problems())
    try:
        assert win.settings_page.problems.isVisible()
        assert "not valid" in win.settings_page.problems.text()
    finally:
        win.close()


def test_reset_goes_back_to_the_config(window: MainWindow, backend: FakeBackend) -> None:
    page = window.settings_page
    assert not page.reset_button.isEnabled()
    page.motion.segments["on"].click()
    assert page.reset_button.isEnabled()
    page.reset_button.click()
    assert page.motion.value == "system"
    assert page.motion_row.source.text() == "Default"
    assert not page.reset_button.isEnabled()
    assert not window.chat_page.orb.machine.reduced_motion


# ---------------------------------------------------------------- read-only configuration


def test_configuration_values_are_read_only_labels(page: SettingsPage) -> None:
    assert set(page.config_values) == {
        "ui.reduce_motion",
        "ui.tray_icon",
        "privacy.local_only",
        "connectivity.targets",
    }
    for label in page.config_values.values():
        assert type(label) is QLabel
        flags = label.textInteractionFlags()
        assert not flags & Qt.TextInteractionFlag.TextEditable
    assert page.config_values["privacy.local_only"].text() == "false"
    assert page.configuration_card.findChildren(QLineEdit) == []


def test_changing_a_preference_does_not_touch_the_configuration(
    page: SettingsPage, backend: FakeBackend
) -> None:
    page.motion.segments["off"].click()
    assert page.config_values["ui.reduce_motion"].text() == "system"
    assert backend.configuration() == FAKE_CONFIGURATION


def test_typing_into_a_configuration_value_changes_nothing(page: SettingsPage) -> None:
    label = page.config_values["ui.tray_icon"]
    label.setFocus()
    QTest.keyClicks(label, "false")
    assert label.text() == "true"


# ---------------------------------------------------------------- no secrets


def test_no_secret_reaches_labels_tooltips_accessible_names_or_logs(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "sk-test-settings-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    backend = FakeBackend(snapshot(phase=Phase.RUNNING))
    # The fake applies no redaction: the real backend does (tests/runtime); this
    # proves the page never adds anything secret of its own.
    backend.config_view = replace(
        FAKE_CONFIGURATION,
        sections=(
            *FAKE_CONFIGURATION.sections,
            ConfigSection("modules", (ConfigEntry("weather", "on; 1 option(s), not shown"),)),
        ),
    )
    with caplog.at_level(logging.DEBUG):
        win = make_window(backend)
        try:
            win.settings_page.motion.segments["on"].click()
            text = page_text(win.settings_page)
        finally:
            win.close()
    assert secret not in text
    assert secret not in caplog.text
    for word in ("api_key", "password", "token"):
        assert word not in text.lower()


def test_secrets_redacted_by_the_real_backend_stay_hidden_on_the_page(
    qapp: QApplication, services: app.CoreServices
) -> None:
    secret = "sk-test-settings-page-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    backend = real_backend(services, problems=(f"bad value {secret}",))
    win = make_window(backend)
    try:
        text = page_text(win.settings_page)
    finally:
        win.close()
    assert secret not in text
    assert "bad value" in text


# ---------------------------------------------------------------- real backend, restart


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    svc = start()
    yield svc
    svc.close()


def start() -> app.CoreServices:
    import io

    return app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )


def real_backend(services: app.CoreServices, problems: tuple[str, ...] = ()) -> CoreUiBackend:
    return CoreUiBackend(
        health=services.health,
        kernel=app.create_kernel(services, ()),
        connectivity=services.connectivity,
        settings=services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=app.APP_NAME,
        version="test",
        phase=lambda: Phase.RUNNING,
        config_file=services.paths.config_file,
        config_sources=services.config.sources,
        config_problems=problems,
    )


@pytest.mark.usefixtures("tray_available")
def test_choices_are_shown_again_after_a_restart(qapp: QApplication, nova_home: Path) -> None:
    first = start()
    try:
        win = make_window(real_backend(first))
        win.settings_page.motion.segments["on"].click()
        win.settings_page.tray.click()
        assert win.settings_page.motion_row.message.text() == ""
        win.close()
    finally:
        first.close()

    second = start()
    try:
        backend = real_backend(second)
        win = make_window(backend)
        try:
            page = win.settings_page
            assert page.motion.value == "on"
            assert page.tray.isChecked() is False
            assert page.motion_row.source.text() == "Saved in NOVA"
            assert page.tray_row.source.text() == "Saved in NOVA"
            assert win.chat_page.orb.machine.reduced_motion
            assert page.config_values["ui.reduce_motion"].text() == "system"  # config unchanged
        finally:
            win.close()
    finally:
        second.close()


def test_a_closed_database_shows_an_error_and_keeps_running(
    qapp: QApplication, services: app.CoreServices
) -> None:
    backend = real_backend(services)
    win = make_window(backend)
    try:
        services.storage.close()
        page = win.settings_page
        page.motion.segments["off"].click()
        assert page.motion.value == "system"
        assert "previous value stays in effect" in page.motion_row.message.text()
        assert backend.preferences().reduce_motion == "system"
        assert win.isVisible()
    finally:
        win.close()
