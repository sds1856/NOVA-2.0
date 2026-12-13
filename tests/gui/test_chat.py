"""The Chat page (M4.6): input bar, conversation, honest notices, keyboard, repaints."""

from __future__ import annotations

import logging
import sys
import time
from collections.abc import Callable, Iterator

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, Qt
from PySide6.QtGui import QColor, QContextMenuEvent, QGuiApplication, QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QWidget

from nova.ui import platform
from nova.ui.main_window import MainWindow
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.chat import (
    MAX_MESSAGE_CHARS,
    SYSTEM_NOTICE,
    VOICE_NOTICE,
    ChatViewModel,
    Sender,
    too_long_notice,
)
from nova.ui.widgets.chat_view import MESSAGE_ROLE, ChatView
from nova.ui.widgets.input_bar import MAX_LINES, SEND_LABEL, VOICE_LABEL
from nova.ui.widgets.pages import COLUMN_MAX, KEY_HINT, ORB_COMPACT, ChatPage
from tests.gui.fakes import FakeBackend
from tests.ui.snapshots import snapshot

ENTER = Qt.Key.Key_Return
SHIFT = Qt.KeyboardModifier.ShiftModifier


class RecordingBackend(FakeBackend):
    """Records every call the UI makes, to prove the chat never reaches the backend."""

    def __init__(self) -> None:
        super().__init__(snapshot())
        self.calls: list[str] = []

    def __getattribute__(self, name: str) -> object:
        value = super().__getattribute__(name)
        if not name.startswith("_") and callable(value) and name not in {"publish"}:
            super().__getattribute__("calls").append(name)
        return value


def make_window(
    backend: FakeBackend, monkeypatch: pytest.MonkeyPatch, *, reduced: bool
) -> MainWindow:
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: reduced)
    window = MainWindow(backend)
    window.resize(1440, 900)
    window.show()
    window.activateWindow()
    QApplication.processEvents()
    return window


@pytest.fixture
def window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MainWindow]:
    win = make_window(FakeBackend(snapshot()), monkeypatch, reduced=True)
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


@pytest.fixture
def page(window: MainWindow) -> ChatPage:
    return window.chat_page


def wait_until(condition: Callable[[], bool], timeout_ms: int = 3000) -> None:
    deadline = time.monotonic() + timeout_ms / 1000
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QTest.qWait(10)


def type_text(page: ChatPage, text: str) -> None:
    QTest.keyClicks(page.input_bar.editor, text)


def users(page: ChatPage) -> list[str]:
    return [m.text for m in page.chat.messages if m.sender is Sender.USER]


def send(page: ChatPage, text: str) -> None:
    page.input_bar.editor.setPlainText(text)
    QTest.keyClick(page.input_bar.editor, ENTER)
    QApplication.processEvents()


# ---------------------------------------------------------------- Enter, Shift+Enter, empty


def test_the_message_field_has_focus_when_the_window_opens(page: ChatPage) -> None:
    assert page.input_bar.editor.hasFocus()


def test_enter_sends_the_message(page: ChatPage) -> None:
    type_text(page, "Hello NOVA")
    QTest.keyClick(page.input_bar.editor, ENTER)
    assert users(page) == ["Hello NOVA"]
    assert page.input_bar.text == ""  # sent: the field is cleared
    assert page.input_bar.editor.hasFocus()


def test_keypad_enter_sends_too(page: ChatPage) -> None:
    type_text(page, "keypad")
    QTest.keyClick(page.input_bar.editor, Qt.Key.Key_Enter, Qt.KeyboardModifier.KeypadModifier)
    assert users(page) == ["keypad"]


def test_shift_enter_starts_a_new_line(page: ChatPage) -> None:
    editor = page.input_bar.editor
    type_text(page, "first")
    QTest.keyClick(editor, ENTER, SHIFT)
    type_text(page, "second")
    assert editor.toPlainText() == "first\nsecond"
    assert page.chat.messages == ()
    QTest.keyClick(editor, ENTER)
    assert users(page) == ["first\nsecond"]


