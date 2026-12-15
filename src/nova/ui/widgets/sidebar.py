"""The left sidebar: NOVA's mark and the four pages (Chat, Memory, Skills, Settings).

Full width shows icon and label; compact (narrow windows) shows icons only, with the
label as tooltip and accessible name. The current page is marked by a crimson bar and
text, not by colour alone.

Screen readers get each page button as a page tab with a selected state ("Chat, tab
item, selected"), not as a check box: Qt would report a checkable button as a check box,
so :class:`NavButtonAccessible` gives the right role.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QAccessible,
    QAccessibleActionInterface,
    QAccessibleInterface,
    QAccessibleStateChangeEvent,
    QColor,
    QEnterEvent,
    QFocusEvent,
    QKeyEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PySide6.QtWidgets import (
    QAbstractButton,
    QAccessibleWidget,
    QButtonGroup,
    QHBoxLayout,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from nova.ui import resources, theme
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.layout import PAGES, SIDEBAR_FULL_WIDTH, Page
from nova.ui.widgets.focus import is_keyboard_focus

NAV_HEIGHT = 42
NAV_KEYS = frozenset(
    {
        Qt.Key.Key_Up,
        Qt.Key.Key_Down,
        Qt.Key.Key_Left,
        Qt.Key.Key_Right,
        Qt.Key.Key_Home,
        Qt.Key.Key_End,
    }
)
ICON_SIZE = 20


class NavButton(QAbstractButton):
    def __init__(self, page: Page, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.page = page
        self._compact = False
        self._hover = False
        self.keyboard_focused = False
        self.setCheckable(True)
        self.setText(page.title)
        self.setAccessibleName(page.title)
        self.setAccessibleDescription(f"Open {page.title} ({page.shortcut})")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # clicks do not move focus
        self.setFixedHeight(NAV_HEIGHT)
        self.set_compact(False)
        self.toggled.connect(self._selection_changed)

    def _selection_changed(self, _checked: bool) -> None:
        # Screen readers follow a page tab's "selected" state (see NavButtonAccessible).
        changed = QAccessible.State()
        changed.selected = True
        QAccessible.updateAccessibility(QAccessibleStateChangeEvent(self, changed))

    @property
    def compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self.setToolTip(f"{self.page.title} ({self.page.shortcut})" if compact else "")
        self.update()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(NAV_HEIGHT if self._compact else SIDEBAR_FULL_WIDTH - 24, NAV_HEIGHT)

    def focusInEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = is_keyboard_focus(event)
        super().focusInEvent(event)

    def focusOutEvent(self, event: QFocusEvent) -> None:  # noqa: N802 - Qt API
        self.keyboard_focused = False
        super().focusOutEvent(event)

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802 - Qt API
        sidebar = self.parent()
        key = event.key()
        if isinstance(sidebar, Sidebar) and key in NAV_KEYS:
            if key in (Qt.Key.Key_Up, Qt.Key.Key_Left):
                sidebar.step_page(self.page.key, -1)
            elif key in (Qt.Key.Key_Down, Qt.Key.Key_Right):
                sidebar.step_page(self.page.key, +1)
            elif key == Qt.Key.Key_Home:
                sidebar.step_page(self.page.key, None)
            else:
                sidebar.step_page(self.page.key, None, to_end=True)
            event.accept()
            return
        super().keyPressEvent(event)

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
            active = self.isChecked()
            if active:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(225, 29, 72, 30))
                painter.drawRoundedRect(rect, 10, 10)
                painter.setBrush(QColor(TOKENS.accent))
                painter.drawRoundedRect(
                    QRectF(rect.left(), rect.top() + 10, 3, rect.height() - 20), 1.5, 1.5
                )
            elif self._hover:
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QColor(255, 255, 255, 12))
                painter.drawRoundedRect(rect, 10, 10)
            if self.hasFocus() and self.keyboard_focused:
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(QColor(TOKENS.focus), 1.5))
                painter.drawRoundedRect(rect, 10, 10)

            icon_color = (
                TOKENS.accent_bright
                if active
                else (TOKENS.text if self._hover else TOKENS.text_muted)
            )
            pixmap = resources.icon(self.page.icon, icon_color).pixmap(
                QSize(ICON_SIZE, ICON_SIZE), self.devicePixelRatioF()
            )
            top = (self.height() - ICON_SIZE) / 2
            left = (self.width() - ICON_SIZE) / 2 if self._compact else 14.0
            painter.drawPixmap(
                QRectF(left, top, ICON_SIZE, ICON_SIZE), pixmap, QRectF(pixmap.rect())
            )
            if not self._compact:
                painter.setPen(QColor(TOKENS.text if active or self._hover else TOKENS.text_muted))
                font = self.font()
                font.setWeight(font.Weight.DemiBold if active else font.Weight.Normal)
                painter.setFont(font)
                text_rect = QRectF(
                    left + ICON_SIZE + 12, 0, self.width() - left - ICON_SIZE - 16, self.height()
                )
                painter.drawText(
                    text_rect,
                    Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                    self.text(),
                )
        finally:
            painter.end()


class NavButtonAccessible(QAccessibleWidget):
    """What a screen reader gets for a :class:`NavButton`: a page tab, selected when its
    page is shown, that opens its page when pressed or selected (UI Automation's
    SelectionItem.Select presses a page tab that is not selected)."""

    def __init__(self, button: NavButton) -> None:
        super().__init__(button, QAccessible.Role.PageTab)
        self._button = button

    def state(self) -> QAccessible.State:
        state = super().state()
        state.selectable = True
        state.selected = self._button.isChecked()
        return state

    def actionNames(self) -> list[str]:  # noqa: N802 - Qt API
        return [QAccessibleActionInterface.pressAction(), *super().actionNames()]

    def doAction(self, actionName: str) -> None:  # noqa: N802, N803 - Qt API
        if actionName == QAccessibleActionInterface.pressAction():
            self._button.click()
        else:
            super().doAction(actionName)


def _accessible_for(key: str, obj: QObject) -> QAccessibleInterface | None:
    return NavButtonAccessible(obj) if isinstance(obj, NavButton) else None


QAccessible.installFactory(_accessible_for)  # once, when this module is first imported


class Sidebar(QWidget):
    page_selected = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("sidebar")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setAccessibleName("Navigation")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 18, 12, 16)
        layout.setSpacing(4)

        brand = QWidget(self)
        brand_row = QHBoxLayout(brand)
        brand_row.setContentsMargins(6, 0, 0, 18)
        brand_row.setSpacing(10)
        self.logo = QLabel(brand)
        self.logo.setPixmap(resources.app_icon().pixmap(QSize(28, 28), self.devicePixelRatioF()))
        self.logo.setAccessibleName("NOVA")
        self.wordmark = QLabel("NOVA", brand)
        font = theme.display_font(15, bold=True)
        font.setLetterSpacing(font.SpacingType.AbsoluteSpacing, 2.0)
        self.wordmark.setFont(font)
        brand_row.addWidget(self.logo)
        brand_row.addWidget(self.wordmark)
        brand_row.addStretch(1)
        layout.addWidget(brand)

        self.group = QButtonGroup(self)
        self.group.setExclusive(True)
        self.buttons: dict[str, NavButton] = {}
        for page in PAGES:
            button = NavButton(page, self)
            self.group.addButton(button)
            self.buttons[page.key] = button
            button.clicked.connect(lambda _=False, key=page.key: self.page_selected.emit(key))
            layout.addWidget(button)
        layout.addStretch(1)

        self.version = QLabel(self)
        self.version.setProperty("role", "faint")
        self.version.setAccessibleName("Version")
        layout.addWidget(self.version)
        self._compact = False

    @property
    def compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self.wordmark.setVisible(not compact)
        self.version.setVisible(not compact)
        for button in self.buttons.values():
            button.set_compact(compact)

    def select(self, key: str) -> None:
        """Mark ``key`` as the current page. Only its button is in the Tab order (a
        "roving" tab stop): Tab enters the sidebar on the current page, the arrow keys
        move between pages."""
        for page_key, button in self.buttons.items():
            current = page_key == key
            button.setChecked(current)
            button.setFocusPolicy(Qt.FocusPolicy.TabFocus if current else Qt.FocusPolicy.NoFocus)

    def step_page(self, from_key: str, step: int | None, *, to_end: bool = False) -> None:
        """Arrow keys (``step`` -1 or +1, wrapping), Home (``step`` None) and End
        (``to_end``): open that page and keep keyboard focus in the sidebar."""
        keys = list(self.buttons)
        if to_end:
            target = keys[-1]
        elif step is None:
            target = keys[0]
        else:
            target = keys[(keys.index(from_key) + step) % len(keys)]
        self.page_selected.emit(target)
        self.buttons[target].setFocus(Qt.FocusReason.TabFocusReason)

    def set_version(self, text: str) -> None:
        self.version.setText(text)
