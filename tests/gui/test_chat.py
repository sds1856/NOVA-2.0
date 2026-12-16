"""The Chat page (M4.6, M7.4): input bar, conversation, replies with who wrote them,
Stop and Retry, saved conversations, keyboard, repaints.

The backend is a scripted fake: a reply exists only when a test plays it (``answer``),
so these tests also show that the window never makes one up."""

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
from nova.ui.contracts import ChatMessageView, ChatUpdate, ChatUpdateKind
from nova.ui.main_window import MainWindow
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.chat import (
    MAX_MESSAGE_CHARS,
    NOVA_LABEL,
    VOICE_NOTICE,
    ChatViewModel,
    Sender,
    ai_notice,
    too_long_notice,
)
from nova.ui.widgets.chat_view import MESSAGE_ROLE, ChatView
from nova.ui.widgets.input_bar import MAX_LINES, SEND_LABEL, VOICE_LABEL
from nova.ui.widgets.pages import COLUMN_MAX, KEY_HINT, ORB_COMPACT, ChatPage
from tests.gui.fakes import FAKE_PROVIDERS, FakeBackend
from tests.ui.snapshots import snapshot

ENTER = Qt.Key.Key_Return
SHIFT = Qt.KeyboardModifier.ShiftModifier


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


def backend_of(page: ChatPage) -> FakeBackend:
    backend = page._backend  # pyright: ignore[reportPrivateUsage]
    assert isinstance(backend, FakeBackend)
    return backend


def finish(page: ChatPage) -> None:
    """The backend says no reply is on its way any more (as after an answer)."""
    cid = page.chat.conversation_id
    if cid is not None:
        backend_of(page).publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
    QApplication.processEvents()


def send(page: ChatPage, text: str, *, then_idle: bool = True) -> None:
    page.input_bar.editor.setPlainText(text)
    QTest.keyClick(page.input_bar.editor, ENTER)
    QApplication.processEvents()
    if then_idle:
        finish(page)


_ids = iter(range(10_000, 20_000))


def answer(
    page: ChatPage,
    *parts: str,
    writer: str = "Alpha AI",
    role: str = "assistant",
    state: str = "complete",
    error: str = "",
) -> int:
    """Play a reply arriving in pieces, as the real backend delivers it."""
    backend = backend_of(page)
    cid = page.chat.conversation_id
    assert cid is not None
    mid = next(_ids)
    pid = None if role == "nova" else "alpha"

    def view(text: str, now: str) -> ChatMessageView:
        return ChatMessageView(mid, role, writer, text, now, pid)  # type: ignore[arg-type]

    backend.replying.add(cid)
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, view("", "streaming")))
    text = ""
    for part in parts:
        text += part
        backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_TEXT, cid, view(text, "streaming")))
        QApplication.processEvents()
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, view(text, state), error))
    backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
    QApplication.processEvents()
    return mid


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


# ---------------------------------------------------------------- rendering and replies


def test_before_the_first_message_the_ai_notice_is_shown(page: ChatPage) -> None:
    assert page.empty_notice.isVisible()
    assert page.empty_notice.label.text() == ai_notice(FAKE_PROVIDERS)
    assert "Alpha AI" in page.empty_notice.label.text()
    assert not page.conversation.isVisible()
    assert not page.compact


def test_without_ai_services_the_notice_says_so(window: MainWindow) -> None:
    from dataclasses import replace

    backend = backend_of(window.chat_page)
    backend.provider_view = replace(FAKE_PROVIDERS, providers=(FAKE_PROVIDERS.providers[1],))
    window.apply_status(snapshot())
    assert "No AI service is set up" in window.chat_page.empty_notice.label.text()


def test_a_sent_message_is_rendered_and_goes_to_the_backend(page: ChatPage) -> None:
    send(page, "Hello NOVA")
    assert backend_of(page).sent == [(page.chat.conversation_id, "Hello NOVA")]
    model = page.conversation.message_model
    assert model.rowCount() == 1
    first = model.index(0, 0)
    assert first.data(Qt.ItemDataRole.DisplayRole) == "Hello NOVA"
    assert str(first.data(Qt.ItemDataRole.AccessibleTextRole)).startswith("You, ")
    assert str(first.data(Qt.ItemDataRole.AccessibleTextRole)).endswith(": Hello NOVA")
    assert page.conversation.isVisible()
    assert not page.empty_notice.isVisible()
    assert page.compact
    assert page.orb.maximumWidth() == ORB_COMPACT
    assert page.conversation_bar.title.full_text == "Hello NOVA"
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