def test_the_field_grows_with_its_lines_up_to_a_limit(page: ChatPage) -> None:
    editor = page.input_bar.editor
    one_line = editor.height()
    for _ in range(2):
        QTest.keyClick(editor, ENTER, SHIFT)
    assert editor.visible_lines == 3
    assert editor.height() > one_line
    for _ in range(MAX_LINES + 4):
        QTest.keyClick(editor, ENTER, SHIFT)
    assert editor.visible_lines == MAX_LINES
    assert editor.verticalScrollBarPolicy() is Qt.ScrollBarPolicy.ScrollBarAsNeeded
    editor.clear()
    QApplication.processEvents()
    assert editor.visible_lines == 1
    assert editor.height() == one_line
    assert editor.verticalScrollBarPolicy() is Qt.ScrollBarPolicy.ScrollBarAlwaysOff


@pytest.mark.parametrize("text", ["", "   ", "\n\n", " \t\n "])
def test_empty_messages_are_ignored(page: ChatPage, text: str) -> None:
    page.input_bar.editor.setPlainText(text)
    assert not page.input_bar.send_button.isEnabled()
    QTest.keyClick(page.input_bar.editor, ENTER)
    page.input_bar.send_button.click()  # disabled: does nothing either
    assert page.chat.messages == ()
    assert not page.conversation.isVisible()


def test_the_send_button_sends(page: ChatPage) -> None:
    type_text(page, "by mouse")
    assert page.input_bar.send_button.isEnabled()
    QTest.mouseClick(page.input_bar.send_button, Qt.MouseButton.LeftButton)
    assert users(page) == ["by mouse"]
    assert not page.input_bar.send_button.isEnabled()  # the field is empty again


def test_tab_never_types_a_tab(page: ChatPage) -> None:
    type_text(page, "x")
    QTest.keyClick(page.input_bar.editor, Qt.Key.Key_Tab)
    assert page.input_bar.text == "x"
    assert page.input_bar.send_button.hasFocus()


def test_a_message_over_the_limit_is_kept_and_explained(page: ChatPage) -> None:
    text = "x" * (MAX_MESSAGE_CHARS + 10)
    send(page, text)
    assert page.chat.messages == ()
    assert page.input_bar.text == text  # nothing typed is lost
    assert page.hint.text() == too_long_notice(text)


# ---------------------------------------------------------------- rendering and the notice


def test_before_the_first_message_the_notice_is_shown(page: ChatPage) -> None:
    assert page.empty_notice.isVisible()
    assert page.empty_notice.label.text() == SYSTEM_NOTICE
    assert not page.conversation.isVisible()
    assert not page.compact


def test_a_sent_message_is_rendered_with_the_notice_after_it(page: ChatPage) -> None:
    send(page, "Hello NOVA")
    model = page.conversation.message_model
    assert model.rowCount() == 2
    first, second = model.index(0, 0), model.index(1, 0)
    assert first.data(Qt.ItemDataRole.DisplayRole) == "Hello NOVA"
    assert second.data(Qt.ItemDataRole.DisplayRole) == SYSTEM_NOTICE
    assert second.data(MESSAGE_ROLE).sender is Sender.SYSTEM
    assert str(first.data(Qt.ItemDataRole.AccessibleTextRole)).startswith("You, ")
    assert str(first.data(Qt.ItemDataRole.AccessibleTextRole)).endswith(": Hello NOVA")
    assert page.conversation.isVisible()
    assert not page.empty_notice.isVisible()
    assert page.compact
    assert page.orb.maximumWidth() == ORB_COMPACT
    # Really painted: the crimson bubble with light text on it.
    image = page.conversation.viewport().grab().toImage()
    rect = page.conversation.visualRect(first)
    colors = [
        image.pixelColor(x, y)
        for y in range(rect.top(), rect.bottom(), 2)
        for x in range(rect.left(), rect.right(), 2)
    ]
    assert QColor(TOKENS.accent_dim) in colors
    assert any(color.lightness() > 150 for color in colors)


def test_the_notice_is_shown_once_per_conversation(page: ChatPage) -> None:
    for text in ("one", "two", "three"):
        send(page, text)
    texts = [m.text for m in page.chat.messages]
    assert texts == ["one", SYSTEM_NOTICE, "two", "three"]
    model = page.conversation.message_model
    shown = [model.index(row, 0).data() for row in range(model.rowCount())]
    assert shown.count(SYSTEM_NOTICE) == 1


def test_markup_is_shown_as_typed_never_interpreted(page: ChatPage) -> None:
    text = '<b>bold</b> <img src="file:///C:/x.png"> <a href="https://example.com">link</a>'
    send(page, text)
    index = page.conversation.message_model.index(0, 0)
    assert index.data(Qt.ItemDataRole.DisplayRole) == text
    laid = page.conversation.delegate.laid_out(index.data(MESSAGE_ROLE))
    assert laid.layout.text() == text  # laid out as plain characters


