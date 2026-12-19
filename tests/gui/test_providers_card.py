"""The AI services card in Settings (M7.5): switching services on and off, their order,
keys (never shown), models and the explicit key check. The backend is a fake that
records commands; it never receives or stores a real key."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QAccessible
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from nova.ui.contracts import ActionResult, ProvidersView
from nova.ui.main_window import MainWindow
from nova.ui.viewmodels import providers as vm
from nova.ui.widgets.providers_card import ProvidersSection
from tests.gui.fakes import FAKE_PROVIDERS, FakeBackend
from tests.ui.snapshots import snapshot

FAKE_KEY = "gsk_" + "Qq7" * 10  # key-shaped, never real


@pytest.fixture
def backend() -> FakeBackend:
    return FakeBackend(snapshot())


@pytest.fixture
def window(qapp: QApplication, backend: FakeBackend) -> Iterator[MainWindow]:
    win = MainWindow(backend)
    win.resize(1440, 900)
    win.show()
    win.show_page("settings")
    QApplication.processEvents()
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


@pytest.fixture
def section(window: MainWindow) -> ProvidersSection:
    return window.settings_page.providers


def two_in_use() -> ProvidersView:
    alpha, beta = FAKE_PROVIDERS.providers
    return replace(
        FAKE_PROVIDERS,
        providers=(alpha, replace(beta, in_use=True, position=2, state="not_set_up")),
        source="saved",
    )


def test_the_card_lists_every_service_with_its_state(section: ProvidersSection) -> None:
    assert list(section.rows) == ["alpha", "beta"]
    alpha, beta = section.rows["alpha"], section.rows["beta"]
    assert alpha.switch.isChecked()
    assert alpha.status.text() == "On, asked first: Ready"
    assert not beta.switch.isChecked()
    assert beta.status.text() == "Off (no key saved)"
    assert "Create a free one at https://example.invalid/beta" in beta.key_status.text()
    assert beta.privacy.text() == "Messages are sent to Beta AI."
    assert not section.local_only.isVisible()
    assert section.source.text() == vm.SOURCE_TEXT["default"]


def test_switching_a_service_on_and_off_saves_the_order(
    section: ProvidersSection, backend: FakeBackend
) -> None:
    QTest.mouseClick(section.rows["beta"].switch, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("order", "alpha", "beta")
    assert section.rows["beta"].message.text() == "Saved."
    QTest.mouseClick(section.rows["alpha"].switch, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("order",)  # alpha off; beta was not saved by the fake


def test_moving_a_service_changes_the_order(
    section: ProvidersSection, backend: FakeBackend
) -> None:
    backend.provider_view = two_in_use()
    section.refresh()
    beta = section.rows["beta"]
    assert beta.up_button.isVisible()
    assert beta.up_button.isEnabled()
    assert not beta.down_button.isEnabled()
    assert not section.rows["alpha"].up_button.isEnabled()
    QTest.mouseClick(beta.up_button, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("order", "beta", "alpha")
    assert section.reset_button.isEnabled()  # a saved list can be reset


def test_a_key_is_sent_to_the_backend_once_and_never_shown(
    section: ProvidersSection, backend: FakeBackend, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    row = section.rows["beta"]
    field = row.key_field
    assert field.echoMode() is QLineEdit.EchoMode.Password
    assert field.contextMenuPolicy() is Qt.ContextMenuPolicy.NoContextMenu
    field.setFocus()
    QTest.keyClicks(field, FAKE_KEY)
    assert field.displayText() != FAKE_KEY  # masked while typing
    QTest.keyClick(field, Qt.Key.Key_Return)
    assert backend.provider_calls[-1] == ("key", "beta", f"{len(FAKE_KEY)} chars")
    assert field.text() == ""  # emptied at once
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in row.message.text()
    texts = [
        node.text(role)
        for widget in section.findChildren(QLineEdit)
        for node in [QAccessible.queryAccessibleInterface(widget)]
        for role in (QAccessible.Text.Name, QAccessible.Text.Value, QAccessible.Text.Description)
    ]
    assert not any(FAKE_KEY in text for text in texts)


def test_a_failed_save_still_empties_the_field_and_says_why(
    section: ProvidersSection, backend: FakeBackend
) -> None:
    backend.next_result = ActionResult(False, "Keys cannot be saved: no secure store.")
    row = section.rows["beta"]
    row.key_field.setText(FAKE_KEY)
    QTest.mouseClick(row.save_key_button, Qt.MouseButton.LeftButton)
    assert row.key_field.text() == ""
    assert row.message.text() == "Keys cannot be saved: no secure store."
    assert row.message.property("role") == "error"


def test_remove_check_and_model(section: ProvidersSection, backend: FakeBackend) -> None:
    alpha = section.rows["alpha"]
    assert alpha.remove_key_button.isEnabled()
    QTest.mouseClick(alpha.remove_key_button, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("remove-key", "alpha")
    QTest.mouseClick(alpha.check_button, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("check", "alpha")
    alpha.model_field.setText("model-x")
    QTest.mouseClick(alpha.save_model_button, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("model", "alpha", "model-x")
    assert alpha.model_field.placeholderText() == "Default: alpha-model"
    beta = section.rows["beta"]
    assert not beta.remove_key_button.isEnabled()  # no key saved
    assert not beta.check_button.isEnabled()  # nothing to check: nothing is sent


def test_the_last_check_result_is_shown(section: ProvidersSection, backend: FakeBackend) -> None:
    alpha, beta = FAKE_PROVIDERS.providers
    backend.provider_view = replace(
        FAKE_PROVIDERS, providers=(replace(alpha, last_check="OK: the key works."), beta)
    )
    section.refresh()
    assert section.rows["alpha"].check_result.text() == "OK: the key works."
    assert section.rows["alpha"].check_result.isVisible()


def test_a_status_refresh_does_not_overwrite_a_model_being_typed(
    window: MainWindow, section: ProvidersSection
) -> None:
    field = section.rows["alpha"].model_field
    field.setFocus()
    QTest.keyClicks(field, "typing")
    window.apply_status(replace(snapshot(), sequence=99))
    assert field.text() == "typing"


def test_local_only_and_missing_key_store_are_explained(
    section: ProvidersSection, backend: FakeBackend
) -> None:
    backend.provider_view = replace(
        FAKE_PROVIDERS,
        local_only=True,
        keys_available=False,
        keys_unavailable_reason="no secure store on this PC",
    )
    section.refresh()
    assert section.local_only.isVisible()
    assert section.keys_problem.text() == "Keys cannot be saved: no secure store on this PC"
    alpha = section.rows["alpha"]
    assert not alpha.key_field.isEnabled()
    assert not alpha.save_key_button.isEnabled()
    assert not alpha.check_button.isEnabled()  # local only: nothing is sent


def test_reset_to_config(section: ProvidersSection, backend: FakeBackend) -> None:
    backend.provider_view = two_in_use()
    section.refresh()
    backend.next_result = ActionResult(True, "The AI services from config.toml apply again.")
    QTest.mouseClick(section.reset_button, Qt.MouseButton.LeftButton)
    assert backend.provider_calls[-1] == ("reset",)
    assert section.reset_message.text() == "The AI services from config.toml apply again."


def test_every_control_has_an_accessible_name(section: ProvidersSection) -> None:
    row = section.rows["alpha"]
    names = {
        row.switch.accessibleName(),
        row.key_field.accessibleName(),
        row.save_key_button.accessibleName(),
        row.remove_key_button.accessibleName(),
        row.check_button.accessibleName(),
        row.model_field.accessibleName(),
        row.save_model_button.accessibleName(),
        row.up_button.accessibleName(),
        row.down_button.accessibleName(),
    }
    assert all(name and "Alpha AI" in name for name in names), names
