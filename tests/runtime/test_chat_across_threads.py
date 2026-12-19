"""M7.3: chat through the real kernel thread, as the window uses it (no AI service set up,
so NOVA answers itself and nothing is sent anywhere)."""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta

from nova import app
from nova.core.storage import Storage
from nova.runtime.kernel_thread import KernelThread
from nova.ui.contracts import ChatUpdate, ChatUpdateKind


def test_call_soon_runs_on_the_kernel_thread_only_while_running(
    services: app.CoreServices,
) -> None:
    host = KernelThread(app.create_kernel(services, []))
    assert not host.call_soon(lambda: None)  # not started
    assert host.start(wait_s=10)
    ran = threading.Event()
    names: list[str] = []

    def record() -> None:
        names.append(threading.current_thread().name)
        ran.set()

    assert host.call_soon(record)
    assert ran.wait(5)
    assert names == ["nova-kernel"]
    host.request_stop("test")
    assert host.join(10) is not None
    assert not host.call_soon(lambda: None)  # stopped


def test_a_message_from_the_gui_thread_is_answered_on_the_kernel_thread(
    services: app.CoreServices,
) -> None:
    kernel = app.create_kernel(services, [])
    host = KernelThread(kernel)
    chat = app.create_chat_runtime(services, kernel, host)
    updates: list[tuple[ChatUpdate, str]] = []
    idle = threading.Event()

    def listen(update: ChatUpdate) -> None:
        updates.append((update, threading.current_thread().name))
        if update.kind is ChatUpdateKind.IDLE:
            idle.set()

    chat.watch_chat(listen)
    assert host.start(wait_s=10)
    try:
        result = chat.send_message(None, "What can you do?")
        assert result.ok
        assert idle.wait(10)
        assert {name for _, name in updates} == {"nova-kernel"}
        finished = next(u for u, _ in updates if u.kind is ChatUpdateKind.REPLY_FINISHED)
        assert finished.message is not None
        assert finished.message.writer == "NOVA"  # no AI service is set up
        assert result.conversation_id is not None
        stored = chat.conversation_messages(result.conversation_id)
        assert [m.role for m in stored] == ["user", "nova"]
    finally:
        host.request_stop("test")
        assert host.join(10) is not None


def test_start_up_marks_unfinished_replies_and_prunes_old_history(
    services: app.CoreServices,
) -> None:
    db: Storage = services.storage
    cid = db.create_conversation("cut off")
    mid = db.add_chat_message(cid, "assistant", "half", provider_id="x", state="streaming")
    old = db.create_conversation("old")
    with db._transaction() as conn:  # pyright: ignore[reportPrivateUsage]
        stamp = (datetime.now(UTC) - timedelta(days=40)).isoformat(timespec="seconds")
        conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (stamp, old))

    app._tidy_chat_history(db, keep_days=0)  # pyright: ignore[reportPrivateUsage]
    assert db.chat_messages(cid)[0].state == "interrupted"
    assert db.get_conversation(old) is not None  # 0 keeps everything
    assert mid

    app._tidy_chat_history(db, keep_days=30)  # pyright: ignore[reportPrivateUsage]
    assert db.get_conversation(old) is None
    assert db.get_conversation(cid) is not None
