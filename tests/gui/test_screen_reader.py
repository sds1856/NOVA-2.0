"""What a screen reader receives from NOVA (automated counterparts of the Windows manual
checklist, section 5).

Narrator and NVDA read NOVA through Qt's accessibility layer: the accessibility tree
(``QAccessibleInterface``: name, role, state, value) and the events Qt is given
(``QAccessibleAnnouncementEvent`` for things that appear without moving focus). These
tests check that layer directly: the events are captured where NOVA hands them to Qt,
and the tree is read through ``QAccessible.queryAccessibleInterface``, exactly what
Qt's Windows UI Automation bridge reads.

They cannot check what Narrator then says aloud, its timing or its voice: that stays a
manual check (``docs/windows-manual-checklist.md``, section 5).
"""

from __future__ import annotations

import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from PySide6.QtCore import QCoreApplication, QObject, QPoint, Qt
from PySide6.QtGui import (
    QAccessible,
    QAccessibleActionInterface,
    QAccessibleEvent,
    QAccessibleInterface,
)
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from nova import app
from nova.core.redaction import REDACTOR
from nova.ui import platform
from nova.ui.main_window import MainWindow
from nova.ui.tray import Tray
from nova.ui.viewmodels.chat import SYSTEM_NOTICE, VOICE_NOTICE
from nova.ui.viewmodels.layout import PAGES
from tests.gui.fakes import FakeBackend
from tests.gui.test_chat import send
from tests.gui.test_settings import real_backend, start
from tests.ui.test_status_panel_model import running

POLITE = QAccessible.AnnouncementPoliteness.Polite
ASSERTIVE = QAccessible.AnnouncementPoliteness.Assertive
NAME = QAccessible.Text.Name
DESCRIPTION = QAccessible.Text.Description
VALUE = QAccessible.Text.Value
# Modules that would mean audio capture is possible in this process.
AUDIO_MODULES = (
    "PySide6.QtMultimedia",
    "PySide6.QtMultimediaWidgets",
    "PySide6.QtSpatialAudio",
    "sounddevice",
    "pyaudio",
    "soundcard",
    "speech_recognition",
    "whisper",
    "vosk",
)


@dataclass(frozen=True)
class Said:
    text: str
    politeness: QAccessible.AnnouncementPoliteness
    source: QObject | None


@pytest.fixture(autouse=True)
def _still(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)


@pytest.fixture
def said(monkeypatch: pytest.MonkeyPatch) -> list[Said]:
    """Every announcement event NOVA hands to Qt's accessibility layer."""
    heard: list[Said] = []
    real = QAccessible.updateAccessibility

    def capture(event: QAccessibleEvent) -> None:
        if event.type() is QAccessible.Event.Announcement:
            heard.append(Said(event.message(), event.politeness(), event.object()))  # type: ignore[attr-defined]
        real(event)

    monkeypatch.setattr(QAccessible, "updateAccessibility", staticmethod(capture))
    return heard


def make_window(backend: object, width: int = 1600, height: int = 900) -> MainWindow:
    win = MainWindow(backend)  # type: ignore[arg-type]
    win.resize(width, height)
    win.show()
    QApplication.processEvents()
    return win


@pytest.fixture
def window(qapp: QApplication) -> Iterator[MainWindow]:
    win = make_window(FakeBackend(running()))
    win.apply_status(running())
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


def iface(widget: QWidget) -> QAccessibleInterface:
    interface = QAccessible.queryAccessibleInterface(widget)
    assert interface is not None, widget
    assert interface.isValid(), widget
    return interface


def tree_texts(root: QWidget) -> list[str]:
    """Name, description and value of every node in the accessibility tree."""
    texts: list[str] = []
    pending = [iface(root)]
    while pending:
        node = pending.pop()
        texts += [node.text(NAME), node.text(DESCRIPTION), node.text(VALUE)]
        pending += [child for i in range(node.childCount()) if (child := node.child(i))]
    return texts


