from __future__ import annotations

import io
import logging
import sys
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from nova.core import logs
from nova.core.config import LoggingSettings
from nova.core.redaction import REDACTOR

SECRET = "nova-test-secret-VALUE-0123456789"


@pytest.fixture(autouse=True)
def _restore_logging() -> Iterator[None]:  # pyright: ignore[reportUnusedFunction]
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook
    yield
    logs.shutdown_logging()
    sys.excepthook, threading.excepthook = old_hook, old_thread_hook
    logs._content_logging_enabled = False  # pyright: ignore[reportPrivateUsage]


def configure(tmp_path: Path, **overrides: object) -> tuple[logs.LoggingStatus, io.StringIO]:
    console = io.StringIO()
    settings = LoggingSettings.model_validate({"level": "DEBUG", **overrides})
    status = logs.configure_logging(
        settings, tmp_path / "logs" / "nova.log", console_stream=console
    )
    return status, console


def read_log(tmp_path: Path) -> str:
    for handler in logging.getLogger().handlers:
        handler.flush()
    return (tmp_path / "logs" / "nova.log").read_text(encoding="utf-8")


class TestFileLogging:
    def test_creates_utf8_log_file(self, tmp_path: Path) -> None:
        status, _ = configure(tmp_path)
        assert status.file_logging
        logging.getLogger("nova.test").info("héllo wörld ✓")
        assert "héllo wörld ✓" in read_log(tmp_path)

    def test_console_gets_only_console_level(self, tmp_path: Path) -> None:
        _, console = configure(tmp_path, console_level="ERROR")
        logging.getLogger("nova.test").warning("just a warning")
        logging.getLogger("nova.test").error("real error")
        assert "real error" in console.getvalue()
        assert "just a warning" not in console.getvalue()

    def test_reconfigure_replaces_only_nova_handlers(self, tmp_path: Path) -> None:
        foreign = logging.NullHandler()
        logging.getLogger().addHandler(foreign)
        try:
            configure(tmp_path)
            configure(tmp_path)
            nova_handlers = [
                h for h in logging.getLogger().handlers if getattr(h, "_nova_handler", False)
            ]
            assert len(nova_handlers) == 2  # one console + one file, not duplicated
            assert foreign in logging.getLogger().handlers
        finally:
            logging.getLogger().removeHandler(foreign)

    def test_rotation(self, tmp_path: Path) -> None:
        configure(tmp_path, max_file_mb=0.001, backup_count=2)  # ~1 KB files
        log = logging.getLogger("nova.test")
        for i in range(200):
            log.info("line %03d %s", i, "x" * 40)
        files = sorted(p.name for p in (tmp_path / "logs").iterdir())
        assert files == ["nova.log", "nova.log.1", "nova.log.2"]

    def test_unwritable_log_dir_degrades_to_console(self, tmp_path: Path) -> None:
        (tmp_path / "logs").write_text("a file, not a folder", encoding="utf-8")
        status, console = configure(tmp_path)
        assert not status.file_logging
        assert "cannot write log file" in status.error
        assert "File logging unavailable" in console.getvalue()
        logging.getLogger("nova.test").error("still logged")
        assert "still logged" in console.getvalue()

    def test_no_console_stream_is_fine(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", None)
        status = logs.configure_logging(LoggingSettings(), tmp_path / "logs" / "nova.log")
        assert status.file_logging
        logs.setup_early_logging()
        logging.getLogger("nova.test").error("no console, no crash")

    def test_file_logging_disabled(self) -> None:
        status = logs.configure_logging(LoggingSettings(), None, console_stream=io.StringIO())
        assert not status.file_logging


class TestRotationFailure:
    def test_failed_rotation_keeps_logging(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        stderr = io.StringIO()
        monkeypatch.setattr(sys, "stderr", stderr)
        configure(tmp_path, max_file_mb=0.001, backup_count=2)

        def locked(*_args: object) -> None:
            raise PermissionError("file in use by another process")

        monkeypatch.setattr(logs.RotatingFileHandler, "rotate", locked)
        log = logging.getLogger("nova.test")
        for i in range(100):
            log.info("line %03d %s", i, "y" * 40)
        content = read_log(tmp_path)
        assert "line 099" in content  # nothing lost after the failed rotation
        assert stderr.getvalue().count("log rotation failed") == 1  # warned once
        handler = next(
            h for h in logging.getLogger().handlers if isinstance(h, logs.SafeRotatingFileHandler)
        )
        assert handler.rollover_failed

    def test_rotation_retries_after_delay(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(sys, "stderr", io.StringIO())
        configure(tmp_path, max_file_mb=0.001, backup_count=2)
        handler = next(
            h for h in logging.getLogger().handlers if isinstance(h, logs.SafeRotatingFileHandler)
        )
        real_rotate = logs.RotatingFileHandler.rotate
        monkeypatch.setattr(
            logs.RotatingFileHandler,
            "rotate",
            lambda *_a: (_ for _ in ()).throw(PermissionError("busy")),  # pyright: ignore
        )
        log = logging.getLogger("nova.test")
        for i in range(60):
            log.info("a %03d %s", i, "z" * 40)
        assert handler.rollover_failed
        monkeypatch.setattr(logs.RotatingFileHandler, "rotate", real_rotate)
        monkeypatch.setattr(logs, "ROLLOVER_RETRY_S", 0.0)
        handler._retry_after = 0.0  # pyright: ignore[reportPrivateUsage]
        for i in range(60):
            log.info("b %03d %s", i, "z" * 40)
        assert not handler.rollover_failed
        assert (tmp_path / "logs" / "nova.log.1").exists()


class TestRedactionEndToEnd:
    def test_registered_secret_never_reaches_file_or_console(self, tmp_path: Path) -> None:
        _, console = configure(tmp_path, console_level="DEBUG")
        REDACTOR.register(SECRET, "provider/demo")
        log = logging.getLogger("nova.test")
        log.info("direct %s", SECRET)
        log.info(f"f-string {SECRET}")
        log.debug("dict %r", {"key": SECRET})
        assert SECRET not in read_log(tmp_path)
        assert SECRET not in console.getvalue()
        assert "[REDACTED:provider/demo]" in read_log(tmp_path)

    def test_secret_inside_traceback_is_masked(self, tmp_path: Path) -> None:
        _, console = configure(tmp_path, console_level="DEBUG")
        REDACTOR.register(SECRET, "provider/demo")
        try:
            raise ValueError(f"upstream said: bad key {SECRET}")
        except ValueError:
            logging.getLogger("nova.test").exception("request failed")
        content = read_log(tmp_path)
        assert "Traceback" in content
        assert "ValueError" in content
        assert SECRET not in content
        assert SECRET not in console.getvalue()

    def test_key_shaped_token_from_third_party_logger_is_masked(self, tmp_path: Path) -> None:
        configure(tmp_path)
        token = "gsk_" + "R" * 40
        logging.getLogger("some.library").warning("HTTP header Authorization: Bearer %s", token)
        assert token not in read_log(tmp_path)


class TestContentPolicy:
    def test_content_omitted_by_default(self, tmp_path: Path) -> None:
        configure(tmp_path)
        assert logs.loggable_content("my private message") == "<content omitted: 18 chars>"

    def test_content_logging_opt_in_warns(self, tmp_path: Path) -> None:
        _, console = configure(tmp_path, log_message_content=True)
        assert logs.loggable_content("visible") == "visible"
        assert "PRIVACY WARNING" in console.getvalue()


class TestCrashHooks:
    def test_unhandled_exception_is_logged_and_redacted(self, tmp_path: Path) -> None:
        configure(tmp_path)
        logs.install_crash_hooks()
        REDACTOR.register(SECRET, "provider/demo")
        try:
            raise RuntimeError(f"boom {SECRET}")
        except RuntimeError as exc:
            sys.excepthook(type(exc), exc, exc.__traceback__)
        content = read_log(tmp_path)
        assert "Unhandled exception" in content
        assert "RuntimeError" in content
        assert SECRET not in content

    def test_thread_exception_is_logged(self, tmp_path: Path) -> None:
        configure(tmp_path)
        logs.install_crash_hooks()

        def worker() -> None:
            raise RuntimeError("thread boom")

        t = threading.Thread(target=worker, name="nova-worker")
        t.start()
        t.join()
        content = read_log(tmp_path)
        assert "Unhandled exception in thread nova-worker" in content

    def test_keyboard_interrupt_uses_default_hook(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        configure(tmp_path)
        logs.install_crash_hooks()
        seen: list[type[BaseException]] = []

        def fake_default_hook(t: type[BaseException], *_: object) -> None:
            seen.append(t)

        monkeypatch.setattr(sys, "__excepthook__", fake_default_hook)
        sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
        assert seen == [KeyboardInterrupt]
