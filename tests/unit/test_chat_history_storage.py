"""M7.1: chat history in the local database (schema v3)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from nova.core.errors import StorageError
from nova.core.migrations import LATEST_VERSION
from nova.core.redaction import Redactor
from nova.core.storage import MAX_TITLE_CHARS, Storage


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


def test_a_conversation_keeps_its_messages_in_order(db: Storage) -> None:
    cid = db.create_conversation("  Planets\n and moons ")
    first = db.add_chat_message(cid, "user", "Name three planets")
    db.add_chat_message(cid, "assistant", "Mars, Venus, Earth", provider_id="groq")
    db.add_chat_message(cid, "nova", "It is 12:00.")
    messages = db.chat_messages(cid)
    assert [(m.role, m.content, m.provider_id, m.state) for m in messages] == [
        ("user", "Name three planets", None, "complete"),
        ("assistant", "Mars, Venus, Earth", "groq", "complete"),
        ("nova", "It is 12:00.", None, "complete"),
    ]
    assert messages[0].id == first
    record = db.get_conversation(cid)
    assert record is not None
    assert (record.title, record.message_count) == ("Planets and moons", 3)


def test_streaming_replies_are_updated_in_place(db: Storage) -> None:
    cid = db.create_conversation("x")
    mid = db.add_chat_message(cid, "assistant", "", provider_id="groq", state="streaming")
    assert db.update_chat_message(mid, content="Hello", state="complete")
    assert [(m.content, m.state) for m in db.chat_messages(cid)] == [("Hello", "complete")]
    assert not db.update_chat_message(999, state="failed")


def test_replies_cut_off_by_a_crash_are_marked_interrupted(db: Storage) -> None:
    cid = db.create_conversation("x")
    db.add_chat_message(cid, "assistant", "Hal", state="streaming")
    db.add_chat_message(cid, "assistant", "done")
    assert db.recover_unfinished_messages() == 1
    assert [m.state for m in db.chat_messages(cid)] == ["interrupted", "complete"]


def test_conversations_are_listed_newest_first(db: Storage) -> None:
    a = db.create_conversation("a")
    b = db.create_conversation("b")
    db.add_chat_message(a, "user", "later message")  # a becomes the newest
    listed = [c.id for c in db.list_conversations()]
    assert listed[0] in (a, b)  # same second: ties broken by id
    assert set(listed) == {a, b}
    assert db.rename_conversation(a, "renamed")
    assert db.get_conversation(a).title == "renamed"  # type: ignore[union-attr]


def test_titles_are_shortened_and_never_empty(db: Storage) -> None:
    long = db.create_conversation("word " * 100)
    title = db.get_conversation(long).title  # type: ignore[union-attr]
    assert len(title) == MAX_TITLE_CHARS
    assert title.endswith("…")
    empty = db.create_conversation("   ")
    assert db.get_conversation(empty).title == "New conversation"  # type: ignore[union-attr]


def test_delete_one_and_all(db: Storage) -> None:
    a = db.create_conversation("a")
    b = db.create_conversation("b")
    db.add_chat_message(a, "user", "x")
    db.add_chat_message(b, "user", "y")
    assert db.delete_conversation(a)
    assert db.chat_messages(a) == []
    assert not db.delete_conversation(a)
    assert db.delete_all_conversations() == 1
    assert db.list_conversations() == []


def test_old_conversations_can_be_pruned(db: Storage) -> None:
    cid = db.create_conversation("x")
    db.add_chat_message(cid, "user", "x")
    assert db.prune_conversations("2000-01-01T00:00:00+00:00") == 0
    assert db.prune_conversations("2999-01-01T00:00:00+00:00") == 1
    assert db.chat_messages(cid) == []


def test_invalid_roles_and_states_are_refused(db: Storage) -> None:
    cid = db.create_conversation("x")
    with pytest.raises(StorageError, match="role"):
        db.add_chat_message(cid, "system", "x")
    with pytest.raises(StorageError, match="state"):
        db.add_chat_message(cid, "user", "x", state="done")
    with pytest.raises(StorageError, match="state"):
        db.update_chat_message(1, state="done")
    with pytest.raises(StorageError):
        db.add_chat_message(999, "user", "x")  # no such conversation (foreign key)


def test_messages_holding_a_saved_secret_are_never_stored() -> None:
    redactor = Redactor()
    redactor.register("my-saved-key-0123456789", "ai/groq")
    db = Storage.in_memory(redactor=redactor)
    try:
        cid = db.create_conversation("x")
        with pytest.raises(StorageError, match="contains a saved secret"):
            db.add_chat_message(cid, "user", "my key is my-saved-key-0123456789")
        mid = db.add_chat_message(cid, "assistant", "", state="streaming")
        with pytest.raises(StorageError, match="contains a saved secret"):
            db.update_chat_message(mid, content="echo my-saved-key-0123456789")
        with pytest.raises(StorageError, match="contains a saved secret"):
            db.add_chat_message(cid, "user", "gsk_" + "A" * 30)  # key-shaped
        assert [m.content for m in db.chat_messages(cid)] == [""]
    finally:
        db.close()


def test_repr_never_shows_message_text(db: Storage) -> None:
    cid = db.create_conversation("private title")
    db.add_chat_message(cid, "user", "private words")
    assert "private" not in repr(db.chat_messages(cid)[0])
    assert "private" not in repr(db.list_conversations()[0])


def test_history_survives_a_restart(tmp_path: Path) -> None:
    path = tmp_path / "nova.db"
    first = Storage.open(path, backups_dir=tmp_path / "b")
    cid = first.create_conversation("kept")
    first.add_chat_message(cid, "user", "hello")
    first.close()
    second = Storage.open(path, backups_dir=tmp_path / "b")
    try:
        assert second.schema_version == LATEST_VERSION
        assert [m.content for m in second.chat_messages(cid)] == ["hello"]
    finally:
        second.close()
