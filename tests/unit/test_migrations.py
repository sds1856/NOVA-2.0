from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from nova.core.errors import StorageError
from nova.core.migrations import MIGRATIONS, Migration, current_version, migrate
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
        Migration(2, "broken", ("CREATE TABLE half_done (x INTEGER)", "THIS IS NOT SQL")),
    )
    with pytest.raises(StorageError, match="rolled back"):
        migrate(conn, migrations=broken)
    assert current_version(conn) == 1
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

    upgraded = (*MIGRATIONS, Migration(2, "add table", ("CREATE TABLE extra (x INTEGER)",)))
    result = migrate(conn, backup=backup, migrations=upgraded)
    assert calls == [1]
    assert result.backup is not None
    copy = sqlite3.connect(result.backup)
    assert copy.execute("SELECT value_json FROM settings WHERE key='k'").fetchone()[0] == '"v"'
    assert copy.execute("PRAGMA user_version").fetchone()[0] == 1  # pre-upgrade snapshot
    copy.close()
    conn.close()


def test_backups_are_pruned_to_keep(tmp_path: Path) -> None:
    conn = autocommit()
    migrate(conn)
    made = [backup_database(conn, tmp_path / "b", 1, keep=3) for _ in range(5)]
    remaining = sorted(p.name for p in (tmp_path / "b").iterdir())
    assert remaining == sorted(p.name for p in made[-3:])


def test_storage_open_backs_up_before_upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "data" / "nova.db"
    Storage.open(db_path, backups_dir=tmp_path / "backups").close()
    import nova.core.storage as storage_module

    upgraded = (*MIGRATIONS, Migration(2, "add table", ("CREATE TABLE extra (x INTEGER)",)))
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

    upgraded = (*MIGRATIONS, Migration(2, "add table", ("CREATE TABLE extra (x INTEGER)",)))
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
