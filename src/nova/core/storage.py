"""Local SQLite storage: one database file, ``nova.db``, in the NOVA data folder.

* Connection settings: WAL journal, foreign keys on, 5 s busy timeout, synchronous=NORMAL.
* Parameterized queries only.
* A damaged file is renamed (``nova.db.corrupt-<timestamp>``, never deleted) and a fresh
  database is created. A database from a newer NOVA is refused, never modified.
* Defence in depth: values that contain a registered secret or a key-shaped token are
  refused, so secrets can never end up in the database.
"""

from __future__ import annotations

import contextlib
import json
import logging
import re
import sqlite3
import threading
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from nova.core.errors import StorageCorruptError, StorageError
from nova.core.migrations import MigrationResult, current_version, migrate, utc_now
from nova.core.redaction import REDACTOR, Redactor

logger = logging.getLogger("nova.core.storage")

DEFAULT_BUSY_TIMEOUT_MS = 5000
_CORRUPT_CODES = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


def _timestamp() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")


def _is_corruption(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in _CORRUPT_CODES


def _configure(conn: sqlite3.Connection, busy_timeout_ms: int) -> None:
    conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")


def _connect(path: Path | str, busy_timeout_ms: int) -> sqlite3.Connection:
    conn = sqlite3.connect(
        path,
        timeout=busy_timeout_ms / 1000,
        isolation_level=None,  # autocommit; transactions are explicit
        check_same_thread=False,  # access is serialized by Storage's lock
    )
    try:
        _configure(conn, busy_timeout_ms)
        result = conn.execute("PRAGMA quick_check").fetchone()[0]
        if result != "ok":
            raise StorageCorruptError("The database file is damaged", detail=str(result))
    except BaseException:
        conn.close()
        raise
    return conn


MAX_BACKUP_NAME_ATTEMPTS = 1000


def _backup_index(name: str, stamp: str) -> int:
    """0 for ``nova-<stamp>-v..``, N for ``nova-<stamp>.NNN-v..``."""
    rest = name[len(f"nova-{stamp}") :]
    head = rest.split("-v", 1)[0]
    return int(head[1:]) if head[1:].isdigit() else 0


def _claim_backup_path(backups_dir: Path, version: int) -> Path:
    """Create a new, empty backup file whose name no other file has, and return it.

    The name is ``nova-<UTC timestamp>-v<version>.db``. Two backups within one clock tick
    (Windows' clock advances in steps of milliseconds) would get the same name, so the
    file is created with exclusive creation (``O_CREAT | O_EXCL``): an existing file is
    never opened, let alone overwritten, and no other thread or process can claim the
    same name. If the name is taken, ``.001``, ``.002``, ... is added to the timestamp,
    always above the highest one already used for it (pruning may have freed a lower
    name). Those names sort after the plain one, so pruning (oldest name first) still
    removes the oldest backups first.
    """
    stamp = _timestamp()
    used = [_backup_index(p.name, stamp) for p in backups_dir.glob(f"nova-{stamp}*-v*.db")]
    first = max(used, default=-1) + 1
    for attempt in range(first, MAX_BACKUP_NAME_ATTEMPTS):
        tag = stamp if attempt == 0 else f"{stamp}.{attempt:03d}"
        target = backups_dir / f"nova-{tag}-v{version}.db"
        try:
            with target.open("xb"):
                pass
        except FileExistsError:
            continue
        return target
    raise FileExistsError(f"No free backup file name for {stamp} in {backups_dir}")


def backup_database(conn: sqlite3.Connection, backups_dir: Path, version: int, keep: int) -> Path:
    """Copy the live database with SQLite's backup API; keep only the newest ``keep``."""
    backups_dir.mkdir(parents=True, exist_ok=True)
    target = _claim_backup_path(backups_dir, version)
    dest = sqlite3.connect(target)  # an empty file is a valid empty database
    try:
        conn.backup(dest)
    finally:
        dest.close()
    existing = sorted(backups_dir.glob("nova-*-v*.db"))
    for old in existing[: max(0, len(existing) - keep)]:
        old.unlink(missing_ok=True)
    logger.info("Database backed up to %s", target)
    return target


class Storage:
    def __init__(
        self,
        conn: sqlite3.Connection,
        path: Path | None,
        *,
        migration: MigrationResult,
        recovered_from: Path | None = None,
        redactor: Redactor = REDACTOR,
    ) -> None:
        self._conn = conn
        self._path = path
        self._lock = threading.RLock()
        self._closed = False
        self._redactor = redactor
        self.migration = migration
        self.recovered_from = recovered_from

    # ------------------------------------------------------------ opening

    @classmethod
    def open(
        cls,
        path: Path,
        *,
        backups_dir: Path,
        backup_before_migration: bool = True,
        backups_to_keep: int = 3,
        busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS,
        redactor: Redactor = REDACTOR,
    ) -> Storage:
        """Open (creating or upgrading) the database. Raises StorageError on failure."""
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise StorageError(
                f"Cannot create the data folder {path.parent}", detail=type(exc).__name__
            ) from exc

        recovered: Path | None = None
        try:
            try:
                conn = _connect(path, busy_timeout_ms)
            except StorageCorruptError:
                recovered = cls._quarantine(path)
                conn = _connect(path, busy_timeout_ms)
            except sqlite3.DatabaseError as exc:
                if not _is_corruption(exc):
                    raise
                recovered = cls._quarantine(path)
                conn = _connect(path, busy_timeout_ms)
        except sqlite3.Error as exc:
            raise StorageError(
                f"Cannot open the database {path}", detail=f"{type(exc).__name__}: {exc}"
            ) from exc

        def make_backup(version: int) -> Path:
            return backup_database(conn, backups_dir, version, backups_to_keep)

        try:
            result = migrate(conn, backup=make_backup if backup_before_migration else None)
        except BaseException:
            conn.close()
            raise
        if result.migrated:
            logger.info("Database schema v%d -> v%d", result.from_version, result.to_version)
        return cls(conn, path, migration=result, recovered_from=recovered, redactor=redactor)

    @classmethod
    def in_memory(cls, *, redactor: Redactor = REDACTOR) -> Storage:
        """A temporary database: used in degraded mode; nothing survives a restart."""
        conn = _connect(":memory:", DEFAULT_BUSY_TIMEOUT_MS)
        return cls(conn, None, migration=migrate(conn), redactor=redactor)

    @staticmethod
    def _quarantine(path: Path) -> Path:
        """Rename a damaged database (and its WAL/SHM files). Never deletes anything."""
        suffix = f".corrupt-{_timestamp()}"
        target = path.with_name(path.name + suffix)
        try:
            path.rename(target)
            for extra in ("-wal", "-shm"):
                side = path.with_name(path.name + extra)
                if side.exists():
                    side.rename(side.with_name(side.name + suffix))
        except OSError as exc:
            raise StorageError(
                f"The database {path} is damaged and could not be moved aside",
                detail=type(exc).__name__,
            ) from exc
        logger.error("Database was damaged; moved to %s and starting fresh", target)
        return target

    # ------------------------------------------------------------ basics

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def is_in_memory(self) -> bool:
        return self._path is None

    @property
    def schema_version(self) -> int:
        with self._reading() as conn:
            return current_version(conn)

    def integrity_check(self) -> str:
        with self._reading() as conn:
            return str(conn.execute("PRAGMA integrity_check").fetchone()[0])

    def close(self, timeout: float | None = None) -> bool:
        """Close the database (committed data is already on disk).

        With ``timeout``, give up after that many seconds if another thread is still using
        the database (for example a stuck worker thread at forced exit) and return False.
        Every write is its own committed transaction, so nothing committed is lost.
        """
        if not self._lock.acquire(timeout=-1 if timeout is None else max(timeout, 0.0)):
            logger.error("Database still in use by another thread; it was not closed cleanly")
            return False
        try:
            self._conn.close()
            self._closed = True
        finally:
            self._lock.release()
        return True

    @contextlib.contextmanager
    def _transaction(self) -> Generator[sqlite3.Connection]:
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
                yield self._conn
                self._conn.execute("COMMIT")
            except sqlite3.Error as exc:
                self._rollback_if_open()
                raise self._storage_error("write", exc) from exc
            except BaseException:
                self._rollback_if_open()
                raise

    @contextlib.contextmanager
    def _reading(self) -> Generator[sqlite3.Connection]:
        """A read under the lock; an SQLite failure becomes a StorageError (cause kept)."""
        with self._lock:
            try:
                yield self._conn
            except sqlite3.Error as exc:
                raise self._storage_error("read", exc) from exc

    def _rollback_if_open(self) -> None:
        # A closed connection has no transaction to undo, and even asking it
        # (in_transaction) raises sqlite3.ProgrammingError, which would escape
        # untranslated in place of the original error.
        if not self._closed and self._conn.in_transaction:
            self._conn.execute("ROLLBACK")

    def _storage_error(self, action: str, exc: sqlite3.Error) -> StorageError:
        message = "Database is closed" if self._closed else f"Database {action} failed"
        return StorageError(message, detail=type(exc).__name__)

    def _query_one(self, sql: str, params: tuple[Any, ...]) -> tuple[Any, ...] | None:
        with self._reading() as conn:
            row: tuple[Any, ...] | None = conn.execute(sql, params).fetchone()
            return row

    # ------------------------------------------------------------ settings

    def set_setting(self, key: str, value: object) -> None:
        try:
            text = json.dumps(value, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise StorageError(
                f"Setting '{key}' is not a plain JSON value", detail=type(exc).__name__
            ) from None
        if self._redactor.contains_secret(text) or self._redactor.contains_secret(key):
            raise StorageError(
                f"Refusing to store setting '{key}': it contains a secret",
                detail="secrets belong in Windows Credential Manager",
            )
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, "
                "updated_at = excluded.updated_at",
                (key, text, utc_now()),
            )

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self._query_one("SELECT value_json FROM settings WHERE key = ?", (key,))
        return default if row is None else json.loads(row[0])

    def delete_setting(self, key: str) -> bool:
        with self._transaction() as conn:
            return conn.execute("DELETE FROM settings WHERE key = ?", (key,)).rowcount > 0

    def list_setting_keys(self, prefix: str = "") -> list[str]:
        """Setting keys that start with ``prefix`` exactly (no LIKE wildcards), sorted."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT key FROM settings WHERE substr(key, 1, ?) = ? ORDER BY key",
                (len(prefix), prefix),
            ).fetchall()
        return [str(r[0]) for r in rows]

    def get_meta(self, key: str) -> str | None:
        row = self._query_one("SELECT value FROM app_meta WHERE key = ?", (key,))
        return None if row is None else str(row[0])

    # ------------------------------------------------------------ secret index (names only)

    def record_secret(self, secret_id: str) -> None:
        now = utc_now()
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO secret_index (secret_id, created_at, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(secret_id) DO UPDATE SET updated_at = excluded.updated_at",
                (secret_id, now, now),
            )

    def remove_secret(self, secret_id: str) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM secret_index WHERE secret_id = ?", (secret_id,))

    def list_secrets(self) -> list[str]:
        with self._reading() as conn:
            rows = conn.execute("SELECT secret_id FROM secret_index ORDER BY secret_id").fetchall()
        return [str(r[0]) for r in rows]

    # ------------------------------------------------------------ usage counters (counts only)

    def increment_counter(
        self, counter: str, period: str, by: int = 1, *, updated_at: str | None = None
    ) -> int:
        """Add ``by`` to ``counter`` for ``period`` (e.g. a date) and return the new count.

        ``updated_at`` (an ISO timestamp with a time zone; default: now) is what
        :meth:`prune_counters` compares with, so a caller with its own clock passes the
        time from that clock and both sides agree."""
        _check_counter_name(counter, period)
        stamp = utc_now() if updated_at is None else _utc_stamp(updated_at)
        with self._transaction() as conn:
            row = conn.execute(
                "INSERT INTO usage_counters (counter, period, count, updated_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(counter, period) DO UPDATE SET "
                "count = count + excluded.count, updated_at = excluded.updated_at "
                "RETURNING count",
                (counter, period, by, stamp),
            ).fetchone()
        return int(row[0])

    def get_counter(self, counter: str, period: str) -> int:
        row = self._query_one(
            "SELECT count FROM usage_counters WHERE counter = ? AND period = ?", (counter, period)
        )
        return 0 if row is None else int(row[0])

    def prune_counters(self, older_than: str) -> int:
        """Delete counters last updated before ``older_than`` (an ISO UTC timestamp)."""
        with self._transaction() as conn:
            return conn.execute(
                "DELETE FROM usage_counters WHERE updated_at < ?", (older_than,)
            ).rowcount

    # ------------------------------------------------------------ chat history (M7)

    def create_conversation(self, title: str) -> int:
        now = utc_now()
        with self._transaction() as conn:
            row = conn.execute(
                "INSERT INTO conversations (title, created_at, updated_at) VALUES (?, ?, ?) "
                "RETURNING id",
                (_title(title), now, now),
            ).fetchone()
        return int(row[0])

    def rename_conversation(self, conversation_id: int, title: str) -> bool:
        with self._transaction() as conn:
            return (
                conn.execute(
                    "UPDATE conversations SET title = ? WHERE id = ?",
                    (_title(title), conversation_id),
                ).rowcount
                > 0
            )

    def list_conversations(self, limit: int = 200) -> list[ConversationRecord]:
        """Newest first (by the time of the last message)."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at,"
                " (SELECT count(*) FROM chat_messages m WHERE m.conversation_id = c.id)"
                " FROM conversations c ORDER BY c.updated_at DESC, c.id DESC LIMIT ?",
                (max(int(limit), 1),),
            ).fetchall()
        return [
            ConversationRecord(int(r[0]), str(r[1]), str(r[2]), str(r[3]), int(r[4])) for r in rows
        ]

    def get_conversation(self, conversation_id: int) -> ConversationRecord | None:
        with self._reading() as conn:
            r = conn.execute(
                "SELECT c.id, c.title, c.created_at, c.updated_at,"
                " (SELECT count(*) FROM chat_messages m WHERE m.conversation_id = c.id)"
                " FROM conversations c WHERE c.id = ?",
                (conversation_id,),
            ).fetchone()
        return (
            None
            if r is None
            else ConversationRecord(int(r[0]), str(r[1]), str(r[2]), str(r[3]), int(r[4]))
        )

    def add_chat_message(
        self,
        conversation_id: int,
        role: str,
        content: str,
        *,
        provider_id: str | None = None,
        state: str = "complete",
    ) -> int:
        _check_message(role, state, content)
        self._refuse_secrets(content)
        now = utc_now()
        with self._transaction() as conn:
            row = conn.execute(
                "INSERT INTO chat_messages (conversation_id, role, content, provider_id, state,"
                " created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id",
                (conversation_id, role, content, provider_id, state, now, now),
            ).fetchone()
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
            )
        return int(row[0])

    def update_chat_message(
        self,
        message_id: int,
        *,
        content: str | None = None,
        state: str | None = None,
        provider_id: str | None = None,
    ) -> bool:
        if state is not None and state not in MESSAGE_STATES:
            raise StorageError(f"Invalid message state {state[:20]!r}")
        if content is not None and len(content) > MAX_MESSAGE_CHARS:
            raise StorageError("The message is too long to save")
        if content is not None:
            self._refuse_secrets(content)
        with self._transaction() as conn:
            return (
                conn.execute(
                    "UPDATE chat_messages SET content = coalesce(?, content),"
                    " state = coalesce(?, state), provider_id = coalesce(?, provider_id),"
                    " updated_at = ? WHERE id = ?",
                    (content, state, provider_id, utc_now(), message_id),
                ).rowcount
                > 0
            )

    def _refuse_secrets(self, content: str) -> None:
        if self._redactor.contains_secret(content):
            raise StorageError(
                "Refusing to store a chat message that contains a saved secret",
                detail="API keys belong in Windows Credential Manager only",
            )

    def chat_messages(self, conversation_id: int) -> list[MessageRecord]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT id, conversation_id, role, content, provider_id, state, created_at"
                " FROM chat_messages WHERE conversation_id = ? ORDER BY id",
                (conversation_id,),
            ).fetchall()
        return [
            MessageRecord(
                int(r[0]),
                int(r[1]),
                str(r[2]),
                str(r[3]),
                None if r[4] is None else str(r[4]),
                str(r[5]),
                str(r[6]),
            )
            for r in rows
        ]

    def delete_chat_message(self, message_id: int) -> bool:
        with self._transaction() as conn:
            return (
                conn.execute("DELETE FROM chat_messages WHERE id = ?", (message_id,)).rowcount > 0
            )

    def delete_conversation(self, conversation_id: int) -> bool:
        with self._transaction() as conn:
            conn.execute("DELETE FROM chat_messages WHERE conversation_id = ?", (conversation_id,))
            return (
                conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,)).rowcount
                > 0
            )

    def delete_all_conversations(self) -> int:
        with self._transaction() as conn:
            conn.execute("DELETE FROM chat_messages")
            return conn.execute("DELETE FROM conversations").rowcount

    def prune_conversations(self, older_than: str) -> int:
        """Delete conversations whose last message is older than ``older_than`` (ISO UTC)."""
        with self._transaction() as conn:
            conn.execute(
                "DELETE FROM chat_messages WHERE conversation_id IN"
                " (SELECT id FROM conversations WHERE updated_at < ?)",
                (older_than,),
            )
            return conn.execute(
                "DELETE FROM conversations WHERE updated_at < ?", (older_than,)
            ).rowcount

    def recover_unfinished_messages(self) -> int:
        """Replies that were still streaming when NOVA stopped become 'interrupted'."""
        with self._transaction() as conn:
            return conn.execute(
                "UPDATE chat_messages SET state = 'interrupted', updated_at = ?"
                " WHERE state = 'streaming'",
                (utc_now(),),
            ).rowcount

    # ------------------------------------------------------------ audit log (M8)

    def append_audit(
        self,
        fields: AuditFields,
        chain: str,
        mac: Callable[[int, str, str | None], str],
        *,
        delete_before_id: int | None = None,
    ) -> AuditRow:
        """Append one audit row, chained to the newest row, in a single transaction.

        ``mac(new_id, prev_mac, prev_chain)`` computes the new row's MAC (``prev_chain``
        is None for the first row). If it raises (for example signing is unavailable)
        nothing is written. ``delete_before_id`` removes older
        rows in the same transaction (retention), so the pruning record and the deletion
        are never separated.
        """
        for text in fields:
            if self._redactor.contains_secret(text):
                raise StorageError(
                    "Refusing to store an audit entry that contains a secret",
                    detail="audit entries hold names and decisions, never keys",
                )
        with self._transaction() as conn:
            last = conn.execute(
                "SELECT id, row_mac, chain FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
            new_id = 1 if last is None else int(last[0]) + 1
            prev_mac = "" if last is None else str(last[1])
            row_mac = mac(new_id, prev_mac, None if last is None else str(last[2]))
            if delete_before_id is not None:
                conn.execute("DELETE FROM audit_log WHERE id < ?", (delete_before_id,))
            conn.execute(
                "INSERT INTO audit_log (id, at, correlation_id, actor, action, target,"
                " decision, outcome, chain, prev_mac, row_mac)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (new_id, *fields, chain, prev_mac, row_mac),
            )
        return AuditRow(new_id, *fields, chain, prev_mac, row_mac)

    def audit_rows(self, after_id: int = 0, limit: int = 1000) -> list[AuditRow]:
        """Audit rows with ``id > after_id``, oldest first."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT id, at, correlation_id, actor, action, target, decision, outcome,"
                " chain, prev_mac, row_mac FROM audit_log WHERE id > ? ORDER BY id LIMIT ?",
                (after_id, limit),
            ).fetchall()
        return [AuditRow(int(r[0]), *(str(v) for v in r[1:])) for r in rows]

    def audit_head(self) -> AuditRow | None:
        with self._reading() as conn:
            row = conn.execute(
                "SELECT id, at, correlation_id, actor, action, target, decision, outcome,"
                " chain, prev_mac, row_mac FROM audit_log ORDER BY id DESC LIMIT 1"
            ).fetchone()
        return None if row is None else AuditRow(int(row[0]), *(str(v) for v in row[1:]))

    def first_audit_id_since(self, at: str) -> int | None:
        """The id of the oldest audit row written at or after ``at`` (ISO UTC)."""
        row = self._query_one("SELECT MIN(id) FROM audit_log WHERE at >= ?", (at,))
        return None if row is None or row[0] is None else int(row[0])

    # ------------------------------------------------------------ consent grants (M8)

    def insert_grant(self, row: GrantRow) -> None:
        """Store a signed grant that outlives the session (ADR-0010). Never "once"."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO consent_grants (grant_id, permission, scope, requester,"
                " duration, expires_at, granted_at, epoch, signature)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    row.grant_id, row.permission, row.scope, row.requester, row.duration,
                    row.expires_at, row.granted_at, row.epoch, row.signature,
                ),
            )  # fmt: skip

    def grant_rows(self) -> list[GrantRow]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT grant_id, permission, scope, requester, duration, expires_at,"
                " granted_at, epoch, signature FROM consent_grants ORDER BY id"
            ).fetchall()
        return [
            GrantRow(
                str(r[0]), str(r[1]), str(r[2]), str(r[3]), str(r[4]),
                None if r[5] is None else str(r[5]), str(r[6]), int(r[7]), str(r[8]),
            )
            for r in rows
        ]  # fmt: skip

    def delete_grant(self, grant_id: str) -> bool:
        with self._transaction() as conn:
            return (
                conn.execute("DELETE FROM consent_grants WHERE grant_id = ?", (grant_id,)).rowcount
                > 0
            )

    def delete_all_grants(self) -> int:
        with self._transaction() as conn:
            return conn.execute("DELETE FROM consent_grants").rowcount

    def resign_grants(self, signatures: Mapping[str, tuple[int, str]]) -> None:
        """Set ``(epoch, signature)`` for the given grant ids, in one transaction."""
        with self._transaction() as conn:
            conn.executemany(
                "UPDATE consent_grants SET epoch = ?, signature = ? WHERE grant_id = ?",
                [(epoch, sig, grant_id) for grant_id, (epoch, sig) in signatures.items()],
            )

    # ------------------------------------------------------------------ models (ADR-0014)

    def record_model(self, model_id: str, kind: str, file: str, sha256: str, at: str) -> None:
        """Record an installed, verified file (replacing an earlier record of it)."""
        with self._transaction() as conn:
            conn.execute(
                "INSERT INTO models (id, kind, file, sha256, installed_at) VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(id) DO UPDATE SET kind = excluded.kind, file = excluded.file,"
                " sha256 = excluded.sha256, installed_at = excluded.installed_at",
                (model_id, kind, file, sha256, at),
            )

    def model_rows(self) -> list[ModelRow]:
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT id, kind, file, sha256, installed_at FROM models ORDER BY id"
            ).fetchall()
        return [ModelRow(r[0], r[1], r[2], r[3], r[4]) for r in rows]

    def delete_model(self, model_id: str) -> bool:
        with self._transaction() as conn:
            return conn.execute("DELETE FROM models WHERE id = ?", (model_id,)).rowcount > 0


