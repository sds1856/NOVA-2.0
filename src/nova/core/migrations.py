"""Versioned database schema migrations.

The schema version lives in SQLite's built-in ``PRAGMA user_version``. Migrations are
append-only: a released migration is never edited; later milestones add new ones
(usage counters in M5, chat history in M7, memory in a later phase).
"""

from __future__ import annotations

import sqlite3
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from nova.core.errors import SchemaTooNewError, StorageError


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    description: str
    statements: tuple[str, ...]
    after: Callable[[sqlite3.Connection], None] | None = None


def _v1_seed(conn: sqlite3.Connection) -> None:
    # A random local identifier for this installation. It is never sent anywhere.
    conn.executemany(
        "INSERT INTO app_meta (key, value) VALUES (?, ?)",
        [("install_id", str(uuid.uuid4())), ("created_at", utc_now())],
    )


MIGRATIONS: tuple[Migration, ...] = (
    Migration(
        1,
        "initial schema: app_meta, settings, secret_index",
        (
            "CREATE TABLE app_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT",
            "CREATE TABLE settings ("
            " key TEXT PRIMARY KEY, value_json TEXT NOT NULL, updated_at TEXT NOT NULL"
            ") STRICT",
            # Names of secrets stored in Credential Manager. Never the values.
            "CREATE TABLE secret_index ("
            " secret_id TEXT PRIMARY KEY, created_at TEXT NOT NULL, updated_at TEXT NOT NULL"
            ") STRICT",
        ),
        _v1_seed,
    ),
    Migration(
        2,
        "usage counters (e.g. AI requests per provider per day)",
        (
            # Counts only: a counter name, a period such as a date, and a number. Never
            # message text or anything the user wrote.
            "CREATE TABLE usage_counters ("
            " counter TEXT NOT NULL, period TEXT NOT NULL, count INTEGER NOT NULL,"
            " updated_at TEXT NOT NULL, PRIMARY KEY (counter, period)"
            ") STRICT",
        ),
    ),
    Migration(
        3,
        "chat history: conversations and their messages",
        (
            # The user's conversations, on this PC only. Kept until the user deletes them
            # (or for [history] keep_days). Never API keys: messages containing a saved
            # key are refused before they are stored.
            "CREATE TABLE conversations ("
            " id INTEGER PRIMARY KEY, title TEXT NOT NULL,"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL"
            ") STRICT",
            "CREATE TABLE chat_messages ("
            " id INTEGER PRIMARY KEY,"
            " conversation_id INTEGER NOT NULL REFERENCES conversations (id) ON DELETE CASCADE,"
            " role TEXT NOT NULL CHECK (role IN ('user', 'assistant', 'nova')),"
            " content TEXT NOT NULL,"
            " provider_id TEXT,"
            " state TEXT NOT NULL"
            "  CHECK (state IN ('complete', 'streaming', 'stopped', 'interrupted', 'failed')),"
            " created_at TEXT NOT NULL, updated_at TEXT NOT NULL"
            ") STRICT",
            "CREATE INDEX chat_messages_by_conversation ON chat_messages (conversation_id, id)",
            "CREATE INDEX conversations_by_update ON conversations (updated_at)",
        ),
    ),
)

LATEST_VERSION = MIGRATIONS[-1].version


@dataclass(frozen=True, slots=True)
class MigrationResult:
    from_version: int
    to_version: int
    backup: Path | None = None

    @property
    def migrated(self) -> bool:
        return self.to_version != self.from_version


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("PRAGMA user_version").fetchone()
    return int(row[0])


def migrate(
    conn: sqlite3.Connection,
    *,
    backup: Callable[[int], Path] | None = None,
    migrations: Sequence[Migration] = MIGRATIONS,
) -> MigrationResult:
    """Bring the schema up to date. ``conn`` must be in autocommit mode (isolation_level=None).

    * Database newer than this NOVA: refused (SchemaTooNewError); nothing is modified.
    * Existing data and pending migrations: ``backup(current_version)`` runs first.
    * Each migration runs in its own transaction; a failure rolls it back completely.
    """
    latest = migrations[-1].version if migrations else 0
    start = current_version(conn)
    if start > latest:
        raise SchemaTooNewError(
            "This database was created by a newer version of NOVA and will not be modified",
            detail=f"database schema v{start}, this NOVA supports up to v{latest}",
        )
    pending = [m for m in migrations if m.version > start]
    if not pending:
        return MigrationResult(start, start)

    backup_path = backup(start) if backup is not None and start > 0 else None
    version = start
    for migration in pending:
        try:
            conn.execute("BEGIN IMMEDIATE")
            for statement in migration.statements:
                conn.execute(statement)
            if migration.after is not None:
                migration.after(conn)
            conn.execute(f"PRAGMA user_version = {int(migration.version)}")
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise StorageError(
                f"Database upgrade to schema v{migration.version} failed; it was rolled back",
                detail=f"{type(exc).__name__}: {exc}",
            ) from exc
        version = migration.version
    return MigrationResult(start, version, backup_path)
