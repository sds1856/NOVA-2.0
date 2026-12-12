"""Qt's own messages go to NOVA's log (and so through its secret redaction)."""

from __future__ import annotations

import logging

import pytest
from PySide6.QtCore import qWarning
from PySide6.QtWidgets import QApplication

from nova.ui.qt_log import MAX_MESSAGE_CHARS, install_qt_message_handler


def test_qt_warnings_are_logged_and_the_handler_is_restorable(
    qapp: QApplication, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG, logger="nova.ui.qt")
    restore = install_qt_message_handler()
    try:
        qWarning("font fallback in use")
        qWarning("x" * (MAX_MESSAGE_CHARS + 50))
    finally:
        restore()
    records = [r for r in caplog.records if r.name == "nova.ui.qt"]
    assert records[0].levelno == logging.WARNING
    assert "font fallback in use" in records[0].getMessage()
    assert records[1].getMessage().endswith("…")
    assert len(records[1].getMessage()) < MAX_MESSAGE_CHARS + 50

    caplog.clear()
    qWarning("after restore")
    assert not [r for r in caplog.records if r.name == "nova.ui.qt"]