def test_a_reply_streams_in_and_shows_who_wrote_it(page: ChatPage) -> None:
    send(page, "Capital of France?", then_idle=False)
    assert page.reply_bar.isVisible()
    assert page.reply_bar.stop_button.isVisible()
    assert page.reply_bar.status.text() == "Waiting for the reply..."
    backend = backend_of(page)
    cid = page.chat.conversation_id
    assert cid is not None
    started = ChatMessageView(7, "assistant", "Alpha AI", "", "streaming", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, started))
    grown = ChatMessageView(7, "assistant", "Alpha AI", "Par", "streaming", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_TEXT, cid, grown))
    QApplication.processEvents()
    assert page.reply_bar.status.text() == "Alpha AI is writing..."
    model = page.conversation.message_model
    assert model.rowCount() == 2
    assert "writing" in str(model.index(1, 0).data(Qt.ItemDataRole.AccessibleTextRole))
    done = ChatMessageView(7, "assistant", "Alpha AI", "Paris", "complete", "alpha")
    backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, done))
    backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
    QApplication.processEvents()
    assert model.rowCount() == 2  # the reply grew in place
    assert model.index(1, 0).data() == "Paris"
    assert str(model.index(1, 0).data(Qt.ItemDataRole.AccessibleTextRole)).startswith("Alpha AI, ")
    assert not page.reply_bar.isVisible()  # nothing to stop or retry


def test_nova_answers_are_labelled_not_ai(page: ChatPage) -> None:
    send(page, "hello", then_idle=False)
    answer(page, "No AI service is set up.", writer="NOVA", role="nova")
    message = page.conversation.message_model.index(1, 0).data(MESSAGE_ROLE)
    assert message.sender is Sender.NOVA
    assert message.sender_label == NOVA_LABEL


def test_stop_asks_the_backend_and_retry_answers_again(page: ChatPage) -> None:
    send(page, "a long question", then_idle=False)
    QTest.mouseClick(page.reply_bar.stop_button, Qt.MouseButton.LeftButton)
    backend = backend_of(page)
    assert backend.stops == [page.chat.conversation_id]
    answer(page, "Half an", state="stopped")
    assert page.reply_bar.retry_button.isVisible()
    assert not page.reply_bar.stop_button.isVisible()
    assert "stopped" in page.chat.messages[-1].meta_label
    QTest.mouseClick(page.reply_bar.retry_button, Qt.MouseButton.LeftButton)
    assert backend.retries == [page.chat.conversation_id]
    assert page.reply_bar.stop_button.isVisible()


def test_a_failure_is_shown_and_can_be_retried(page: ChatPage) -> None:
    send(page, "question", then_idle=False)
    answer(
        page,
        "The service refused it.",
        writer="NOVA",
        role="nova",
        state="failed",
        error="The service refused it.",
    )
    assert page.hint.text() == "The service refused it."
    assert page.reply_bar.retry_button.isVisible()


def test_a_refused_message_stays_in_the_field_with_the_reason(page: ChatPage) -> None:
    from nova.ui.contracts import ActionResult

    backend = backend_of(page)
    backend.send_message = lambda cid, text: ActionResult(False, "Not sent: it looks like a key.")  # type: ignore[method-assign]
    send(page, "gsk_notarealkey")
    assert page.input_bar.text == "gsk_notarealkey"
    assert page.hint.text() == "Not sent: it looks like a key."
    assert page.chat.messages == ()


def test_one_reply_at_a_time(page: ChatPage) -> None:
    send(page, "first", then_idle=False)
    send(page, "second", then_idle=False)
    assert [text for _, text in backend_of(page).sent] == ["first"]
    assert page.input_bar.text == "second"  # kept, to send when the reply is done
    assert "still answering" in page.hint.text()


# ---------------------------------------------------------------- saved conversations


def test_history_menu_opens_a_saved_conversation(page: ChatPage) -> None:
    backend = backend_of(page)
    cid = backend.add_conversation(
        "Trip & plans",
        ChatMessageView(1, "user", "You", "Where to?"),
        ChatMessageView(2, "assistant", "Alpha AI", "Rome"),
    )
    QTest.mouseClick(page.conversation_bar.history_button, Qt.MouseButton.LeftButton)
    menu = page.history_menu
    assert menu is not None
    assert menu.isVisible()
    titles = [a.text() for a in menu.actions() if not a.isSeparator()]
    assert titles[0] == "Trip && plans"  # & is shown, never a shortcut marker
    menu.actions()[0].trigger()
    menu.close()
    assert page.chat.conversation_id == cid
    assert page.conversation_bar.title.full_text == "Trip & plans"
    assert [m.text for m in page.chat.messages] == ["Where to?", "Rome"]


def test_new_chat_keeps_the_old_one_saved(page: ChatPage) -> None:
    send(page, "first conversation")
    old = page.chat.conversation_id
    QTest.mouseClick(page.conversation_bar.new_button, Qt.MouseButton.LeftButton)
    assert page.chat.messages == ()
    assert page.empty_notice.isVisible()
    assert page.input_bar.editor.hasFocus()
    assert old in backend_of(page).titles


def test_delete_this_conversation(page: ChatPage) -> None:
    send(page, "delete me")
    cid = page.chat.conversation_id
    page.delete_current()
    assert cid not in backend_of(page).titles
    assert page.chat.messages == ()
    assert page.hint.text() == "Deleted."


