from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

import nova.core.storage as storage_module
from nova.core.errors import StorageError
from nova.core.migrations import (
    LATEST_VERSION,
    MIGRATIONS,
    Migration,
    current_version,
    migrate,
)
from nova.core.storage import Storage, backup_database


def autocommit(path: Path | str = ":memory:") -> sqlite3.Connection:
    return sqlite3.connect(path, isolation_level=None)


def test_migrations_are_contiguous_from_one() -> None:
    assert [m.version for m in MIGRATIONS] == list(range(1, len(MIGRATIONS) + 1))


def test_fresh_migration_and_idempotency() -> None:
    conn = autocommit()
    first = migrate(conn)
    assert first.from_version == 0
    assert first.migrated
    second = migrate(conn)
    assert not second.migrated
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"app_meta", "settings", "secret_index"} <= tables


def test_secret_index_has_no_value_column() -> None:
    conn = autocommit()
    migrate(conn)
    columns = {r[1] for r in conn.execute("PRAGMA table_info(secret_index)")}
    assert columns == {"secret_id", "created_at", "updated_at"}


def test_failed_migration_rolls_back_completely() -> None:
    conn = autocommit()
    migrate(conn)
    broken = (
        *MIGRATIONS,
        Migration(
            LATEST_VERSION + 1,
            "broken",
            ("CREATE TABLE half_done (x INTEGER)", "THIS IS NOT SQL"),
        ),
    )
    with pytest.raises(StorageError, match="rolled back"):
        migrate(conn, migrations=broken)
    assert current_version(conn) == LATEST_VERSION
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "half_done" not in tables


def test_backup_runs_before_upgrading_existing_data(tmp_path: Path) -> None:
    db_path = tmp_path / "nova.db"
    conn = autocommit(db_path)
    migrate(conn)
    conn.execute("INSERT INTO settings VALUES ('k', '\"v\"', 'now')")
    calls: list[int] = []

    def backup(version: int) -> Path:
        calls.append(version)
        return backup_database(conn, tmp_path / "backups", version, keep=3)

    upgraded = (
        *MIGRATIONS,
        Migration(LATEST_VERSION + 1, "add table", ("CREATE TABLE extra (x INTEGER)",)),
    )
    result = migrate(conn, backup=backup, migrations=upgraded)
    assert calls == [LATEST_VERSION]
    assert result.backup is not None
    copy = sqlite3.connect(result.backup)
    assert copy.execute("SELECT value_json FROM settings WHERE key='k'").fetchone()[0] == '"v"'
    assert copy.execute("PRAGMA user_version").fetchone()[0] == LATEST_VERSION  # before
    copy.close()
    conn.close()


def test_backups_are_pruned_to_keep(tmp_path: Path) -> None:
    conn = autocommit()
    migrate(conn)
    made = [backup_database(conn, tmp_path / "b", 1, keep=3) for _ in range(5)]
    remaining = sorted(p.name for p in (tmp_path / "b").iterdir())
    assert remaining == sorted(p.name for p in made[-3:])


# ---------------------------------------------------------------- backup name collisions
# Windows' clock advances in steps of milliseconds, so back-to-back backups can get the
# same timestamp. Each backup must still get its own file, and no existing file may ever
# be overwritten.

FROZEN_STAMP = "20260101T000000000000Z"


