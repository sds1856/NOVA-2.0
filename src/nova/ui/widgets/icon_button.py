"""A round, icon-only button with an accessible name, tooltip and a visible focus ring."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QEnterEvent, QFocusEvent, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QAbstractButton, QWidget

from nova.ui import resources
from nova.ui.theme import TOKENS
from nova.ui.widgets.focus import is_keyboard_focus


class IconButton(QAbstractButton):
    def __init__(
        self, icon_name: str, label: str, parent: QWidget | None = None, *, size: int = 36
    ) -> None:
        super().__init__(parent)
        self._icon_name = icon_name
        self._size = size
        self._hover = False
        self.keyboard_focused = False
        self.setFixedSize(QSize(size, size))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.set_label(label)

    @property
    def icon_name(self) -> str:
        return self._icon_name

    def set_icon_name(self, name: str) -> None:
        self._icon_name = name
        self.update()

    def set_label(self, label: str) -> None:
        self.setAccessibleName(label)
        self.setToolTip(label)

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = is_keyboard_focus(event)
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = False
        super().focusOutEvent(event)

    def enterEvent(self, event: QEnterEvent) -> None:  # noqa: N802 - Qt API
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt API
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(1, 1, -1, -1)
            if self._hover or self.isDown():
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 255, 255, 22 if self.isDown() else 14))
                painter.drawEllipse(rect)
            if self.hasFocus() and self.keyboard_focused:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.focus), 1.5))
                painter.drawEllipse(rect)
            color = TOKENS.text if (self._hover or self.keyboard_focused) else TOKENS.text_muted
            if not self.isEnabled():
                color = TOKENS.text_faint
            side = round(self._size * 0.5)
            pixmap = resources.icon(self._icon_name, color).pixmap(
                QSize(side, side), self.devicePixelRatioF()
            )
            offset = (self._size - side) / 2
            painter.drawPixmap(QRectF(offset, offset, side, side), pixmap, QRectF(pixmap.rect()))
        finally:
            painter.end()
