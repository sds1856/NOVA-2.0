"""The Audit Log (F2, ADR-0010): keyed chain, anchor, degraded mode, retention, export.

Plan tests S6 (audit failure blocks use, at the audit layer), S7 (edits, deletions,
reordering, anchor), S10 (the key is never in the database). The fake Credential
Manager is the in-memory keyring behind the real KeyringSecretStore.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from nova.core.audit import (
    AuditLog,
    AuditState,
    AuditWriteError,
    ChainMode,
)
from nova.core.redaction import Redactor
from nova.core.secret_store import (
    SERVICE_PREFIX,
    KeyringSecretStore,
    UnavailableSecretStore,
    open_secret_store,
)
from nova.core.storage import Storage
from tests.fakes import MemoryKeyring

KNOWN_KEY_HEX = "9e" * 32
KEY_SERVICE = (f"{SERVICE_PREFIX}/nova/integrity-key", "nova")


class Clock:
    def __init__(self, start: datetime) -> None:
        self.now = start

    def __call__(self) -> str:
        value = self.now.isoformat(timespec="seconds")
        self.now += timedelta(minutes=1)
        return value


@pytest.fixture
def backend() -> MemoryKeyring:
    keyring = MemoryKeyring()
    keyring.data[KEY_SERVICE] = KNOWN_KEY_HEX
    return keyring


@pytest.fixture
def signer(backend: MemoryKeyring) -> KeyringSecretStore:
    store = open_secret_store(backend_factory=lambda: backend, approve=lambda _b: True)
    assert isinstance(store, KeyringSecretStore)
    return store


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "data" / "nova.db"


@pytest.fixture
def storage(db_path: Path, tmp_path: Path) -> Iterator[Storage]:
    db_path.parent.mkdir()
    db = Storage.open(db_path, backups_dir=tmp_path / "backups")
    yield db
    db.close()


@pytest.fixture
def clock() -> Clock:
    return Clock(datetime(2026, 12, 19, 9, 0, tzinfo=UTC))


@pytest.fixture
def log(storage: Storage, signer: KeyringSecretStore, clock: Clock) -> AuditLog:
    return AuditLog(storage, signer, clock=clock)


def record(log: AuditLog, n: int = 1, *, action: str = "consent.request") -> None:
    for i in range(n):
        log.record(
            actor="user",
            action=action,
            target=f"filesystem.read C:/Users/me/Docs {i}",
            decision="granted",
            outcome="used",
        )


def raw(db_path: Path, sql: str, params: tuple[object, ...] = ()) -> None:
    conn = sqlite3.connect(db_path, isolation_level=None)
    try:
        conn.execute(sql, params)
    finally:
        conn.close()


# ------------------------------------------------------------------ writing


def test_empty_log_verifies_as_empty(log: AuditLog) -> None:
    result = log.check_chain()
    assert result.state is AuditState.EMPTY
    assert result.ok


def test_keyed_entries_verify_and_anchor_the_head(
    log: AuditLog, backend: MemoryKeyring, storage: Storage
) -> None:
    record(log, 3)
    result = log.check_chain()
    assert (result.state, result.checked, result.mode) == (AuditState.OK, 3, "keyed")
    install_id = storage.get_meta("install_id")
    anchor = backend.data[(f"{SERVICE_PREFIX}/nova/marker/audit.head@{install_id}", "nova")]
    assert anchor.startswith("3:")
    assert log.mode is ChainMode.KEYED


def test_unkeyed_chain_without_credential_manager(storage: Storage, clock: Clock) -> None:
    log = AuditLog(storage, UnavailableSecretStore("not on this OS"), clock=clock)
    record(log, 3)
    result = log.check_chain()
    assert (result.state, result.mode) == (AuditState.OK, "unkeyed")
    assert "unkeyed" in result.summary()
    assert [e.chain for e in log.entries()] == ["unkeyed"] * 3


def test_entry_fields_are_stored_as_given(log: AuditLog) -> None:
    entry = log.record(
        actor="brain",
        action="consent.request",
        target="network.host huggingface.co",
        decision="denied",
        outcome="not_used",
        correlation_id="corr-1",
    )
    assert entry.id == 1
    stored = next(log.entries())
    assert (stored.actor, stored.action, stored.decision, stored.outcome) == (
        "brain",
        "consent.request",
        "denied",
        "not_used",
    )
    assert stored.correlation_id == "corr-1"


@pytest.mark.parametrize(
    ("field", "value"),
    [("actor", "admin"), ("action", "Bad Action"), ("decision", ""), ("outcome", "x" * 65)],
)
def test_invalid_fields_are_refused(log: AuditLog, field: str, value: str) -> None:
    fields = {
        "actor": "user",
        "action": "consent.request",
        "target": "t",
        "decision": "granted",
        "outcome": "used",
    }
    fields[field] = value
    with pytest.raises(ValueError, match="invalid audit"):
        log.record(**fields)


def test_targets_are_redacted_and_shortened(storage: Storage, signer: KeyringSecretStore) -> None:
    redactor = Redactor()
    redactor.register("gsk_live_secret_value_1234567890", "ai/groq")
    log = AuditLog(storage, signer, redactor=redactor)
    log.record(
        actor="system",
        action="key.check",
        target="key gsk_live_secret_value_1234567890 " + "x" * 400,
        decision="n-a",
        outcome="done",
    )
    target = next(log.entries()).target
    assert "gsk_live_secret_value_1234567890" not in target
    assert len(target) <= 200


# ------------------------------------------------------------------ S6: failures


def test_a_database_failure_is_an_audit_write_error(log: AuditLog, storage: Storage) -> None:
    storage.close()
    with pytest.raises(AuditWriteError, match="action was not taken"):
        record(log)


def test_a_signing_failure_writes_nothing(log: AuditLog, backend: MemoryKeyring) -> None:
    record(log, 1)
    backend.fail_with = RuntimeError("Credential Manager is not responding")
    with pytest.raises(AuditWriteError):
        record(log)
    backend.fail_with = None
    assert [e.id for e in log.entries()] == [1]
    assert log.check_chain().state is AuditState.OK


def test_a_locked_database_is_an_audit_write_error(log: AuditLog, db_path: Path) -> None:
    record(log, 1)
    blocker = sqlite3.connect(db_path, isolation_level=None, timeout=0)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        log_fast = log
        with pytest.raises(AuditWriteError):
            record(log_fast)
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


def test_a_keyed_log_is_never_continued_unkeyed(
    log: AuditLog, storage: Storage, clock: Clock
) -> None:
    record(log, 2)
    degraded = AuditLog(storage, UnavailableSecretStore("Credential Manager gone"), clock=clock)
    with pytest.raises(AuditWriteError, match="Credential Manager"):
        record(degraded)
    assert [e.chain for e in log.entries()] == ["keyed", "keyed"]


# ------------------------------------------------------------------ S7: tampering


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE audit_log SET target = 'something else' WHERE id = 2",
        "UPDATE audit_log SET decision = 'denied' WHERE id = 1",
        "UPDATE audit_log SET at = '2020-01-01T00:00:00+00:00' WHERE id = 3",
        "UPDATE audit_log SET actor = 'system' WHERE id = 4",
        "UPDATE audit_log SET row_mac = 'not hex' WHERE id = 2",
        "UPDATE audit_log SET chain = 'unkeyed' WHERE id = 2",
    ],
)
def test_an_edited_entry_is_detected(log: AuditLog, db_path: Path, sql: str) -> None:
    record(log, 4)
    raw(db_path, sql)
    result = log.check_chain()
    assert result.state is AuditState.TAMPERED
    assert not result.ok
    assert "TAMPERED" in result.summary()


def test_a_deleted_middle_entry_is_detected(log: AuditLog, db_path: Path) -> None:
    record(log, 4)
    raw(db_path, "DELETE FROM audit_log WHERE id = 2")
    result = log.check_chain()
    assert (result.state, result.first_bad_id) == (AuditState.TAMPERED, 3)
    assert "removed or reordered" in result.problem


def test_reordered_entries_are_detected(log: AuditLog, db_path: Path) -> None:
    record(log, 3)
    raw(db_path, "UPDATE audit_log SET id = 10 WHERE id = 1")
    raw(db_path, "UPDATE audit_log SET id = 1 WHERE id = 3")
    raw(db_path, "UPDATE audit_log SET id = 3 WHERE id = 10")
    assert log.check_chain().state is AuditState.TAMPERED


def test_deleted_newest_entries_are_detected_by_the_anchor(log: AuditLog, db_path: Path) -> None:
    record(log, 5)
    raw(db_path, "DELETE FROM audit_log WHERE id >= 4")
    result = log.check_chain()
    assert result.state is AuditState.TAMPERED
    assert "newest entries were removed" in result.problem


def test_all_entries_deleted_is_detected_by_the_anchor(log: AuditLog, db_path: Path) -> None:
    record(log, 2)
    raw(db_path, "DELETE FROM audit_log")
    assert log.check_chain().state is AuditState.TAMPERED


def test_restoring_an_older_copy_is_detected(log: AuditLog, db_path: Path, tmp_path: Path) -> None:
    record(log, 2)
    copy = tmp_path / "older.db"
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA wal_checkpoint(FULL)")
    conn.close()
    shutil.copyfile(db_path, copy)
    record(log, 2)
    old = sqlite3.connect(copy)
    rows = old.execute("SELECT * FROM audit_log").fetchall()
    old.close()
    raw(db_path, "DELETE FROM audit_log")
    for row in rows:
        raw(db_path, "INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    assert log.check_chain().state is AuditState.TAMPERED


def test_deleted_oldest_entries_without_a_retention_record_are_detected(
    log: AuditLog, db_path: Path
) -> None:
    record(log, 4)
    raw(db_path, "DELETE FROM audit_log WHERE id <= 2")
    result = log.check_chain()
    assert result.state is AuditState.TAMPERED
    assert "oldest entries are missing" in result.problem


def test_a_rewritten_unkeyed_chain_is_detected_by_the_anchor(
    log: AuditLog, db_path: Path, storage: Storage, clock: Clock, tmp_path: Path
) -> None:
    """Someone without the key rebuilds the whole log as a valid unkeyed chain."""
    record(log, 3)
    forged_db = Storage.open(tmp_path / "forged.db", backups_dir=tmp_path / "fb")
    try:
        forger = AuditLog(forged_db, UnavailableSecretStore("attacker"), clock=clock)
        record(forger, 3, action="nothing.happened")
        forged = sqlite3.connect(tmp_path / "forged.db")
        rows = forged.execute("SELECT * FROM audit_log").fetchall()
        forged.close()
    finally:
        forged_db.close()
    raw(db_path, "DELETE FROM audit_log")
    for row in rows:
        raw(db_path, "INSERT INTO audit_log VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", row)
    result = log.check_chain()
    assert result.state is AuditState.TAMPERED
    assert "anchor" in result.problem


def test_an_unkeyed_entry_after_keyed_ones_is_tampering(log: AuditLog, db_path: Path) -> None:
    record(log, 2)
    conn = sqlite3.connect(db_path)
    last_mac = conn.execute("SELECT row_mac FROM audit_log WHERE id = 2").fetchone()[0]
    conn.close()
    raw(
        db_path,
        "INSERT INTO audit_log VALUES (3, 't', 'c', 'user', 'x', 'y', 'granted', 'used',"
        " 'unkeyed', ?, 'ab')",
        (last_mac,),
    )
    result = log.check_chain()
    assert result.state is AuditState.TAMPERED
    assert "unkeyed entry follows keyed" in result.problem


def test_keyed_entries_cannot_be_verified_without_the_key(log: AuditLog, storage: Storage) -> None:
    record(log, 2)
    degraded = AuditLog(storage, UnavailableSecretStore("gone"))
    result = degraded.check_chain()
    assert result.state is AuditState.UNVERIFIABLE
    assert not result.ok


def test_a_replaced_key_makes_every_keyed_entry_fail(log: AuditLog, backend: MemoryKeyring) -> None:
    record(log, 2)
    backend.data[KEY_SERVICE] = "00" * 32
    assert log.check_chain().state is AuditState.TAMPERED


# ------------------------------------------------------------------ retention and export


def test_retention_deletes_old_entries_and_stays_verifiable(log: AuditLog, clock: Clock) -> None:
    record(log, 3)  # 09:00-09:02
    clock.now += timedelta(days=200)
    record(log, 2)
    removed = log.prune(180, now=clock.now)
    assert removed == 3
    entries = list(log.entries())
    assert [e.action for e in entries][-1] == "audit.prune"
    assert entries[-1].target == "first_kept=4"
    result = log.check_chain()
    assert result.state is AuditState.OK, result.problem
    assert log.prune(180, now=clock.now) == 0  # nothing more to do


def test_retention_of_everything_keeps_a_verifiable_record(log: AuditLog, clock: Clock) -> None:
    record(log, 3)
    clock.now += timedelta(days=400)
    assert log.prune(180, now=clock.now) == 3
    assert [e.action for e in log.entries()] == ["audit.prune"]
    assert log.check_chain().state is AuditState.OK


def test_keep_days_zero_keeps_everything(log: AuditLog, clock: Clock) -> None:
    record(log, 2)
    assert log.prune(0, now=clock.now + timedelta(days=9999)) == 0
    assert len(list(log.entries())) == 2


def test_deleting_more_than_retention_stated_is_detected(
    log: AuditLog, clock: Clock, db_path: Path
) -> None:
    record(log, 3)
    clock.now += timedelta(days=200)
    record(log, 3)
    log.prune(180, now=clock.now)  # keeps ids 4-6 and the prune entry 7
    raw(db_path, "DELETE FROM audit_log WHERE id = 4")
    assert log.check_chain().state is AuditState.TAMPERED


def test_export_has_a_header_and_no_macs(log: AuditLog) -> None:
    record(log, 2)
    lines = list(log.export_lines())
    header = json.loads(lines[0])
    assert header["format"] == "nova-audit-export-v1"
    assert "2 entries verified" in header["verification"]
    rows = [json.loads(line) for line in lines[1:]]
    assert [r["id"] for r in rows] == [1, 2]
    for row in rows:
        assert "row_mac" not in row
        assert "prev_mac" not in row


# ------------------------------------------------------------------ S10: no key in the database


def test_the_key_is_never_written_to_the_database(
    log: AuditLog, db_path: Path, storage: Storage
) -> None:
    record(log, 5)
    log.prune(1, now=datetime(2027, 6, 1, tzinfo=UTC))
    exported = "\n".join(log.export_lines())
    storage.close()
    blob = b"".join(p.read_bytes() for p in db_path.parent.iterdir() if p.is_file())
    key = bytes.fromhex(KNOWN_KEY_HEX)
    for needle in (KNOWN_KEY_HEX.encode(), KNOWN_KEY_HEX.upper().encode(), key):
        assert needle not in blob
    assert KNOWN_KEY_HEX not in exported


def test_another_installation_on_the_same_pc_has_its_own_anchor(
    log: AuditLog, signer: KeyringSecretStore, tmp_path: Path, clock: Clock
) -> None:
    """A verification run in C:\\nova-verify must never disturb the real installation."""
    record(log, 3)
    other_db = Storage.open(tmp_path / "other" / "nova.db", backups_dir=tmp_path / "ob")
    try:
        other = AuditLog(other_db, signer, clock=clock)
        record(other, 1)
        assert other.check_chain().state is AuditState.OK
    finally:
        other_db.close()
    assert log.check_chain().state is AuditState.OK