def freeze_backup_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every backup gets the same timestamp: a guaranteed collision on any OS."""
    monkeypatch.setattr(storage_module, "_timestamp", lambda: FROZEN_STAMP)


def file_db_with_marker(path: Path, marker: str) -> sqlite3.Connection:
    conn = autocommit(path)
    migrate(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS marker (value TEXT)")
    conn.execute("DELETE FROM marker")
    conn.execute("INSERT INTO marker VALUES (?)", (marker,))
    return conn


def read_backup(path: Path) -> str:
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return str(conn.execute("SELECT value FROM marker").fetchone()[0])
    finally:
        conn.close()


def test_backups_with_the_same_timestamp_never_overwrite_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_backup_clock(monkeypatch)
    conn = file_db_with_marker(tmp_path / "live.db", "first")
    made: list[Path] = []
    for marker in ("first", "second", "third"):
        conn.execute("UPDATE marker SET value = ?", (marker,))
        made.append(backup_database(conn, tmp_path / "b", 1, keep=10))
    conn.close()
    assert len(set(made)) == 3  # three files, not one file written three times
    assert [p.name for p in made] == [
        f"nova-{FROZEN_STAMP}-v1.db",  # the first keeps the usual name
        f"nova-{FROZEN_STAMP}.001-v1.db",
        f"nova-{FROZEN_STAMP}.002-v1.db",
    ]
    # Each backup still holds its own snapshot: nothing was overwritten.
    assert [read_backup(p) for p in made] == ["first", "second", "third"]


def test_an_existing_file_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_backup_clock(monkeypatch)
    backups = tmp_path / "b"
    backups.mkdir()
    taken = backups / f"nova-{FROZEN_STAMP}-v1.db"
    taken.write_bytes(b"not mine")
    conn = file_db_with_marker(tmp_path / "live.db", "new")
    made = backup_database(conn, backups, 1, keep=10)
    conn.close()
    assert made != taken
    assert taken.read_bytes() == b"not mine"  # untouched
    assert read_backup(made) == "new"


def test_pruning_keeps_the_newest_backups_when_timestamps_collide(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_backup_clock(monkeypatch)
    conn = file_db_with_marker(tmp_path / "live.db", "0")
    made: list[Path] = []
    for n in range(5):
        conn.execute("UPDATE marker SET value = ?", (str(n),))
        made.append(backup_database(conn, tmp_path / "b", 1, keep=2))
    conn.close()
    remaining = sorted((tmp_path / "b").iterdir())
    assert remaining == made[-2:]  # the two newest, by creation order
    assert [read_backup(p) for p in remaining] == ["3", "4"]


def test_concurrent_backups_in_one_clock_tick_all_get_their_own_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_backup_clock(monkeypatch)
    live = tmp_path / "live.db"
    file_db_with_marker(live, "same").close()
    start = threading.Barrier(8)
    made: list[Path] = []
    errors: list[BaseException] = []

    def worker() -> None:
        conn = sqlite3.connect(live)  # one connection per thread
        try:
            start.wait()
            made.append(backup_database(conn, tmp_path / "b", 1, keep=100))
        except BaseException as exc:
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    assert len(made) == 8
    assert len(set(made)) == 8  # exclusive creation: no two threads got the same name
    assert all(read_backup(p) == "same" for p in made)


def test_running_out_of_names_fails_loudly_and_overwrites_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    freeze_backup_clock(monkeypatch)
    monkeypatch.setattr(storage_module, "MAX_BACKUP_NAME_ATTEMPTS", 2)
    conn = file_db_with_marker(tmp_path / "live.db", "kept")
    made = [backup_database(conn, tmp_path / "b", 1, keep=10) for _ in range(2)]
    conn.execute("UPDATE marker SET value = 'lost'")
    with pytest.raises(FileExistsError, match="No free backup file name"):
        backup_database(conn, tmp_path / "b", 1, keep=10)
    conn.close()
    assert sorted((tmp_path / "b").iterdir()) == made
    assert [read_backup(p) for p in made] == ["kept", "kept"]


def test_back_to_back_backups_with_the_real_clock_are_all_kept(tmp_path: Path) -> None:
    # No mocking: on Windows (coarse clock) these collide in practice; this is the case
    # that made test_backups_are_pruned_to_keep fail intermittently on Windows CI.
    conn = autocommit()
    migrate(conn)
    made = [backup_database(conn, tmp_path / "b", 1, keep=50) for _ in range(30)]
    assert len(set(made)) == 30
    assert sorted((tmp_path / "b").iterdir()) == made  # name order == creation order


def test_storage_open_backs_up_before_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "data" / "nova.db"
    Storage.open(db_path, backups_dir=tmp_path / "backups").close()
    import nova.core.storage as storage_module

    upgraded = (
        *MIGRATIONS,
        Migration(LATEST_VERSION + 1, "add table", ("CREATE TABLE extra (x INTEGER)",)),
    )
    real_migrate = storage_module.migrate
    monkeypatch.setattr(
        storage_module,
        "migrate",
        lambda conn, backup=None: real_migrate(conn, backup=backup, migrations=upgraded),  # pyright: ignore
    )
    db = Storage.open(db_path, backups_dir=tmp_path / "backups")
    assert db.migration.backup is not None
    assert db.migration.backup.exists()
    db.close()


def test_backup_can_be_disabled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = tmp_path / "data" / "nova.db"
    Storage.open(db_path, backups_dir=tmp_path / "backups").close()
    import nova.core.storage as storage_module

    upgraded = (
        *MIGRATIONS,
        Migration(LATEST_VERSION + 1, "add table", ("CREATE TABLE extra (x INTEGER)",)),
    )
    real_migrate = storage_module.migrate
    monkeypatch.setattr(
        storage_module,
        "migrate",
        lambda conn, backup=None: real_migrate(conn, backup=backup, migrations=upgraded),  # pyright: ignore
    )
    db = Storage.open(db_path, backups_dir=tmp_path / "backups", backup_before_migration=False)
    assert db.migration.backup is None
    assert not (tmp_path / "backups").exists()
    db.close()


def test_a_v1_database_is_upgraded_to_the_latest_keeping_its_data(tmp_path: Path) -> None:
    # What every M4 installation has: schema v1 with settings in it.
    db_path = tmp_path / "data" / "nova.db"
    db_path.parent.mkdir()
    conn = autocommit(db_path)
    migrate(conn, migrations=MIGRATIONS[:1])
    conn.execute("INSERT INTO settings VALUES ('ui:reduce_motion', '\"on\"', 'now')")
    install_id = conn.execute("SELECT value FROM app_meta WHERE key='install_id'").fetchone()[0]
    conn.close()

    db = Storage.open(db_path, backups_dir=tmp_path / "backups")
    try:
        assert db.migration.from_version == 1
        assert db.schema_version == LATEST_VERSION
        assert db.migration.backup is not None  # the v1 file was copied first
        assert db.get_setting("ui:reduce_motion") == "on"
        assert db.get_meta("install_id") == install_id
        assert db.increment_counter("ai.requests.x", "2026-12-16") == 1
    finally:
        db.close()


def test_a_v2_database_gains_chat_history_keeping_its_counts(tmp_path: Path) -> None:
    # What every M5 and M6 installation has: schema v2 with usage counters.
    db_path = tmp_path / "data" / "nova.db"
    db_path.parent.mkdir()
    conn = autocommit(db_path)
    migrate(conn, migrations=MIGRATIONS[:2])
    conn.execute("INSERT INTO usage_counters VALUES ('ai.requests.x', '2026-12-16', 7, 'now')")
    conn.close()

    db = Storage.open(db_path, backups_dir=tmp_path / "backups")
    try:
        assert (db.migration.from_version, db.schema_version) == (2, LATEST_VERSION)
        assert db.migration.backup is not None
        assert db.get_counter("ai.requests.x", "2026-12-16") == 7
        cid = db.create_conversation("first")
        assert db.list_conversations()[0].id == cid
    finally:
        db.close()


def make_v3_database(db_path: Path) -> None:
    """What every M7 installation has: schema v3 with conversations and messages."""
    db_path.parent.mkdir(exist_ok=True)
    conn = autocommit(db_path)
    migrate(conn, migrations=MIGRATIONS[:3])
    conn.execute("INSERT INTO usage_counters VALUES ('ai.requests.x', '2026-12-18', 4, 'now')")
    conn.execute("INSERT INTO conversations VALUES (1, 'Trip plans', 'now', 'now')")
    conn.executemany(
        "INSERT INTO chat_messages"
        " (conversation_id, role, content, provider_id, state, created_at, updated_at)"
        " VALUES (1, ?, ?, ?, ?, 'now', 'now')",
        [
            ("user", "Namaste! Kal ka plan kya hai?", None, "complete"),
            ("assistant", "Kal aap Jaipur ja rahe hain.", "groq", "complete"),
            ("nova", "AI is unavailable.", None, "complete"),
        ],
    )
    conn.close()


def test_a_v3_database_gains_audit_consent_and_labels_keeping_its_history(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "data" / "nova.db"
    make_v3_database(db_path)

    db = Storage.open(db_path, backups_dir=tmp_path / "backups")
    try:
        assert (db.migration.from_version, db.schema_version) == (3, 4)
        assert db.migration.backup is not None  # the v3 file was copied first
        assert db.get_counter("ai.requests.x", "2026-12-18") == 4
        messages = db.chat_messages(1)
        assert [m.content for m in messages] == [
            "Namaste! Kal ka plan kya hai?",
            "Kal aap Jaipur ja rahe hain.",
            "AI is unavailable.",
        ]
        assert [m.provider_id for m in messages] == [None, "groq", None]
    finally:
        db.close()

    conn = autocommit(db_path)
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"audit_log", "consent_grants", "models"} <= tables
        rows = conn.execute("SELECT ai_kind, model FROM chat_messages ORDER BY id").fetchall()
        assert rows == [(None, None)] * 3  # old rows are not guessed at
        # The backup is a real v3 database.
        backup = sqlite3.connect(next((tmp_path / "backups").iterdir()))
        assert backup.execute("PRAGMA user_version").fetchone()[0] == 3
        backup.close()
    finally:
        conn.close()


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE chat_messages SET ai_kind = 'remote'",
        "INSERT INTO audit_log (at, correlation_id, actor, action, target, decision, outcome,"
        " chain, prev_mac, row_mac) VALUES ('t', 'c', 'a', 'x', 'y', 'd', 'o', 'none', '', '')",
        "INSERT INTO consent_grants (grant_id, permission, scope, requester, duration,"
        " granted_at, epoch, signature) VALUES ('g', 'screen', 's', 'r', 'once', 't', 1, 'x')",
        "INSERT INTO consent_grants (grant_id, permission, scope, requester, duration,"
        " granted_at, epoch, signature) VALUES ('g', 'screen', 's', 'r', 'session', 't', 1, 'x')",
        "INSERT INTO audit_log (at) VALUES ('only a time')",
    ],
)
def test_v4_constraints_refuse_invalid_rows(statement: str) -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    conn.execute("INSERT INTO conversations VALUES (1, 't', 'now', 'now')")
    conn.execute(
        "INSERT INTO chat_messages (conversation_id, role, content, state, created_at,"
        " updated_at) VALUES (1, 'user', 'hi', 'complete', 'now', 'now')"
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(statement)


def test_v4_accepts_its_own_valid_rows() -> None:
    conn = sqlite3.connect(":memory:", isolation_level=None)
    migrate(conn)
    conn.execute(
        "INSERT INTO audit_log (at, correlation_id, actor, action, target, decision, outcome,"
        " chain, prev_mac, row_mac) VALUES ('t', 'c', 'user', 'x', 'y', 'd', 'o', 'keyed',"
        " '', 'ab')"
    )
    conn.execute(
        "INSERT INTO consent_grants (grant_id, permission, scope, requester, duration,"
        " granted_at, epoch, signature) VALUES ('g', 'screen', 's', 'r', 'until_revoked',"
        " 't', 1, 'x')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # grant ids are unique
        conn.execute(
            "INSERT INTO consent_grants (grant_id, permission, scope, requester, duration,"
            " granted_at, epoch, signature) VALUES ('g', 'screen', 's', 'r', 'until_date',"
            " 't', 1, 'x')"
        )
