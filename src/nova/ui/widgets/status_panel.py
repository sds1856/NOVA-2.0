"""The system status panel. Every value comes from a real status snapshot, mapped by
``viewmodels.status_panel`` (no Qt).

Repaints: a snapshot arrives every second, but a row changes its widgets only when its
own text or tone changed, so an unchanged NOVA repaints nothing. While the panel is
hidden (collapsed, or the drawer is closed) Qt repaints nothing at all.
"""

from __future__ import annotations

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nova.ui import theme
from nova.ui.contracts import StatusSnapshot
from nova.ui.theme import TOKENS, scroll_focus_style
from nova.ui.viewmodels.status_panel import (
    StatusPanelModel,
    StatusRow,
    StatusSection,
    Tone,
    status_panel_model,
)
from nova.ui.widgets.glass import GlassPanel
from nova.ui.widgets.icon_button import IconButton

TONE_COLORS = {
    Tone.OK: TOKENS.ok,
    Tone.WARNING: TOKENS.warning,
    Tone.ERROR: TOKENS.error,
    Tone.PENDING: TOKENS.text_faint,
    Tone.NEUTRAL: TOKENS.text_faint,
}
# A problem's reason is shown under its row; other details are a tooltip.
INLINE_DETAIL = frozenset({Tone.WARNING, Tone.ERROR})


class ToneDot(QWidget):
    """A small status dot: filled for a known state, a ring while waiting. Never the
    only signal: the row's text says the same."""

    def __init__(self, size: int, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._tone = Tone.PENDING
        self.setFixedSize(QSize(size, size))

    @property
    def tone(self) -> Tone:
        return self._tone

    def set_tone(self, tone: Tone) -> None:
        if tone is not self._tone:
            self._tone = tone
            self.update()

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            color = QColor(TONE_COLORS[self._tone])
            rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -1.5)
            if self._tone is Tone.PENDING:
                painter.setPen(QPen(color, 1.5))
                painter.setBrush(Qt.BrushStyle.NoBrush)
            else:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(color)
            painter.drawEllipse(rect)
        finally:
            painter.end()


def _set_text(label: QLabel, text: str) -> None:
    if label.text() != text:
        label.setText(text)


class StatusRowWidget(QWidget):
    def __init__(self, row: StatusRow, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = row.key
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 3, 0, 3)
        grid.setHorizontalSpacing(9)
        grid.setVerticalSpacing(2)
        self.dot = ToneDot(9, self)
        self.label = QLabel(self)
        self.label.setProperty("role", "muted")
        self.value = QLabel(self)
        self.value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.value.setTextFormat(Qt.TextFormat.PlainText)
        # Wrapping (instead of a minimum width) means a long value can never be cut off,
        # even in the narrow panel at 200 % scale.
        self.value.setWordWrap(True)
        self.label.setWordWrap(True)
        self.detail = QLabel(self)
        self.detail.setProperty("role", "faint")
        self.detail.setWordWrap(True)
        self.detail.setTextFormat(Qt.TextFormat.PlainText)
        self.label.setTextFormat(Qt.TextFormat.PlainText)
        grid.addWidget(self.dot, 0, 0, Qt.AlignmentFlag.AlignVCenter)
        grid.addWidget(self.label, 0, 1)
        grid.addWidget(self.value, 0, 2)
        grid.addWidget(self.detail, 1, 1, 1, 2)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(2, 1)
        self._row: StatusRow | None = None
        self.apply(row)

    @property
    def row(self) -> StatusRow:
        if self._row is None:  # pragma: no cover - set in __init__
            raise RuntimeError("row not applied")
        return self._row

    def apply(self, row: StatusRow) -> bool:
        """Show ``row``; returns False (and touches nothing) if nothing changed."""
        if row == self._row:
            return False
        self._row = row
        self.dot.set_tone(row.tone)
        _set_text(self.label, row.label)
        _set_text(self.value, row.value)
        inline = bool(row.detail) and row.tone in INLINE_DETAIL
        _set_text(self.detail, row.detail if inline else "")
        self.detail.setVisible(inline)
        tooltip = row.detail if row.detail and not inline else ""
        if self.toolTip() != tooltip:
            self.setToolTip(tooltip)
        if self.accessibleName() != row.accessible_text:
            self.setAccessibleName(row.accessible_text)
        return True


