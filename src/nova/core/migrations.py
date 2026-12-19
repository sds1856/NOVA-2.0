"""Versioned database schema migrations.

The schema version lives in SQLite's built-in ``PRAGMA user_version``. Migrations are
append-only: a released migration is never edited; later milestones add new ones
(usage counters in M5, chat history in M7, audit and consent in M8, memory in M12).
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
    Migration(
        4,
        "M8: audit log, consent grants, models, AI kind and model on chat messages",
        (
            # Append-only activity record (ADR-0010 F2). Never message text, secrets or
            # OCR text: targets are short, redacted descriptions. Each row's MAC covers the
            # previous row's MAC and this row's fields: keyed (HMAC, audit.chain.v1) when
            # Credential Manager is available, otherwise an unkeyed SHA-256 chain, marked.
            "CREATE TABLE audit_log ("
            " id INTEGER PRIMARY KEY,"
            " at TEXT NOT NULL, correlation_id TEXT NOT NULL,"
            " actor TEXT NOT NULL, action TEXT NOT NULL, target TEXT NOT NULL,"
            " decision TEXT NOT NULL, outcome TEXT NOT NULL,"
            " chain TEXT NOT NULL CHECK (chain IN ('keyed', 'unkeyed')),"
            " prev_mac TEXT NOT NULL, row_mac TEXT NOT NULL"
            ") STRICT",
            "CREATE INDEX audit_log_by_time ON audit_log (at)",
            # Only grants meant to outlive the session ('until_revoked', 'until_date').
            # Each row is signed (consent.grant.v1) together with the grant epoch kept in
            # Credential Manager; a row without a valid signature is ignored. "Once" and
            # "this session" grants are never written here. Revoked grants are deleted.
            "CREATE TABLE consent_grants ("
            " id INTEGER PRIMARY KEY,"
            " grant_id TEXT NOT NULL UNIQUE,"
            " permission TEXT NOT NULL, scope TEXT NOT NULL, requester TEXT NOT NULL,"
            " duration TEXT NOT NULL CHECK (duration IN ('until_revoked', 'until_date')),"
            " expires_at TEXT, granted_at TEXT NOT NULL,"
            " epoch INTEGER NOT NULL, signature TEXT NOT NULL"
            ") STRICT",
            # Installed model and binary files (ADR-0014). Measured benchmark numbers only.
            "CREATE TABLE models ("
            " id TEXT PRIMARY KEY, kind TEXT NOT NULL, file TEXT NOT NULL,"
            " sha256 TEXT NOT NULL, installed_at TEXT, benchmark TEXT"
            ") STRICT",
            # Who wrote a reply (ADR-0013 labels). NULL for rows written before v4 and for
            # NOVA's own messages.
            "ALTER TABLE chat_messages ADD COLUMN ai_kind TEXT"
            " CHECK (ai_kind IS NULL OR ai_kind IN ('local', 'cloud'))",
            "ALTER TABLE chat_messages ADD COLUMN model TEXT",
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
