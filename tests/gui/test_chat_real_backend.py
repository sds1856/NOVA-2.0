"""The Chat page with NOVA's real backend: kernel thread, database and chat runtime.

No AI service is set up (the default), so NOVA answers itself and nothing is sent
anywhere; the network guard would fail the test if anything tried."""

from __future__ import annotations

import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from nova import app
from nova.runtime.kernel_thread import KernelThread
from nova.runtime.ui_backend import CoreUiBackend
from nova.ui import platform
from nova.ui.main_window import MainWindow
from nova.ui.viewmodels.chat import NOVA_LABEL, Sender
from tests.gui.test_settings import start


def wait_until(condition: Callable[[], bool], timeout_s: float = 10) -> None:
    deadline = time.monotonic() + timeout_s
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        QTest.qWait(20)


@pytest.fixture
def running(
    qapp: QApplication, nova_home: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[MainWindow, app.CoreServices]]:
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)
    services = start()
    kernel = app.create_kernel(services, ())
    host = KernelThread(kernel, tick_interval_s=0.1)
    chat = app.create_chat_runtime(services, kernel, host)
    backend = CoreUiBackend(
        health=services.health,
        kernel=kernel,
        connectivity=services.connectivity,
        settings=services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=app.APP_NAME,
        version="test",
        phase=lambda: host.phase,
        chat=chat,
    )
    host.on_tick = backend.refresh
    assert host.start(wait_s=10)
    window = MainWindow(backend)
    window.resize(1200, 800)
    window.show()
    QApplication.processEvents()
    try:
        yield window, services
    finally:
        window.close()
        window.deleteLater()
        host.request_stop("test")
        assert host.join(10) is not None
        services.close()


def test_a_message_is_answered_by_nova_through_the_kernel_thread(
    running: tuple[MainWindow, app.CoreServices],
) -> None:
    window, services = running
    page = window.chat_page
    assert "No AI service is set up" in page.empty_notice.label.text()
    page.input_bar.editor.setPlainText("What can you do?")
    QTest.keyClick(page.input_bar.editor, Qt.Key.Key_Return)
    wait_until(lambda: len(page.chat.messages) == 2 and not page.chat.busy)

    user, reply = page.chat.messages
    assert (user.sender, user.text) == (Sender.USER, "What can you do?")
    assert reply.sender is Sender.NOVA
    assert reply.sender_label == NOVA_LABEL
    assert reply.state == "complete"
    assert "/help" in reply.text
    # Saved: the conversation is in the database and reopens after "New chat".
    cid = page.chat.conversation_id
    assert cid is not None
    assert [m.role for m in services.storage.chat_messages(cid)] == ["user", "nova"]
    page.new_conversation()
    assert page.chat.messages == ()
    page.open_conversation(cid)
    assert [m.text for m in page.chat.messages] == ["What can you do?", reply.text]


def test_a_command_is_answered_and_cannot_be_retried(
    running: tuple[MainWindow, app.CoreServices],
) -> None:
    window, _ = running
    page = window.chat_page
    page.input_bar.editor.setPlainText("/time")
    QTest.keyClick(page.input_bar.editor, Qt.Key.Key_Return)
    wait_until(lambda: len(page.chat.messages) == 2 and not page.chat.busy)
    assert page.chat.messages[-1].sender is Sender.NOVA
    assert not page.reply_bar.retry_button.isVisible()
