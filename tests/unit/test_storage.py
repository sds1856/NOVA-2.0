from __future__ import annotations

import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

import pytest

from nova.core.errors import SchemaTooNewError, StorageError
from nova.core.migrations import LATEST_VERSION
from nova.core.redaction import REDACTOR
from nova.core.secret_store import SecretValue
from nova.core.storage import Storage


def open_db(tmp_path: Path, **kwargs: object) -> Storage:
    return Storage.open(
        tmp_path / "data" / "nova.db",
        backups_dir=tmp_path / "data" / "backups",
        **kwargs,  # type: ignore[arg-type]
    )


class TestOpen:
    def test_fresh_database(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        try:
            assert db.schema_version == LATEST_VERSION
            assert db.migration.from_version == 0
            assert db.migration.backup is None  # nothing to back up on a fresh install
            assert db.recovered_from is None
            assert not db.is_in_memory
            assert db.path == tmp_path / "data" / "nova.db"
            assert db.integrity_check() == "ok"
            install_id = db.get_meta("install_id")
            assert install_id is not None
            assert len(install_id) == 36
            assert db.get_meta("missing") is None
        finally:
            db.close()

    def test_pragmas(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        try:
            conn = db._conn  # pyright: ignore[reportPrivateUsage]
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 1  # NORMAL
        finally:
            db.close()

    def test_reopen_is_a_no_op_and_keeps_data(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        db.set_setting("ui.theme", "dark")
        install_id = db.get_meta("install_id")
        db.close()
        db2 = open_db(tmp_path)
        try:
            assert not db2.migration.migrated
            assert db2.get_setting("ui.theme") == "dark"
            assert db2.get_meta("install_id") == install_id
        finally:
            db2.close()

    def test_unicode_path(self, tmp_path: Path) -> None:
        db = open_db(tmp_path / "Ünïcødé folder")
        db.close()

    def test_data_folder_blocked_by_a_file(self, tmp_path: Path) -> None:
        (tmp_path / "data").write_text("x", encoding="utf-8")
        with pytest.raises(StorageError, match="Cannot create the data folder"):
            open_db(tmp_path)

    def test_database_path_is_a_folder(self, tmp_path: Path) -> None:
        (tmp_path / "data" / "nova.db").mkdir(parents=True)
        with pytest.raises(StorageError, match="Cannot open the database"):
            open_db(tmp_path)

    def test_locked_database_fails_clearly(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        db.close()
        blocker = sqlite3.connect(tmp_path / "data" / "nova.db", isolation_level=None)
        blocker.execute("PRAGMA journal_mode = DELETE")
        blocker.execute("BEGIN EXCLUSIVE")
        try:
            with pytest.raises(StorageError):
                open_db(tmp_path, busy_timeout_ms=100)
        finally:
            blocker.execute("ROLLBACK")
            blocker.close()


class TestCorruption:
    def test_garbage_file_is_renamed_never_deleted(self, tmp_path: Path) -> None:
        db_path = tmp_path / "data" / "nova.db"
        db_path.parent.mkdir(parents=True)
        garbage = b"this is definitely not a sqlite database" * 100
        db_path.write_bytes(garbage)
        db = open_db(tmp_path)
        try:
            assert db.recovered_from is not None
            assert db.recovered_from.name.startswith("nova.db.corrupt-")
            assert db.recovered_from.read_bytes() == garbage  # original kept intact
            assert db.schema_version == LATEST_VERSION
        finally:
            db.close()

    def test_damaged_pages_detected(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        for i in range(300):
            db.set_setting(f"k{i}", "v" * 200)
        db.close()
        db_path = tmp_path / "data" / "nova.db"
        for side in ("-wal", "-shm"):
            Path(str(db_path) + side).unlink(missing_ok=True)
        raw = bytearray(db_path.read_bytes())
        raw[4096 * 2 : 4096 * 4] = b"\xff" * (4096 * 2)  # smash pages 3-4
        db_path.write_bytes(bytes(raw))
        db2 = open_db(tmp_path)
        try:
            assert db2.recovered_from is not None
            assert db2.get_setting("k1") is None  # fresh database
        finally:
            db2.close()


class TestSchemaTooNew:
    def test_newer_database_is_refused_and_untouched(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        db.close()
        db_path = tmp_path / "data" / "nova.db"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        before = db_path.read_bytes()
        with pytest.raises(SchemaTooNewError) as exc:
            open_db(tmp_path)
        assert "newer version" in exc.value.message
        assert db_path.read_bytes() == before


class TestSettings:
    @pytest.fixture
    def db(self, tmp_path: Path) -> Storage:
        return open_db(tmp_path)

    def test_round_trip_json_values(self, db: Storage) -> None:
        values: dict[str, object] = {
            "s": "héllo ✓",
            "i": 42,
            "f": 1.5,
            "b": True,
            "n": None,
            "l": [1, "two"],
            "d": {"a": {"b": []}},
        }
        for key, value in values.items():
            db.set_setting(key, value)
        for key, value in values.items():
            assert db.get_setting(key) == value
        assert db.get_setting("missing", "fallback") == "fallback"
        db.set_setting("s", "updated")
        assert db.get_setting("s") == "updated"
        assert db.delete_setting("s") is True
        assert db.delete_setting("s") is False

    def test_sql_injection_is_inert(self, db: Storage) -> None:
        nasty = "x'); DROP TABLE settings; --"
        db.set_setting(nasty, nasty)
        assert db.get_setting(nasty) == nasty
        assert db.get_setting("other", 1) == 1  # table still exists

    def test_non_json_values_rejected(self, db: Storage) -> None:
        with pytest.raises(StorageError, match="not a plain JSON value"):
            db.set_setting("x", object())
        with pytest.raises(StorageError):
            db.set_setting("x", float("nan"))

    def test_secret_value_object_rejected(self, db: Storage) -> None:
        with pytest.raises(StorageError):
            db.set_setting("x", SecretValue("provider/demo", "dummy-key-123456789"))

    def test_registered_secret_text_rejected(self, db: Storage) -> None:
        REDACTOR.register("dummy-registered-key-987654321", "provider/demo")
        with pytest.raises(StorageError, match="contains a secret"):
            db.set_setting("note", "my key is dummy-registered-key-987654321")
        with pytest.raises(StorageError, match="contains a secret"):
            db.set_setting("note", {"nested": ["gsk_" + "A" * 40]})

    def test_concurrent_writers(self, db: Storage) -> None:
        def worker(n: int) -> None:
            for i in range(50):
                db.set_setting(f"t{n}.{i}", i)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert db.get_setting("t3.49") == 49


class TestSecretIndex:
    def test_names_only(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        db.record_secret("provider/b")
        db.record_secret("provider/a")
        db.record_secret("provider/a")
        assert db.list_secrets() == ["provider/a", "provider/b"]
        db.remove_secret("provider/a")
        assert db.list_secrets() == ["provider/b"]
        db.close()


class TestInMemory:
    def test_in_memory_fallback(self) -> None:
        db = Storage.in_memory()
        assert db.is_in_memory
        assert db.path is None
        db.set_setting("a", 1)
        assert db.get_setting("a") == 1
        assert db.schema_version == LATEST_VERSION
        db.close()


class TestKeyListingAndClose:
    def test_list_setting_keys_uses_exact_prefix(self) -> None:
        db = Storage.in_memory()
        for key in ["module:a_b:x", "module:a:x", "module:aXb:y", "kernel:k", "module%:z"]:
            db.set_setting(key, 1)
        # '_' and '%' are LIKE wildcards; the prefix match must treat them literally.
        assert db.list_setting_keys("module:a_b:") == ["module:a_b:x"]
        assert db.list_setting_keys("module:a:") == ["module:a:x"]
        assert db.list_setting_keys("module%") == ["module%:z"]
        assert len(db.list_setting_keys()) == 5
        assert db.list_setting_keys("nothing") == []

    def test_close_waits_for_other_threads_only_up_to_the_timeout(self, tmp_path: Path) -> None:
        db = Storage.open(tmp_path / "nova.db", backups_dir=tmp_path / "b")
        db.set_setting("k", 1)
        held = threading.Event()
        release = threading.Event()

        def hold_lock() -> None:
            with db._lock:  # pyright: ignore[reportPrivateUsage]
                held.set()
                release.wait(5)

        thread = threading.Thread(target=hold_lock)
        thread.start()
        held.wait(5)
        try:
            assert db.close(timeout=0.1) is False
        finally:
            release.set()
            thread.join()
        assert db.close(timeout=1) is True
        # committed data is on disk
        reopened = Storage.open(tmp_path / "nova.db", backups_dir=tmp_path / "b")
        assert reopened.get_setting("k") == 1
        reopened.close()


# Every public operation on a closed database: NOVA's StorageError, never a raw SQLite
# error, with the original SQLite error kept as the cause. (Regression: writes raised a
# raw ProgrammingError because the rollback check itself touched the closed connection;
# list_secrets, schema_version and integrity_check did not translate errors at all.)
CLOSED_DB_OPERATIONS: dict[str, Callable[[Storage], object]] = {
    "set_setting": lambda db: db.set_setting("k", 1),
    "get_setting": lambda db: db.get_setting("k"),
    "delete_setting": lambda db: db.delete_setting("k"),
    "list_setting_keys": lambda db: db.list_setting_keys(),
    "get_meta": lambda db: db.get_meta("schema"),
    "record_secret": lambda db: db.record_secret("provider.key"),
    "remove_secret": lambda db: db.remove_secret("provider.key"),
    "list_secrets": lambda db: db.list_secrets(),
    "schema_version": lambda db: db.schema_version,
    "integrity_check": lambda db: db.integrity_check(),
}


class TestClosedDatabase:
    @pytest.mark.parametrize("operation", sorted(CLOSED_DB_OPERATIONS))
    def test_raises_storage_error_with_the_sqlite_error_as_cause(
        self, tmp_path: Path, operation: str
    ) -> None:
        db = open_db(tmp_path)
        assert db.close()
        with pytest.raises(StorageError, match="Database is closed") as caught:
            CLOSED_DB_OPERATIONS[operation](db)
        assert type(caught.value) is StorageError  # not a subclass such as "corrupt"
        assert isinstance(caught.value.__cause__, sqlite3.ProgrammingError)

    def test_closing_twice_is_harmless(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        assert db.close()
        assert db.close()


class TestWriteErrorsOnAnOpenDatabase:
    """The fix must not change how errors on an OPEN database behave."""

    def test_a_failing_write_is_rolled_back_and_translated(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)
        db.set_setting("kept", 1)
        db._conn.execute(  # pyright: ignore[reportPrivateUsage]
            "CREATE TRIGGER refuse BEFORE INSERT ON settings "
            "BEGIN SELECT RAISE(ABORT, 'refused by test trigger'); END"
        )
        with pytest.raises(StorageError, match="Database write failed") as caught:
            db.set_setting("new", 2)
        assert isinstance(caught.value.__cause__, sqlite3.IntegrityError)
        assert not db._conn.in_transaction  # pyright: ignore[reportPrivateUsage]
        assert db.get_setting("kept") == 1
        assert db.get_setting("new") is None
        db._conn.execute("DROP TRIGGER refuse")  # pyright: ignore[reportPrivateUsage]
        db.set_setting("new", 2)  # still usable
        assert db.get_setting("new") == 2
        db.close()

    def test_non_sqlite_errors_inside_a_write_are_not_translated(self, tmp_path: Path) -> None:
        db = open_db(tmp_path)

        def write_then_fail() -> None:
            with db._transaction() as conn:  # pyright: ignore[reportPrivateUsage]
                conn.execute("INSERT INTO settings VALUES ('x', '1', 'now')")
                raise ValueError("not a database problem")

        with pytest.raises(ValueError, match="not a database problem"):
            write_then_fail()
        assert not db._conn.in_transaction  # pyright: ignore[reportPrivateUsage]
        assert db.get_setting("x") is None  # rolled back
        db.close()


# ---------------------------------------------------------------- usage counters


def test_counters_count_per_name_and_period() -> None:
    db = Storage.in_memory()
    try:
        assert db.get_counter("ai.requests.a", "2026-12-16") == 0
        assert db.increment_counter("ai.requests.a", "2026-12-16") == 1
        assert db.increment_counter("ai.requests.a", "2026-12-16") == 2
        assert db.increment_counter("ai.requests.a", "2026-12-17", by=5) == 5
        assert db.increment_counter("ai.requests.b", "2026-12-16") == 1
        assert db.get_counter("ai.requests.a", "2026-12-16") == 2
    finally:
        db.close()


@pytest.mark.parametrize(
    ("counter", "period"),
    [("", "p"), ("a b", "p"), ("a", "x' OR 1=1 --"), ("a" * 129, "p"), ("a", "")],
)
def test_counter_names_and_periods_are_checked(counter: str, period: str) -> None:
    db = Storage.in_memory()
    try:
        with pytest.raises(StorageError, match="Invalid counter"):
            db.increment_counter(counter, period)
    finally:
        db.close()


def test_old_counters_are_pruned() -> None:
    db = Storage.in_memory()
    try:
        db.increment_counter("ai.requests.a", "2026-12-16")
        assert db.prune_counters("2000-01-01T00:00:00+00:00") == 0
        assert db.prune_counters("9999-01-01T00:00:00+00:00") == 1
        assert db.get_counter("ai.requests.a", "2026-12-16") == 0
    finally:
        db.close()


def test_a_counter_keeps_the_time_its_caller_gives() -> None:
    db = Storage.in_memory()
    try:
        db.increment_counter("ai.requests.a", "2000-01-01", updated_at="2000-01-01T05:30:00+05:30")
        # stored as UTC: older than one second later, newer than one second earlier
        assert db.prune_counters("1999-12-31T23:59:59+00:00") == 0
        assert db.prune_counters("2000-01-01T00:00:01+00:00") == 1
        for bad in ("yesterday", "2000-01-01T00:00:00"):  # not ISO; no time zone
            with pytest.raises(ValueError, match="updated_at"):
                db.increment_counter("ai.requests.a", "2000-01-01", updated_at=bad)
        assert db.get_counter("ai.requests.a", "2000-01-01") == 0
    finally:
        db.close()


def test_a_closed_database_refuses_counters_with_a_storage_error() -> None:
    db = Storage.in_memory()
    db.close()
    with pytest.raises(StorageError, match="closed"):
        db.increment_counter("ai.requests.a", "2026-12-16")
    with pytest.raises(StorageError, match="closed"):
        db.get_counter("ai.requests.a", "2026-12-16")
