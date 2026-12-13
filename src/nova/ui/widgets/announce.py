"""Screen-reader announcements (Qt's ``QAccessibleAnnouncementEvent``).

Used for things that appear without the user moving focus to them: NOVA's notice
after the first chat message, the input hints, the result of a Settings change and a
change of NOVA's overall health. Announcements are made only when something changed,
never on a timer, and their text comes from the same redacted view models as the
labels on screen.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent
from PySide6.QtWidgets import QWidget

AnnouncementListener = Callable[[str, bool], None]  # (text, assertive)
_listeners: list[AnnouncementListener] = []


def announce(widget: QWidget, text: str, *, assertive: bool = False) -> None:
    """Ask screen readers to read ``text``: politely (after what they are saying) or,
    for a failure the user must hear, assertively."""
    if not text:
        return
    event = QAccessibleAnnouncementEvent(widget, text)
    if assertive:
        event.setPoliteness(QAccessible.AnnouncementPoliteness.Assertive)
    QAccessible.updateAccessibility(event)
    for listener in list(_listeners):
        listener(text, assertive)


def watch_announcements(listener: AnnouncementListener) -> Callable[[], None]:
    """Also tell ``listener`` about every announcement (used by tests). Returns a
    function that stops it."""
    _listeners.append(listener)

    def stop() -> None:
        if listener in _listeners:
            _listeners.remove(listener)

    return stop