class StatusSectionWidget(QWidget):
    def __init__(self, section: StatusSection, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.key = section.key
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(0)
        self.title = QLabel(section.title.upper(), self)
        self.title.setProperty("role", "faint")
        title_font = theme.ui_font()
        title_font.setPointSizeF(title_font.pointSizeF() * 0.8)
        title_font.setLetterSpacing(title_font.SpacingType.AbsoluteSpacing, 1.0)
        self.title.setFont(title_font)
        self.title.setContentsMargins(0, 0, 0, 4)
        self.setAccessibleName(section.title)
        self._layout.addWidget(self.title)
        self.rows: dict[str, StatusRowWidget] = {}
        self.apply(section)

    def apply(self, section: StatusSection) -> int:
        """Show ``section``; returns how many rows changed."""
        keys = [row.key for row in section.rows]
        if keys != list(self.rows):
            for widget in self.rows.values():
                self._layout.removeWidget(widget)
                widget.deleteLater()
            self.rows = {}
            for row in section.rows:
                widget = StatusRowWidget(row, self)
                self.rows[row.key] = widget
                self._layout.addWidget(widget)
            return len(section.rows)
        return sum(self.rows[row.key].apply(row) for row in section.rows)


class StatusPanel(GlassPanel):
    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAccessibleName("System status")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 18, 14, 16)
        layout.setSpacing(10)

        top = QWidget(self)
        row = QHBoxLayout(top)
        row.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel("System status", top)
        self.title.setFont(theme.display_font(12, bold=True))
        self.close_button = IconButton("x", "Close system status", top, size=30)
        row.addWidget(self.title)
        row.addStretch(1)
        row.addWidget(self.close_button)
        layout.addWidget(top)

        # The headline: the same words as the chat page, with its tone.
        summary = QWidget(self)
        summary_row = QHBoxLayout(summary)
        summary_row.setContentsMargins(0, 0, 0, 0)
        summary_row.setSpacing(10)
        self.headline_dot = ToneDot(12, summary)
        texts = QVBoxLayout()
        texts.setSpacing(2)
        self.headline = QLabel(summary)
        self.headline.setFont(theme.display_font(13))
        self.headline.setAccessibleName("Core status")
        self.detail = QLabel(summary)
        self.detail.setProperty("role", "muted")
        self.detail.setWordWrap(True)
        self.detail.setAccessibleName("Core status detail")
        texts.addWidget(self.headline)
        texts.addWidget(self.detail)
        summary_row.addWidget(self.headline_dot, 0, Qt.AlignmentFlag.AlignTop)
        summary_row.addLayout(texts, 1)
        layout.addWidget(summary)

        divider = QFrame(self)
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background: {TOKENS.divider};")
        layout.addWidget(divider)

        self.scroller = QScrollArea(self)
        self.scroller.setWidgetResizable(True)
        self.scroller.setFrameShape(QFrame.Shape.NoFrame)
        self.scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroller.setStyleSheet(
            "QScrollArea, QScrollArea > QWidget > QWidget { background: transparent; }"
            + scroll_focus_style()
        )
        self.scroller.viewport().setAutoFillBackground(False)
        # Tab reaches the rows (arrow keys and Page Up/Down then scroll); a click does not.
        self.scroller.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        self.scroller.setAccessibleName("System status details")
        self.body = QWidget()
        self.body.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        self._body_layout = QVBoxLayout(self.body)
        self._body_layout.setContentsMargins(0, 0, 6, 0)
        self._body_layout.setSpacing(16)
        self.sections: dict[str, StatusSectionWidget] = {}
        self._body_layout.addStretch(1)
        self.scroller.setWidget(self.body)
        layout.addWidget(self.scroller, 1)

        self._model: StatusPanelModel | None = None
        self.set_drawer(False)
        self.apply_status(None)

    def set_drawer(self, drawer: bool) -> None:
        """As a drawer the panel has its own close button."""
        self.close_button.setVisible(drawer)

    @property
    def model(self) -> StatusPanelModel:
        if self._model is None:  # pragma: no cover - set in __init__
            raise RuntimeError("status not applied")
        return self._model

    def row(self, key: str) -> StatusRowWidget:
        for section in self.sections.values():
            if key in section.rows:
                return section.rows[key]
        raise KeyError(key)

    def apply_status(self, snapshot: StatusSnapshot | None) -> int:
        """Show ``snapshot``; returns how many rows changed (0: nothing was touched)."""
        model = status_panel_model(snapshot)
        if model == self._model:
            return 0
        self._model = model
        _set_text(self.headline, model.headline.title)
        _set_text(self.detail, model.headline.detail)
        self.headline_dot.set_tone(model.tone)
        changed = 0
        for section in model.sections:
            widget = self.sections.get(section.key)
            if widget is None:
                widget = StatusSectionWidget(section, self.body)
                self.sections[section.key] = widget
                self._body_layout.insertWidget(self._body_layout.count() - 1, widget)
                changed += len(section.rows)
            else:
                changed += widget.apply(section)
        return changed
