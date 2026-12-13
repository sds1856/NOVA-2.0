"""Focus rings for keyboard users only: shown when focus arrives by Tab, Shift+Tab or a
shortcut, not after a mouse click or when the window first opens."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFocusEvent

KEYBOARD_REASONS = frozenset(
    {
        Qt.FocusReason.TabFocusReason,
        Qt.FocusReason.BacktabFocusReason,
        Qt.FocusReason.ShortcutFocusReason,
    }
)


def is_keyboard_focus(event: QFocusEvent) -> bool:
    return event.reason() in KEYBOARD_REASONS