@dataclass(frozen=True, slots=True)
class ModelRow:
    model_id: str
    kind: str
    file: str
    sha256: str
    installed_at: str | None


@dataclass(frozen=True, slots=True)
class GrantRow:
    grant_id: str
    permission: str
    scope: str
    requester: str
    duration: str
    expires_at: str | None
    granted_at: str
    epoch: int
    signature: str


AuditFields = tuple[str, str, str, str, str, str, str]
"""``(at, correlation_id, actor, action, target, decision, outcome)``."""


@dataclass(frozen=True, slots=True)
class AuditRow:
    id: int
    at: str
    correlation_id: str
    actor: str
    action: str
    target: str
    decision: str
    outcome: str
    chain: str
    prev_mac: str
    row_mac: str


MESSAGE_ROLES = frozenset({"user", "assistant", "nova"})
MESSAGE_STATES = frozenset({"complete", "streaming", "stopped", "interrupted", "failed"})
MAX_MESSAGE_CHARS = 200_000
MAX_TITLE_CHARS = 80


@dataclass(frozen=True, slots=True)
class ConversationRecord:
    id: int
    title: str = field(repr=False)
    created_at: str
    updated_at: str
    message_count: int


@dataclass(frozen=True, slots=True)
class MessageRecord:
    """A stored chat message. ``repr()`` never shows the text."""

    id: int
    conversation_id: int
    role: str
    content: str = field(repr=False)
    provider_id: str | None
    state: str
    created_at: str