def test_delete_all_asks_first_and_cancel_keeps_everything(page: ChatPage) -> None:
    send(page, "one")
    QTest.mouseClick(page.conversation_bar.new_button, Qt.MouseButton.LeftButton)
    send(page, "two")
    page.ask_delete_all()
    assert page.confirm_bar.isVisible()
    assert "Delete all 2 saved conversation(s)?" in page.confirm_bar.question.text()
    assert page.confirm_bar.cancel_button.hasFocus()  # the safe choice
    QTest.keyClick(page.confirm_bar.cancel_button, Qt.Key.Key_Space)
    assert not page.confirm_bar.isVisible()
    assert len(backend_of(page).titles) == 2
    page.ask_delete_all()
    QTest.mouseClick(page.confirm_bar.confirm_button, Qt.MouseButton.LeftButton)
    assert backend_of(page).titles == {}
    assert page.chat.messages == ()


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


def test_no_reply_is_ever_made_up(page: ChatPage) -> None:
    send(page, "Are you there?", then_idle=False)
    QTest.qWait(1500)
    assert [m.sender for m in page.chat.messages] == [Sender.USER]
    assert page.conversation.message_model.rowCount() == 1


# ---------------------------------------------------------------- closing


def test_closing_stops_listening_and_a_new_window_starts_a_new_conversation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    backend = FakeBackend(snapshot())
    first = make_window(backend, monkeypatch, reduced=True)
    send(first.chat_page, "keep me saved")
    chat = first.chat_page.chat
    first.close()
    QApplication.processEvents()
    assert chat.messages == ()
    assert backend.chat_listeners == []  # the bridge unsubscribed
    assert len(backend.titles) == 1  # the conversation stays saved
    first.deleteLater()
    second = make_window(backend, monkeypatch, reduced=True)
    try:
        assert second.chat_page.chat.messages == ()
        assert second.chat_page.empty_notice.isVisible()
    finally:
        second.close()
        second.deleteLater()
    assert "keep me" not in str(backend.window_state)


def test_message_text_is_never_logged(page: ChatPage, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG):
        send(page, "secret-ish text 8f3a")
        send(page, "x" * (MAX_MESSAGE_CHARS + 1))
    assert "8f3a" not in caplog.text
    assert "xxxx" not in caplog.text


# ---------------------------------------------------------------- the microphone button


def test_the_voice_button_only_shows_the_notice(qapp: QApplication) -> None:
    page = ChatPage(FakeBackend(), hint_ms=60)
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
    assert page.empty_notice.accessibleDescription() == ai_notice(FAKE_PROVIDERS)
    assert page.conversation_bar.new_button.accessibleName() == "New chat"
    assert page.conversation_bar.history_button.accessibleName() == "Conversation history"
    assert page.reply_bar.stop_button.accessibleName() == "Stop the reply"
    assert page.reply_bar.retry_button.accessibleName() == "Answer again"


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
    send(page, "one", then_idle=False)
    answer(page, "reply")
    send(page, "two")
    view = page.conversation
    view.setFocus(Qt.FocusReason.TabFocusReason)
    assert view.keyboard_focused
    assert view.currentIndex().row() == 2  # the newest message ("two")
    QTest.keyClick(view, Qt.Key.Key_Up)
    assert view.currentIndex().row() == 1  # the reply
    QTest.keyClick(view, Qt.Key.Key_Home)
    assert view.currentIndex().row() == 0
    QTest.keyClick(view, Qt.Key.Key_C, Qt.KeyboardModifier.ControlModifier)
    assert QGuiApplication.clipboard().text() == "one"


def test_right_click_copy_message(page: ChatPage) -> None:
    for text in ("first message", "second message"):
        send(page, text)
    QGuiApplication.clipboard().clear()
    view = page.conversation
    view.setCurrentIndex(view.message_model.index(1, 0))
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
    view.setCurrentIndex(view.message_model.index(1, 0))  # "second message"
    nowhere = QPoint(-50, -50)  # the Menu key's position is not over any message
    event = QContextMenuEvent(
        QContextMenuEvent.Reason.Keyboard, nowhere, view.viewport().mapToGlobal(nowhere)
    )
    QApplication.sendEvent(view.viewport(), event)
    menu = view.context_menu
    assert menu is not None
    assert menu.isVisible()
    box = view.visualRect(view.message_model.index(1, 0))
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
    backend = FakeBackend()
    chat = ChatViewModel(backend, max_messages=3)
    backend.watch_chat(chat.apply)
    view = ChatView(chat)
    view.resize(600, 400)
    view.show()
    try:
        for text in ("one", "two", "three", "four"):
            chat.submit(text)
            cid = chat.conversation_id
            assert cid is not None
            backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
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


def test_typing_sending_and_replies_never_repaint_the_orb(page: ChatPage) -> None:
    """Reduced motion (no orb timer): the orb repaints only when its state or size
    changes, never because of the chat."""
    send(page, "first")  # the orb shrinks once, when the conversation starts
    QApplication.processEvents()
    paints = page.orb.paint_count
    type_text(page, "typing a few words")
    QTest.keyClick(page.input_bar.editor, ENTER)
    answer(page, "a reply ", "arriving ", "in pieces")
    send(page, "and another")
    QApplication.processEvents()
    assert page.orb.paint_count == paints
