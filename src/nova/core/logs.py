"""Logging setup: redacting formatter, safe rotating file, crash hooks, content policy.

Redaction happens in the *formatter*, on the final text, so it also covers exception
tracebacks and messages from third-party libraries. Every handler NOVA installs uses it.
"""

from __future__ import annotations

import logging
import sys
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from types import TracebackType
from typing import TextIO

from nova.core.config import LoggingSettings
from nova.core.redaction import REDACTOR, Redactor

LOG_FORMAT = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
CONSOLE_FORMAT = "%(levelname)s %(name)s: %(message)s"
ROLLOVER_RETRY_S = 60.0
_NOVA_HANDLER_FLAG = "_nova_handler"

logger = logging.getLogger("nova.core.logs")


class RedactingFormatter(logging.Formatter):
    def __init__(self, fmt: str, redactor: Redactor = REDACTOR) -> None:
        super().__init__(fmt)
        self._redactor = redactor

    def format(self, record: logging.LogRecord) -> str:
        return self._redactor.redact(super().format(record))


class SafeRotatingFileHandler(RotatingFileHandler):
    """Rotating file handler that survives a failed rotation.

    On Windows, rotation fails with PermissionError when another program (antivirus, a
    log viewer) holds the file open. NOVA then keeps writing to the current file, warns
    once on stderr, and retries rotation later instead of crashing or losing logs.
    """

    def __init__(self, filename: Path, max_bytes: int, backup_count: int) -> None:
        super().__init__(
            filename, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8", delay=True
        )
        self.rollover_failed = False
        self._retry_after = 0.0

    def shouldRollover(self, record: logging.LogRecord) -> bool:  # noqa: N802 - stdlib name
        if self.rollover_failed and time.monotonic() < self._retry_after:
            return False
        return bool(super().shouldRollover(record))

    def doRollover(self) -> None:  # noqa: N802 - stdlib name
        try:
            super().doRollover()
        except OSError as exc:
            if not self.rollover_failed and sys.stderr is not None:
                sys.stderr.write(
                    f"NOVA: log rotation failed ({type(exc).__name__}); "
                    "continuing in the current log file\n"
                )
            self.rollover_failed = True
            self._retry_after = time.monotonic() + ROLLOVER_RETRY_S
            if self.stream is None:  # pyright: ignore[reportUnnecessaryComparison]
                self.mode = "a"
                self.stream = self._open()
        else:
            self.rollover_failed = False


@dataclass(frozen=True, slots=True)
class LoggingStatus:
    file_logging: bool
    log_file: Path | None
    error: str = ""


# ------------------------------------------------------------------ content policy

_content_logging_enabled = False


def loggable_content(text: str) -> str:
    """Use when logging user or AI message content: omitted unless explicitly enabled."""
    if _content_logging_enabled:
        return text
    return f"<content omitted: {len(text)} chars>"


# ------------------------------------------------------------------ setup


def _remove_nova_handlers(root: logging.Logger) -> None:
    for handler in list(root.handlers):
        if getattr(handler, _NOVA_HANDLER_FLAG, False):
            root.removeHandler(handler)
            handler.close()


def _console_handler(stream: TextIO | None, level: str) -> logging.Handler | None:
    if stream is None:  # pythonw / windowed launch: there is no console
        return None
    handler = logging.StreamHandler(stream)
    handler.setLevel(level)
    handler.setFormatter(RedactingFormatter(CONSOLE_FORMAT))
    setattr(handler, _NOVA_HANDLER_FLAG, True)
    return handler


def setup_early_logging(stream: TextIO | None = None) -> None:
    """Minimal console logging used before configuration is loaded."""
    root = logging.getLogger()
    _remove_nova_handlers(root)
    handler = _console_handler(stream if stream is not None else sys.stderr, "WARNING")
    if handler is not None:
        root.addHandler(handler)
    root.setLevel(logging.INFO)


def configure_logging(
    settings: LoggingSettings,
    log_file: Path | None,
    *,
    console_stream: TextIO | None = None,
) -> LoggingStatus:
    """Install the full logging setup. Never raises: a file problem degrades to console only."""
    global _content_logging_enabled
    root = logging.getLogger()
    _remove_nova_handlers(root)
    levels = logging.getLevelNamesMapping()
    root.setLevel(min(levels[settings.level], levels[settings.console_level]))

    console = _console_handler(
        console_stream if console_stream is not None else sys.stderr, settings.console_level
    )
    if console is not None:
        root.addHandler(console)

    status = LoggingStatus(file_logging=False, log_file=None, error="file logging disabled")
    if log_file is not None:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            file_handler = SafeRotatingFileHandler(
                log_file,
                max_bytes=int(settings.max_file_mb * 1024 * 1024),
                backup_count=settings.backup_count,
            )
            # Open now (not lazily) so an unwritable file is detected at startup.
            file_handler.stream = file_handler._open()  # pyright: ignore[reportPrivateUsage]
        except OSError as exc:
            status = LoggingStatus(
                file_logging=False,
                log_file=None,
                error=f"cannot write log file {log_file} ({type(exc).__name__})",
            )
            logger.warning("File logging unavailable: %s; logging to console only", status.error)
        else:
            file_handler.setLevel(settings.level)
            file_handler.setFormatter(RedactingFormatter(LOG_FORMAT))
            setattr(file_handler, _NOVA_HANDLER_FLAG, True)
            root.addHandler(file_handler)
            status = LoggingStatus(file_logging=True, log_file=log_file)

    _content_logging_enabled = settings.log_message_content
    if settings.log_message_content:
        logger.warning(
            "PRIVACY WARNING: log_message_content is ON; chat content will be written to logs"
        )
    return status


def shutdown_logging() -> None:
    _remove_nova_handlers(logging.getLogger())


# ------------------------------------------------------------------ crash hooks


def install_crash_hooks() -> None:
    """Route unhandled exceptions through (redacting) logging instead of raw stderr."""

    def excepthook(
        exc_type: type[BaseException], exc: BaseException, tb: TracebackType | None
    ) -> None:
        if issubclass(exc_type, KeyboardInterrupt):
            sys.__excepthook__(exc_type, exc, tb)
            return
        logging.getLogger("nova").critical("Unhandled exception", exc_info=(exc_type, exc, tb))

    def thread_hook(args: threading.ExceptHookArgs) -> None:
        if args.exc_value is None:
            return
        logging.getLogger("nova").critical(
            "Unhandled exception in thread %s",
            args.thread.name if args.thread else "?",
            exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
        )

    sys.excepthook = excepthook
    threading.excepthook = thread_hook