# ---------------------------------------------------------------- 5.2 the AI notice


def test_the_first_message_announces_the_m5_notice_and_later_ones_do_not(
    window: MainWindow, said: list[Said]
) -> None:
    send(window.chat_page, "first")
    assert [s.text for s in said] == [SYSTEM_NOTICE]
    assert said[0].politeness == POLITE  # read after the current speech, not over it
    source = said[0].source
    assert isinstance(source, QWidget)
    assert source.window() is window  # comes from NOVA's own window
    said.clear()
    for text in ("second", "third", "fourth"):
        send(window.chat_page, text)
    assert said == []
    assert window.chat_page.chat.messages[-1].text == "fourth"  # the messages did arrive


def test_a_new_conversation_announces_the_notice_again(
    qapp: QApplication, said: list[Said]
) -> None:
    # The conversation is never saved: a new window (a restart) is a new conversation.
    for _ in range(2):
        win = make_window(FakeBackend(running()))
        try:
            send(win.chat_page, "hello")
            send(win.chat_page, "again")
        finally:
            win.close()
            win.deleteLater()
            QApplication.processEvents()
    assert [s.text for s in said] == [SYSTEM_NOTICE, SYSTEM_NOTICE]


# ---------------------------------------------------------------- 5.1 page navigation


def test_every_page_button_has_its_name_description_and_selected_state(
    window: MainWindow,
) -> None:
    assert [page.title for page in PAGES] == ["Chat", "Memory", "Skills", "Settings"]
    for number, page in enumerate(PAGES, start=1):
        window.show_page(page.key)
        QApplication.processEvents()
        for other in PAGES:
            node = iface(window.sidebar.buttons[other.key])
            assert node.text(NAME) == other.title
            assert other.shortcut in node.text(DESCRIPTION)
            # One page of four: a radio button, checked (UIA "selected") only for the
            # page shown; never a check box.
            assert node.role() == QAccessible.Role.RadioButton, other.key
            assert node.state().checked == (other.key == page.key), (page.key, other.key)
            # Only the current page is a Tab stop; the arrow keys reach the others.
            assert node.state().focusable == (other.key == page.key)
        assert page.shortcut == f"Ctrl+{number}"
        shown = iface(window.pages[page.key])
        assert shown.text(NAME) == page.title  # the page itself is named after its button


def test_icon_only_sidebar_keeps_the_page_names(qapp: QApplication) -> None:
    win = make_window(FakeBackend(running()), width=1000, height=700)
    try:
        assert win.sidebar.compact  # icons only: the label is not drawn
        for page in PAGES:
            button = win.sidebar.buttons[page.key]
            assert iface(button).text(NAME) == page.title  # still read out in full
            assert button.toolTip() == f"{page.title} ({page.shortcut})"
    finally:
        win.close()
        win.deleteLater()


def test_the_placeholder_pages_read_their_notice(window: MainWindow) -> None:
    for key in ("memory", "skills"):
        window.show_page(key)
        QApplication.processEvents()
        node = iface(window.pages[key])
        assert "later milestone" in node.text(DESCRIPTION)
        assert node.state().focusable


# ---------------------------------------------------------------- 5.3 the microphone button


def test_the_microphone_button_is_announced_and_never_opens_a_microphone(
    window: MainWindow, said: list[Said], monkeypatch: pytest.MonkeyPatch
) -> None:
    permissions: list[object] = []

    def request_permission(*args: object, **kwargs: object) -> None:
        permissions.append(args)

    monkeypatch.setattr(QCoreApplication, "requestPermission", request_permission)
    button = window.chat_page.input_bar.voice_button
    node = iface(button)
    assert node.text(NAME) == "Voice input (not available yet)"
    assert node.text(DESCRIPTION) == VOICE_NOTICE
    assert node.role() == QAccessible.Role.Button
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)  # mouse
    button.setFocus(Qt.FocusReason.TabFocusReason)
    QTest.keyClick(button, Qt.Key.Key_Space)  # keyboard
    QApplication.processEvents()
    assert [s.text for s in said] == [VOICE_NOTICE, VOICE_NOTICE]
    assert all(s.politeness == POLITE for s in said)
    assert window.chat_page.chat.messages == ()  # nothing was "heard" or sent
    assert permissions == []  # no microphone permission was ever asked for
    loaded = [name for name in AUDIO_MODULES if name in sys.modules]
    assert loaded == []  # no audio library is even loaded


