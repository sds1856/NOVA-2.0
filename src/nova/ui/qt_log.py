"""Route Qt's own messages (warnings from plugins, fonts, styles) into NOVA's log.

Qt would otherwise print them straight to stderr, past NOVA's log files and past the
secret redaction that NOVA's log handlers apply to every record.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from PySide6.QtCore import QMessageLogContext, QtMsgType, qInstallMessageHandler

logger = logging.getLogger("nova.ui.qt")

MAX_MESSAGE_CHARS = 2000
_LEVELS = {
    QtMsgType.QtDebugMsg: logging.DEBUG,
    QtMsgType.QtInfoMsg: logging.INFO,
    QtMsgType.QtWarningMsg: logging.WARNING,
    QtMsgType.QtCriticalMsg: logging.ERROR,
    QtMsgType.QtFatalMsg: logging.CRITICAL,
}


def _handle(mode: QtMsgType, context: QMessageLogContext, message: str) -> None:
    try:
        text = message if len(message) <= MAX_MESSAGE_CHARS else message[:MAX_MESSAGE_CHARS] + "…"
        category = context.category or "qt"
        logger.log(_LEVELS.get(mode, logging.WARNING), "[%s] %s", category, text)
    except Exception:  # noqa: S110 - a log handler called by Qt must never raise
        pass


def install_qt_message_handler() -> Callable[[], None]:
    """Install the handler; returns a function that restores the previous one."""
    previous = qInstallMessageHandler(_handle)

    def restore() -> None:
        qInstallMessageHandler(previous)

    return restore
