"""A glass panel: a translucent, softly bordered surface over the black background.

Qt Widgets cannot blur what is behind a widget cheaply, so "glass" here is layered
translucency: a faint fill, a hairline border and a soft top highlight.
"""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import QFrame, QWidget

from nova.ui.theme import TOKENS

RADIUS = 14.0


class GlassPanel(QFrame):
    def __init__(self, parent: QWidget | None = None, *, radius: float = RADIUS) -> None:
        super().__init__(parent)
        self._radius = radius
        self._focus_ring = False
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

    @property
    def focus_ring(self) -> bool:
        return self._focus_ring

    def set_focus_ring(self, shown: bool) -> None:
        """A keyboard focus ring around the panel (its owner decides when)."""
        if shown != self._focus_ring:
            self._focus_ring = shown
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            gradient = QLinearGradient(QPointF(0, 0), QPointF(0, rect.height()))
            gradient.setColorAt(0.0, QColor(255, 255, 255, 14))
            gradient.setColorAt(0.25, QColor(255, 255, 255, 8))
            gradient.setColorAt(1.0, QColor(255, 255, 255, 6))
            painter.setBrush(QColor(TOKENS.surface))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(rect, self._radius, self._radius)
            painter.setBrush(gradient)
            painter.setPen(QPen(QColor(255, 255, 255, 20), 1.0))
            painter.drawRoundedRect(rect, self._radius, self._radius)
            if self._focus_ring:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.focus), 1.5))
                ring = rect.adjusted(1.5, 1.5, -1.5, -1.5)
                painter.drawRoundedRect(ring, self._radius - 1.5, self._radius - 1.5)
        finally:
            painter.end()
