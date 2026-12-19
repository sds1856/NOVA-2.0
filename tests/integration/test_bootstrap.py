"""Full startup of the M2 core services in an isolated NOVA_HOME, offline."""

from __future__ import annotations

import io
import logging
import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from nova import app
from nova.core.health import ServiceState
from nova.core.storage import Storage
from tests.fakes import MemoryKeyring, memory_store_factory

SECRET = "integration-dummy-key-0123456789ABCDEF"


@pytest.fixture
def services(nova_home: Path) -> Iterator[app.CoreServices]:
    svc = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
    )
    yield svc
    svc.close()


def flush_logs() -> None:
    for handler in logging.getLogger().handlers:
        handler.flush()


class TestHealthyStartup:
    def test_everything_ok_and_files_created(
        self, services: app.CoreServices, nova_home: Path
    ) -> None:
        assert services.health.overall is ServiceState.OK, services.health.problems
        assert (nova_home / "logs" / "nova.log").is_file()
        assert (nova_home / "data" / "nova.db").is_file()
        assert not services.storage.is_in_memory
        assert set(services.health.services) == {
            "config",
            "logging",
            "storage",
            "secrets",
            "connectivity",
            "ai",
        }
        assert services.health.services["ai"].reason == (
            "no AI provider is set up; built-in commands only (/help)"
        )
        flush_logs()
        assert "NOVA 2.0" in (nova_home / "logs" / "nova.log").read_text(encoding="utf-8")

    def test_summary_and_diagnostics(self, services: app.CoreServices) -> None:
        summary = app.render_summary(services)
        assert "All core services OK." in summary
        report = app.render_diagnostics(services)
        for section in ("Paths", "Config", "Storage", "Secrets", "Connectivity", "Overall: OK"):
            assert section in report
        assert "no network checks" in report
        assert "integrity      ok" in report
        assert "\nAI\n  local only     off\n" in report
        assert "providers      (none set up: built-in commands only)" in report
        assert "commands       /help, /status, /time, /providers, /settings" in report

    async def test_the_ai_service_answers_commands_and_explains_ai_is_off(
        self, services: app.CoreServices
    ) -> None:
        status = [p.text async for p in services.ai.reply("/status")]
        assert f"Connectivity: {services.connectivity.describe()}" in status[0]
        assert "AI: no provider is set up" in status[0]
        settings = [p.text async for p in services.ai.reply("/settings")]
        assert "Local only (no cloud AI): off" in settings[0]
        answer = [p async for p in services.ai.reply("hello")]
        assert len(answer) == 1
        assert not answer[0].by_ai
        assert answer[0].text.startswith("AI is unavailable, so I can't answer that: No AI")

    def test_local_only_setting_reaches_the_ai_layer(
        self, nova_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("NOVA_PRIVACY__LOCAL_ONLY", "true")
        svc = app.start_core_services(
            console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
        )
        try:
            assert svc.ai.router.local_only
            assert "local only     on" in app.render_diagnostics(svc)
        finally:
            svc.close()

    def test_second_start_reuses_database(self, nova_home: Path) -> None:
        first = app.start_core_services(
            console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
        )
        first.storage.set_setting("x", 1)
        first.close()
        second = app.start_core_services(
            console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
        )
        try:
            assert second.storage.get_setting("x") == 1
        finally:
            second.close()


class TestSecretsNeverLeak:
    @pytest.mark.usefixtures("allow_test_reveal")
    def test_secret_absent_from_every_output(
        self, services: app.CoreServices, nova_home: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        services.secrets.set("provider/demo", SECRET)
        value = services.secrets.get("provider/demo")
        assert value is not None

        log = logging.getLogger("nova.test")
        log.warning("value=%s repr=%r", value.reveal_for_request(), value)
        try:
            raise RuntimeError(f"provider rejected key {value.reveal_for_request()}")
        except RuntimeError:
            log.exception("request failed")
        sys.excepthook(RuntimeError, RuntimeError(f"crash {SECRET}"), None)

        outputs = [
            app.render_summary(services),
            app.render_diagnostics(services),
            repr(value),
            str(value),
            f"{value}",
        ]
        flush_logs()
        services.close()
        captured = capsys.readouterr()
        outputs += [captured.out, captured.err]
        for text in outputs:
            assert SECRET not in text

        raw_files = [p for p in nova_home.rglob("*") if p.is_file()]
        assert any(p.name == "nova.log" for p in raw_files)
        needle_utf8 = SECRET.encode()
        needle_utf16 = SECRET.encode("utf-16-le")
        for path in raw_files:
            data = path.read_bytes()
            assert needle_utf8 not in data, path
            assert needle_utf16 not in data, path
        reopened = Storage.open(nova_home / "data" / "nova.db", backups_dir=nova_home / "b")
        assert reopened.list_secrets() == ["provider/demo"]  # the name is recorded, not the value
        reopened.close()


class TestDegradedModes:
    def start(self, **kwargs: object) -> app.CoreServices:
        return app.start_core_services(
            console_stream=io.StringIO(),
            secret_store_factory=kwargs.pop("secret_store_factory", memory_store_factory()),  # type: ignore[arg-type]
            **kwargs,  # type: ignore[arg-type]
        )

    def test_logging_failure(self, nova_home: Path) -> None:
        nova_home.mkdir(parents=True)
        (nova_home / "logs").write_text("blocker", encoding="utf-8")
        svc = self.start()
        try:
            health = svc.health.get("logging")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "console only" in health.reason
            assert svc.health.get("storage").state is ServiceState.OK  # type: ignore[union-attr]
        finally:
            svc.close()

    def test_database_folder_blocked(self, nova_home: Path) -> None:
        nova_home.mkdir(parents=True)
        (nova_home / "data").write_text("blocker", encoding="utf-8")
        svc = self.start()
        try:
            health = svc.health.get("storage")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "will NOT be saved" in health.reason
            assert svc.storage.is_in_memory
            svc.storage.set_setting("still", "works")
            assert "IN MEMORY" in app.render_diagnostics(svc)
        finally:
            svc.close()

    def test_corrupt_database_is_recovered_and_reported(self, nova_home: Path) -> None:
        (nova_home / "data").mkdir(parents=True)
        (nova_home / "data" / "nova.db").write_bytes(b"garbage" * 500)
        svc = self.start()
        try:
            health = svc.health.get("storage")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "damaged" in health.reason
            assert not svc.storage.is_in_memory
            assert list((nova_home / "data").glob("nova.db.corrupt-*"))
        finally:
            svc.close()

    def test_newer_database_is_left_untouched(self, nova_home: Path) -> None:
        db_path = nova_home / "data" / "nova.db"
        Storage.open(db_path, backups_dir=nova_home / "b").close()
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA user_version = 99")
        conn.close()
        svc = self.start()
        try:
            health = svc.health.get("storage")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "newer version" in health.reason
            assert svc.storage.is_in_memory
        finally:
            svc.close()
        conn = sqlite3.connect(db_path)
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 99
        conn.close()

    def test_secret_storage_unavailable(self) -> None:
        def unapproved(*, index: object = None) -> object:
            from nova.core.secret_store import open_secret_store

            return open_secret_store(backend_factory=MemoryKeyring, approve=lambda _b: False)

        svc = self.start(secret_store_factory=unapproved)
        try:
            health = svc.health.get("secrets")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "nothing is stored insecurely" in health.reason
            assert "Overall: DEGRADED" in app.render_diagnostics(svc)
        finally:
            svc.close()

    def test_invalid_config(self, nova_home: Path) -> None:
        nova_home.mkdir(parents=True)
        (nova_home / "config.toml").write_text("[logging\n", encoding="utf-8")
        svc = self.start()
        try:
            health = svc.health.get("config")
            assert health is not None
            assert health.state is ServiceState.DEGRADED
            assert "defaults" in health.reason
            assert svc.health.get("logging").state is ServiceState.OK  # type: ignore[union-attr]
        finally:
            svc.close()

    def test_connectivity_offline_is_reported_not_fatal(
        self, nova_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import socket

        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        monkeypatch.setenv("NOVA_CONNECTIVITY__TARGETS", f'["127.0.0.1:{port}"]')
        svc = self.start()
        try:
            app.check_connectivity_once(svc)
            assert "OFFLINE" in svc.health.services["connectivity"].reason
            assert svc.health.overall is ServiceState.OK
        finally:
            svc.close()

    def test_connectivity_probe_crash_is_contained(
        self, nova_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        async def exploding_probe(*_a: object) -> bool:
            raise RuntimeError("probe bug")

        monkeypatch.setenv("NOVA_CONNECTIVITY__TARGETS", '["127.0.0.1:9"]')
        svc = self.start(probe=exploding_probe)
        try:
            app.check_connectivity_once(svc)
            assert "OFFLINE" in svc.connectivity.describe()
        finally:
            svc.close()


class TestCli:
    def test_run_prints_summary(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert app.main([]) == app.EXIT_OK
        out = capsys.readouterr().out
        assert "NOVA 2.0" in out
        assert "Core services:" in out

    def test_diagnose_exit_code_reflects_health(self, capsys: pytest.CaptureFixture[str]) -> None:
        code = app.main(["--diagnose"])
        out = capsys.readouterr().out
        assert "Overall:" in out
        expected = app.EXIT_OK if sys.platform == "win32" else app.EXIT_DEGRADED
        assert code == expected

    def test_unusable_data_folder_is_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        blocker = tmp_path / "file"
        blocker.write_text("x", encoding="utf-8")
        monkeypatch.setenv("NOVA_HOME", str(blocker / "NOVA"))
        assert app.main([]) == app.EXIT_FATAL
        assert "cannot start" in capsys.readouterr().err