def _utc_stamp(value: str) -> str:
    """``value`` (ISO 8601 with a time zone) as the UTC text the counters table stores."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("updated_at must be an ISO 8601 timestamp") from None
    if moment.tzinfo is None:
        raise ValueError("updated_at needs a time zone")
    return moment.astimezone(UTC).isoformat(timespec="seconds")


def _title(text: str) -> str:
    title = " ".join(text.split())
    if len(title) > MAX_TITLE_CHARS:
        title = title[: MAX_TITLE_CHARS - 1].rstrip() + "…"
    return title or "New conversation"


def _check_message(role: str, state: str, content: str) -> None:
    if role not in MESSAGE_ROLES:
        raise StorageError(f"Invalid message role {role[:20]!r}")
    if state not in MESSAGE_STATES:
        raise StorageError(f"Invalid message state {state[:20]!r}")
    if len(content) > MAX_MESSAGE_CHARS:
        raise StorageError("The message is too long to save")


_COUNTER_TEXT = re.compile(r"^[A-Za-z0-9_.:@/+-]{1,128}$")


def _check_counter_name(counter: str, period: str) -> None:
    for value in (counter, period):
        if not _COUNTER_TEXT.fullmatch(value):
            raise StorageError(
                f"Invalid counter name or period {value[:40]!r}",
                detail="use up to 128 letters, digits and . _ : @ / + -",
            )
