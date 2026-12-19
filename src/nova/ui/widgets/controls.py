"""Settings controls: a segmented choice, a toggle switch and an availability badge.

Both controls are real checkable buttons, so Space toggles them and focus moves with Tab.
A segment is a radio button (screen readers say "radio button, selected", one choice of
several); the switch is announced with its on/off state. Focus rings show for keyboard
focus only.
"""

from __future__ import annotations

from collections.abc import Sequence
from functools import partial

from PySide6.QtCore import QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFocusEvent, QKeyEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QAbstractButton,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QRadioButton,
    QSizePolicy,
    QWidget,
)

from nova.ui.theme import TOKENS
from nova.ui.viewmodels.settings import Availability
from nova.ui.widgets.focus import is_keyboard_focus

SEGMENT_HEIGHT = 34
SWITCH_SIZE = QSize(44, 24)


class _FocusAware(QAbstractButton):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.keyboard_focused = False
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = is_keyboard_focus(event)
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = False
        super().focusOutEvent(event)


class Segment(QRadioButton):
    """One choice of a :class:`SegmentedControl`. A radio button, so Qt reports the
    RadioButton role with the checked state: the choices are mutually exclusive."""

    def __init__(self, value: str, text: str, group_name: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.keyboard_focused = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.value = value
        self.setText(text)
        self.setAccessibleName(f"{group_name}: {text}")
        self.setMinimumHeight(SEGMENT_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        width = self.fontMetrics().horizontalAdvance(self.text()) + 36
        return QSize(max(width, 76), SEGMENT_HEIGHT)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return self.sizeHint()

    def hitButton(self, pos: QPoint) -> bool:  # noqa: N802 - Qt API
        return self.rect().contains(pos)  # the whole segment, not a radio indicator

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = is_keyboard_focus(event)
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = False
        super().focusOutEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(2, 2, -2, -2)
            if self.isChecked():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(TOKENS.accent))
                painter.drawRoundedRect(rect, 8, 8)
            elif self.underMouse():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 255, 255, 14))
                painter.drawRoundedRect(rect, 8, 8)
            if self.hasFocus() and self.keyboard_focused:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.text if self.isChecked() else TOKENS.focus), 1.5))
                painter.drawRoundedRect(rect.adjusted(1, 1, -1, -1), 7, 7)
            color = "#FFFFFF" if self.isChecked() else TOKENS.text_muted
            if not self.isEnabled():
                color = TOKENS.text_faint
            painter.setPen(QColor(color))
            painter.drawText(self.rect(), int(Qt.AlignmentFlag.AlignCenter), self.text())
        finally:
            painter.end()


