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
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, False)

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
        finally:
            painter.end()