def test_long_words_wrap_inside_the_bubble(page: ChatPage) -> None:
    send(page, "x" * 600)
    view = page.conversation
    index = view.message_model.index(0, 0)
    laid = view.delegate.laid_out(index.data(MESSAGE_ROLE))
    assert laid.layout.lineCount() > 1
    assert laid.text_width < view.viewport().width()


def test_no_reply_ever_arrives(page: ChatPage) -> None:
    send(page, "Are you there?")
    QTest.qWait(1500)
    assert [m.sender for m in page.chat.messages] == [Sender.USER, Sender.SYSTEM]
    assert page.conversation.message_model.rowCount() == 2


# ---------------------------------------------------------------- memory only, kernel separate


def test_the_chat_never_reaches_the_backend(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = RecordingBackend()
    window = make_window(backend, monkeypatch, reduced=True)
    try:
        before = list(backend.calls)
        send(window.chat_page, "this stays in the window")
        window.chat_page.input_bar.voice_button.click()
        QApplication.processEvents()
        assert backend.calls == before
    finally:
        window.close()
        window.deleteLater()
    assert "this stays" not in str(backend.window_state)


def test_closing_clears_and_a_new_window_starts_empty(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend(snapshot())
    first = make_window(backend, monkeypatch, reduced=True)
    send(first.chat_page, "forget me")
    chat = first.chat_page.chat
    first.close()
    QApplication.processEvents()
    assert chat.messages == ()
    assert first.chat_page.conversation.message_model.rowCount() == 0
    first.deleteLater()
    second = make_window(backend, monkeypatch, reduced=True)
    try:
        assert second.chat_page.chat.messages == ()
        assert second.chat_page.empty_notice.isVisible()
    finally:
        second.close()
        second.deleteLater()


def test_message_text_is_never_logged(page: ChatPage, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        send(page, "secret-ish text 8f3a")
        send(page, "x" * (MAX_MESSAGE_CHARS + 1))
    assert "8f3a" not in caplog.text
    assert "xxxx" not in caplog.text


# ---------------------------------------------------------------- the microphone button


def test_the_voice_button_only_shows_the_notice(qapp: QApplication) -> None:
    page = ChatPage(hint_ms=60)
    page.resize(900, 700)
    page.show()
    try:
        button = page.input_bar.voice_button
        assert button.accessibleName() == VOICE_LABEL
        assert button.accessibleDescription() == VOICE_NOTICE
        QTest.mouseClick(button, Qt.MouseButton.LeftButton)
        assert page.hint.text() == VOICE_NOTICE
        assert page.hint.property("role") == "notice"
        assert page.chat.messages == ()
        QTest.qWait(200)
        assert page.hint.text() == KEY_HINT  # the key hint comes back
        assert page.hint.property("role") == "faint"
        assert "PySide6.QtMultimedia" not in sys.modules
    finally:
        page.close()
        page.deleteLater()


def test_the_voice_button_works_from_the_keyboard(page: ChatPage) -> None:
    button = page.input_bar.voice_button
    button.setFocus(Qt.FocusReason.TabFocusReason)
    QTest.keyClick(button, Qt.Key.Key_Space)
    assert page.hint.text() == VOICE_NOTICE


# ---------------------------------------------------------------- keyboard and accessibility


def test_accessible_names(page: ChatPage) -> None:
    assert page.input_bar.editor.accessibleName() == "Message"
    assert "Shift+Enter" in page.input_bar.editor.accessibleDescription()
    assert page.input_bar.send_button.accessibleName() == SEND_LABEL
    assert page.input_bar.send_button.toolTip() == SEND_LABEL
    assert page.conversation.accessibleName() == "Conversation"
    assert page.empty_notice.accessibleDescription() == SYSTEM_NOTICE


def test_tab_order_through_the_input_bar(page: ChatPage) -> None:
    bar = page.input_bar
    type_text(page, "x")
    bar.voice_button.setFocus(Qt.FocusReason.TabFocusReason)
    assert bar.voice_button.nextInFocusChain() is bar.editor
    QTest.keyClick(bar.voice_button, Qt.Key.Key_Tab)
    assert bar.editor.hasFocus()
    QTest.keyClick(bar.editor, Qt.Key.Key_Tab)
    assert bar.send_button.hasFocus()
    QTest.keyClick(bar.send_button, Qt.Key.Key_Backtab, Qt.KeyboardModifier.ShiftModifier)
    assert bar.editor.hasFocus()


def test_ctrl_1_puts_the_cursor_in_the_message_field(window: MainWindow) -> None:
    window.show_page("memory")
    window.sidebar.buttons["memory"].setFocus()
    shortcuts = {s.key().toString(): s for s in window.findChildren(QShortcut)}
    shortcuts["Ctrl+1"].activated.emit()
    assert window.current_page == "chat"
    assert window.chat_page.input_bar.editor.hasFocus()


def test_arrow_keys_move_through_messages_and_ctrl_c_copies(page: ChatPage) -> None:
    for text in ("one", "two"):
        send(page, text)
    view = page.conversation
    view.setFocus(Qt.FocusReason.TabFocusReason)
    assert view.keyboard_focused
    assert view.currentIndex().row() == 2  # the newest message ("two")
    QTest.keyClick(view, Qt.Key.Key_Up)
    assert view.currentIndex().row() == 1  # the notice
    QTest.keyClick(view, Qt.Key.Key_Home)
    assert view.currentIndex().row() == 0
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert QGuiApplication.clipboard().text() == "one"


def test_right_click_copy_message(page: ChatPage) -> None:
    for text in ("first message", "second message"):
        send(page, text)
    QGuiApplication.clipboard().clear()
    view = page.conversation
    view.setCurrentIndex(view.message_model.index(3, 0))
    target = view.visualRect(view.message_model.index(0, 0)).center()
    event = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, target, view.viewport().mapToGlobal(target)
    )
    QApplication.sendEvent(view.viewport(), event)  # a real right-click; returns at once
    menu = view.context_menu
    assert menu is not None
    assert menu.isVisible()
    assert view.currentIndex().row() == 0  # the clicked message, not the selected one
    (action,) = menu.actions()
    assert action.text() == ChatView.COPY_TEXT
    action.trigger()
    menu.close()
    assert QGuiApplication.clipboard().text() == "first message"


def test_the_menu_key_opens_the_menu_for_the_focused_message(page: ChatPage) -> None:
    for text in ("first message", "second message"):
        send(page, text)
    QGuiApplication.clipboard().clear()
    view = page.conversation
    view.setFocus(Qt.FocusReason.TabFocusReason)
    view.setCurrentIndex(view.message_model.index(2, 0))  # "second message"
    nowhere = QPoint(-50, -50)  # the Menu key's position is not over any message
    event = QContextMenuEvent(
        QContextMenuEvent.Reason.Keyboard, nowhere, view.viewport().mapToGlobal(nowhere)
    )
    QApplication.sendEvent(view.viewport(), event)
    menu = view.context_menu
    assert menu is not None
    assert menu.isVisible()
    box = view.visualRect(view.message_model.index(2, 0))
    top = view.viewport().mapToGlobal(box.topLeft()).y()
    assert top <= menu.pos().y() <= top + box.height()  # next to the focused message
    (action,) = menu.actions()
    action.trigger()
    menu.close()
    assert QGuiApplication.clipboard().text() == "second message"


def test_right_click_outside_a_message_opens_no_menu(page: ChatPage) -> None:
    send(page, "only one")
    view = page.conversation
    below = view.viewport().rect().bottomLeft() - QPoint(-4, 4)
    assert not view.indexAt(below).isValid()
    event = QContextMenuEvent(
        QContextMenuEvent.Reason.Mouse, below, view.viewport().mapToGlobal(below)
    )
    QApplication.sendEvent(view.viewport(), event)
    assert view.context_menu is None


def test_the_input_bar_shows_focus(page: ChatPage) -> None:
    assert page.input_bar.focused
    send(page, "something to look at")
    page.conversation.setFocus()
    QApplication.processEvents()
    assert not page.input_bar.focused


# ---------------------------------------------------------------- scrolling and layout


def test_new_messages_scroll_into_view(page: ChatPage) -> None:
    for number in range(30):
        send(page, f"message {number}")
    QApplication.processEvents()
    view = page.conversation
    assert view.verticalScrollBar().maximum() > 0
    assert view.at_end
    view.verticalScrollBar().setValue(0)
    send(page, "back to the end")
    QApplication.processEvents()
    assert view.at_end


def test_scrolling_is_animated_unless_motion_is_reduced(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    window = make_window(FakeBackend(snapshot()), monkeypatch, reduced=False)
    try:
        page = window.chat_page
        assert not page.conversation.reduced_motion
        for number in range(30):
            send(page, f"message {number}")
        view = page.conversation
        view.verticalScrollBar().setValue(0)
        send(page, "animated")
        assert view.scrolling
        wait_until(lambda: not view.scrolling)
        assert view.at_end
    finally:
        window.close()
        window.deleteLater()


def test_scrolling_reuses_text_layouts(page: ChatPage) -> None:
    for number in range(40):
        send(page, f"message {number} " * 6)
    view = page.conversation
    QApplication.processEvents()
    built = view.delegate.layout_count
    bar = view.verticalScrollBar()
    for value in range(0, bar.maximum(), 120):
        bar.setValue(value)
        view.viewport().repaint()
    assert view.delegate.layout_count == built


def test_dropped_messages_leave_the_view(qapp: QApplication) -> None:
    chat = ChatViewModel(max_messages=4)
    view = ChatView(chat)
    view.resize(600, 400)
    view.show()
    try:
        for text in ("one", "two", "three", "four"):
            chat.submit(text)
        QApplication.processEvents()
        model = view.message_model
        assert [model.index(row, 0).data() for row in range(model.rowCount())] == [
            "two",
            "three",
            "four",
        ]
        assert view.delegate.cached_layouts <= 4
        chat.clear()
        assert model.rowCount() == 0
        assert view.delegate.cached_layouts == 0
    finally:
        view.message_model.detach()
        view.deleteLater()


@pytest.mark.parametrize(("width", "height"), [(960, 600), (1200, 800), (1920, 1040)])
def test_layout_fits_every_window_size(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, width: int, height: int
) -> None:
    window = make_window(FakeBackend(snapshot()), monkeypatch, reduced=True)
    try:
        window.resize(width, height)
        QApplication.processEvents()
        page = window.chat_page
        for state in ("empty", "conversation"):
            if state == "conversation":
                for number in range(8):
                    send(page, f"message {number}")
            bar = page.input_bar
            inside = bar.mapTo(window, bar.rect().bottomRight())
            assert window.rect().contains(inside), state
            assert page.hint.isVisible()
            assert page.column.width() <= COLUMN_MAX
            if state == "conversation":
                assert page.conversation.height() > 120
    finally:
        window.close()
        window.deleteLater()


# ---------------------------------------------------------------- repaints


class PaintCounter(QObject):
    def __init__(self, *widgets: QWidget) -> None:
        super().__init__()
        self.counts = {widget: 0 for widget in widgets}
        for widget in widgets:
            widget.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if event.type() is QEvent.Type.Paint and watched in self.counts:
            self.counts[watched] += 1  # type: ignore[index]
        return False


def test_the_animated_orb_never_repaints_the_rest_of_the_window(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    """At 10 fps only the orb repaints: not the window, the page, the conversation,
    the sidebar or the status panel (no full-window repaints)."""
    window = make_window(FakeBackend(snapshot()), monkeypatch, reduced=False)
    try:
        window.apply_status(snapshot())  # idle: the orb animates at 10 fps
        page = window.chat_page
        send(page, "hello")
        QTest.qWait(400)  # layout settles, scrolling ends
        editor = page.input_bar.editor.viewport()  # the blinking text cursor
        watched = [window, *window.findChildren(QWidget)]
        counter = PaintCounter(*watched)
        QTest.qWait(1000)
        painted = {w for w, n in counter.counts.items() if n}
        names = [f"{type(w).__name__}:{w.objectName()}" for w in painted]
        assert counter.counts[page.orb] >= 5, names
        assert painted <= {page.orb, editor}, names
    finally:
        window.close()
        window.deleteLater()


def test_typing_and_sending_never_repaint_the_orb(page: ChatPage) -> None:
    """Reduced motion (no orb timer): the orb repaints only when its state or size
    changes, never because of the chat."""
    send(page, "first")  # the orb shrinks once, when the conversation starts
    QApplication.processEvents()
    paints = page.orb.paint_count
    type_text(page, "typing a few words")
    QTest.keyClick(page.input_bar.editor, ENTER)
    send(page, "and another")
    QApplication.processEvents()
    assert page.orb.paint_count == paints