class SegmentedControl(QWidget):
    """One of a few choices. Left/Right arrows move the choice when a segment has focus.
    ``changed`` is emitted only for a change made by the user."""

    changed = Signal(str)

    def __init__(
        self, name: str, options: Sequence[tuple[str, str]], parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(name)
        self.setObjectName("segmented")
        self.setStyleSheet(
            f"QWidget#segmented {{ background: {TOKENS.surface}; "
            f"border: 1px solid {TOKENS.glass_border}; border-radius: 10px; }}"
        )
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        row = QHBoxLayout(self)
        row.setContentsMargins(2, 2, 2, 2)
        row.setSpacing(2)
        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.segments: dict[str, Segment] = {}
        for value, text in options:
            segment = Segment(value, text, name, self)
            self.group.addButton(segment)
            self.segments[value] = segment
            row.addWidget(segment)
            # Checked by a click, Space, an arrow key or a screen reader's "select" (Qt's
            # Toggle action, which does not click): each is a user change.
            segment.toggled.connect(partial(self._on_toggled, value))
            segment.installEventFilter(self)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self._showing = False

    def _on_toggled(self, value: str, checked: bool) -> None:
        if checked and not self._showing:
            self.changed.emit(value)

    @property
    def value(self) -> str:
        checked = self.group.checkedButton()
        return checked.value if isinstance(checked, Segment) else ""

    def set_value(self, value: str) -> None:
        """Show ``value`` (no ``changed`` signal)."""
        segment = self.segments[value]
        if not segment.isChecked():
            self._showing = True
            try:
                segment.setChecked(True)
            finally:
                self._showing = False

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        key = event.key()
        if key not in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            super().keyPressEvent(event)
            return
        values = list(self.segments)
        focused = next((v for v, s in self.segments.items() if s.hasFocus()), self.value)
        index = values.index(focused) + (1 if key == Qt.Key.Key_Right else -1)
        if 0 <= index < len(values):
            target = self.segments[values[index]]
            target.setFocus(Qt.FocusReason.TabFocusReason)
            target.click()  # a real user change: checked, then ``changed``
        event.accept()

    def eventFilter(self, watched: object, event: object) -> bool:  # noqa: N802 - Qt API
        if (
            isinstance(watched, Segment)
            and isinstance(event, QKeyEvent)
            and event.type() is QKeyEvent.Type.KeyPress
            and event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)
        ):
            self.keyPressEvent(event)
            return True
        return super().eventFilter(watched, event)  # type: ignore[arg-type]


class ToggleSwitch(_FocusAware):
    """An on/off switch. ``toggled_by_user`` is emitted only for a user change."""

    toggled_by_user = Signal(bool)

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName(name)
        self.setFixedSize(SWITCH_SIZE)
        self._showing = False
        # A click, Space or a screen reader's Toggle action (which does not click).
        self.toggled.connect(self._on_toggled)

    def _on_toggled(self, checked: bool) -> None:
        if not self._showing:
            self.toggled_by_user.emit(checked)

    def set_value(self, value: bool) -> None:
        """Show ``value`` (no ``toggled_by_user`` signal)."""
        if self.isChecked() != value:
            self._showing = True
            try:
                self.setChecked(value)
            finally:
                self._showing = False

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            track = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            radius = track.height() / 2
            on = self.isChecked()
            painter.setPen(QPen(QColor(255, 255, 255, 30), 1.0) if not on else Qt.PenStyle.NoPen)
            painter.setBrush(QColor(TOKENS.accent if on else TOKENS.surface_raised))
            if not self.isEnabled():
                painter.setBrush(QColor(TOKENS.divider))
            painter.drawRoundedRect(track, radius, radius)
            knob = track.height() - 6
            x = track.right() - knob - 3 if on else track.left() + 3
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#FFFFFF" if self.isEnabled() else TOKENS.text_faint))
            painter.drawEllipse(QRectF(x, track.top() + 3, knob, knob))
            if self.hasFocus() and self.keyboard_focused:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.focus), 1.5))
                painter.drawRoundedRect(track.adjusted(-0.25, -0.25, 0.25, 0.25), radius, radius)
        finally:
            painter.end()


BADGE_COLORS = {
    Availability.ACTIVE: (TOKENS.ok, "rgba(61, 220, 151, 0.10)"),
    Availability.READ_ONLY: (TOKENS.text_muted, "rgba(255, 255, 255, 0.06)"),
    Availability.LATER: (TOKENS.warning, "rgba(245, 184, 75, 0.10)"),
}


class Badge(QLabel):
    """A small pill saying whether something is active, read-only or for later."""

    def __init__(self, availability: Availability, parent: QWidget | None = None) -> None:
        super().__init__(availability.value, parent)
        color, fill = BADGE_COLORS[availability]
        self.availability = availability
        font = self.font()
        font.setPointSizeF(font.pointSizeF() * 0.82)
        self.setFont(font)
        self.setStyleSheet(
            f"QLabel {{ color: {color}; background: {fill}; border-radius: 8px; "
            f"padding: 2px 8px; }}"
        )
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setAccessibleName(availability.value)