# ---------------------------------------------------------------- 5.4 Reduce motion


@pytest.mark.usefixtures("nova_home")
def test_reduce_motion_is_saved_announced_and_restored_after_a_restart(
    qapp: QApplication, said: list[Said]
) -> None:
    first = start()
    try:
        win = make_window(real_backend(first), height=980)
        win.show_page("settings")
        page = win.settings_page
        page.motion.segments["on"].click()
        QApplication.processEvents()
        assert [s.text for s in said] == ["Saved."]
        assert said[0].politeness == POLITE
        assert first.storage.get_setting("ui:reduce_motion") == "on"  # really in NOVA's DB
        for value, segment in page.motion.segments.items():
            node = iface(segment)
            # One choice of several: radio buttons, never check boxes.
            assert node.role() == QAccessible.Role.RadioButton, value
            assert node.state().checked == (value == "on"), value
        assert win.chat_page.orb.machine.reduced_motion
        win.close()
    finally:
        first.close()

    said.clear()
    second = start()  # same NOVA_HOME: a restart
    try:
        win = make_window(real_backend(second), height=980)
        try:
            page = win.settings_page
            on = iface(page.motion.segments["on"])
            assert on.text(NAME) == "Reduce motion: On"
            assert on.state().checked
            assert page.motion_row.source.text() == "Saved in NOVA"
            assert win.chat_page.orb.machine.reduced_motion
            assert said == []  # loading the saved choice is not announced as a save
        finally:
            win.close()
    finally:
        second.close()


def test_a_failed_save_is_announced_assertively(
    qapp: QApplication, services: app.CoreServices, said: list[Said]
) -> None:
    win = make_window(real_backend(services), height=980)
    try:
        win.show_page("settings")
        services.storage.close()  # the database is gone
        win.settings_page.motion.segments["off"].click()
        QApplication.processEvents()
        assert len(said) == 1
        assert said[0].text.startswith("Could not save the setting")
        assert "previous value stays in effect" in said[0].text
        assert said[0].politeness == ASSERTIVE  # a failure interrupts
        assert iface(win.settings_page.motion.segments["system"]).state().checked
    finally:
        win.close()


# ---------------------------------------------------------------- 7.6 the configuration card


def test_configuration_values_are_read_only_text_for_screen_readers(
    qapp: QApplication, services: app.CoreServices
) -> None:
    win = make_window(real_backend(services), height=2400)
    try:
        win.show_page("settings")
        QApplication.processEvents()
        values = win.settings_page.config_values
        assert values  # the card lists the settings in effect
        for key, label in values.items():
            node = iface(label)
            assert node.role() == QAccessible.Role.StaticText, key
            assert node.state().readOnly, key
            assert not node.state().editable, key
            assert node.text(NAME).startswith(f"{key}: "), key
    finally:
        win.close()


def test_no_secret_reaches_the_accessibility_tree_of_any_page(
    qapp: QApplication, services: app.CoreServices
) -> None:
    secret = "sk-test-tree-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    backend = real_backend(services, problems=(f"config rejected {secret}",))
    win = make_window(backend, height=2400)
    try:
        win.apply_status(backend.refresh())
        for key in ("chat", "memory", "skills", "settings"):
            win.show_page(key)
            QApplication.processEvents()
            texts = "\n".join(tree_texts(win))
            assert secret not in texts, key
            assert "sk-test-tree" not in texts, key
        assert "config rejected" in texts  # the problem itself is still read out
    finally:
        win.close()


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    core = start()
    yield core
    core.close()


# ---------------------------------------------------------------- roles in action


def test_selecting_a_page_through_the_accessibility_layer_opens_it(window: MainWindow) -> None:
    node = iface(window.sidebar.buttons["memory"])
    actions = node.actionInterface()
    assert actions is not None
    # UI Automation's SelectionItem.Select and Toggle.Toggle on a radio button run its
    # Toggle action, which does not click: the page must open all the same.
    assert QAccessibleActionInterface.toggleAction() in actions.actionNames()
    actions.doAction(QAccessibleActionInterface.toggleAction())
    QApplication.processEvents()
    assert window.current_page == "memory"
    assert node.state().checked
    assert not iface(window.sidebar.buttons["chat"]).state().checked


def test_choosing_reduce_motion_through_the_accessibility_layer_saves_it(
    qapp: QApplication, said: list[Said]
) -> None:
    first = start()
    try:
        win = make_window(real_backend(first), height=980)
        try:
            win.show_page("settings")
            node = iface(win.settings_page.motion.segments["off"])
            actions = node.actionInterface()
            assert actions is not None
            actions.doAction(QAccessibleActionInterface.toggleAction())  # Narrator's select
            QApplication.processEvents()
            assert node.state().checked
            assert first.storage.get_setting("ui:reduce_motion") == "off"
            assert [s.text for s in said] == ["Saved."]
        finally:
            win.close()
    finally:
        first.close()


@pytest.fixture
def tray_available(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Tray, "available", staticmethod(lambda: True))


@pytest.mark.usefixtures("tray_available")
def test_the_tray_switch_through_the_accessibility_layer_is_a_user_change(
    qapp: QApplication, said: list[Said]
) -> None:
    first = start()
    try:
        win = make_window(real_backend(first), height=980)
        try:
            win.show_page("settings")
            switch = win.settings_page.tray
            before = switch.isChecked()
            node = iface(switch)
            assert node.role() == QAccessible.Role.CheckBox  # an on/off switch
            actions = node.actionInterface()
            assert actions is not None
            actions.doAction(QAccessibleActionInterface.toggleAction())
            QApplication.processEvents()
            assert switch.isChecked() != before
            assert [s.text for s in said] == ["Saved."]
        finally:
            win.close()
    finally:
        first.close()


def test_the_reduce_motion_radio_buttons_are_chosen_with_space_and_arrows(
    qapp: QApplication, said: list[Said]
) -> None:
    first = start()
    try:
        win = make_window(real_backend(first), height=980)
        try:
            win.show_page("settings")
            segments = win.settings_page.motion.segments
            segments["system"].setFocus(Qt.FocusReason.TabFocusReason)
            QTest.keyClick(segments["system"], Qt.Key.Key_Right)
            QApplication.processEvents()
            assert segments["on"].isChecked()
            assert segments["on"].hasFocus()
            assert first.storage.get_setting("ui:reduce_motion") == "on"
            QTest.mouseClick(segments["off"], Qt.MouseButton.LeftButton, pos=QPoint(3, 3))
            QApplication.processEvents()  # a click on the edge still counts
            assert segments["off"].isChecked()
            assert first.storage.get_setting("ui:reduce_motion") == "off"
            assert [s.text for s in said] == ["Saved.", "Saved."]
        finally:
            win.close()
    finally:
        first.close()


def test_showing_a_value_is_not_a_user_change(window: MainWindow) -> None:
    # Only a person (click, key or screen reader) chooses; NOVA showing a page or a saved
    # value must not look like a choice.
    page = window.settings_page
    changes: list[object] = []
    page.motion.changed.connect(changes.append)
    page.tray.toggled_by_user.connect(changes.append)
    window.sidebar.page_selected.connect(changes.append)
    page.motion.set_value("off")
    page.motion.set_value("on")
    page.tray.set_value(not page.tray.isChecked())
    window.sidebar.select("skills")
    window.sidebar.select("chat")
    QApplication.processEvents()
    assert changes == []
    assert page.motion.value == "on"
