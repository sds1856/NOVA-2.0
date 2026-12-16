"""The NOVA main window: a native Windows frame around NOVA's own dark content.

Windows draws the title bar and the minimise, maximise and close buttons (snap layouts,
accessibility and scaling stay native); ``nova.ui.platform`` asks for a dark title bar.

* Closing the window quits NOVA (ADR-0006): it never hides itself on close.
* Size, position and maximised state are saved in NOVA's database (``ui:`` keys) through
  the backend, never in the Windows registry (``QSettings``).
* The layout follows ``viewmodels.layout``: three columns when wide, a collapsible
  narrower status panel when medium, icon-only sidebar and a status drawer when narrow.
"""

from __future__ import annotations

import logging

from PySide6.QtCore import QByteArray, QEvent, QSize, Qt, Signal
from PySide6.QtGui import QCloseEvent, QColor, QKeySequence, QResizeEvent, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QMainWindow,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nova.ui import platform, resources
from nova.ui.contracts import Backend, StatusSnapshot
from nova.ui.theme import TOKENS
from nova.ui.viewmodels.layout import (
    MIN_WINDOW_HEIGHT,
    MIN_WINDOW_WIDTH,
    PAGES,
    LayoutSpec,
    StatusPlacement,
    layout_for_width,
)
from nova.ui.viewmodels.orb import resolve_reduced_motion
from nova.ui.widgets.header import Header
from nova.ui.widgets.pages import (
    MEMORY_NOTICE,
    SKILLS_NOTICE,
    ChatPage,
    PlaceholderPage,
)
from nova.ui.widgets.settings_page import SettingsPage
from nova.ui.widgets.sidebar import Sidebar
from nova.ui.widgets.status_panel import StatusPanel

logger = logging.getLogger("nova.ui")

WINDOW_TITLE = "NOVA"
MIN_SIZE = QSize(MIN_WINDOW_WIDTH, MIN_WINDOW_HEIGHT)
DEFAULT_SIZE = QSize(1440, 900)
DEFAULT_SCREEN_FRACTION = 0.9
DRAWER_MARGIN = 12
PANEL_GAP = 16


def _drawer_shadow(parent: QWidget) -> QGraphicsDropShadowEffect:
    shadow = QGraphicsDropShadowEffect(parent)
    shadow.setBlurRadius(48)
    shadow.setOffset(0, 8)
    shadow.setColor(QColor(0, 0, 0, 200))
    return shadow


class MainWindow(QMainWindow):
    closed = Signal()
    preferences_changed = Signal(object)  # UiPreferences, after a successful save

    def __init__(self, backend: Backend) -> None:
        super().__init__()
        self._backend = backend
        self.setWindowTitle(WINDOW_TITLE)
        self.setWindowIcon(resources.app_icon())
        self.setMinimumSize(MIN_SIZE)

        self.root = QWidget(self)
        self.root.setObjectName("novaRoot")
        row = QHBoxLayout(self.root)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)

        self.sidebar = Sidebar(self.root)
        self.sidebar.setStyleSheet(
            f"QWidget#sidebar {{ background: {TOKENS.surface}; "
            f"border-right: 1px solid {TOKENS.divider}; }}"
        )
        row.addWidget(self.sidebar)

        content = QWidget(self.root)
        column = QVBoxLayout(content)
        column.setContentsMargins(28, 18, 28, 24)
        column.setSpacing(12)
        self.header = Header(content)
        self.stack = QStackedWidget(content)
        self.chat_page = ChatPage(backend, self.stack)
        self.settings_page = SettingsPage(backend, self.stack)
        self.pages: dict[str, QWidget] = {
            "chat": self.chat_page,
            "memory": PlaceholderPage("Memory", "brain", MEMORY_NOTICE, self.stack),
            "skills": PlaceholderPage("Skills", "puzzle", SKILLS_NOTICE, self.stack),
            "settings": self.settings_page,
        }
        for page in self.pages.values():
            self.stack.addWidget(page)
        column.addWidget(self.header)
        column.addWidget(self.stack, 1)
        row.addWidget(content, 1)

        self.status_holder = QWidget(self.root)
        holder = QVBoxLayout(self.status_holder)
        holder.setContentsMargins(0, PANEL_GAP, PANEL_GAP, PANEL_GAP)
        self.status_panel = StatusPanel(self.status_holder)
        holder.addWidget(self.status_panel)
        row.addWidget(self.status_holder)
        self.setCentralWidget(self.root)

        self.sidebar.page_selected.connect(self.show_page)
        self.settings_page.preferences_changed.connect(self._on_preferences_changed)
        self.header.status_toggle.clicked.connect(self.toggle_status)
        self.status_panel.close_button.clicked.connect(self.close_drawer)
        for page in PAGES:
            shortcut = QShortcut(QKeySequence(page.shortcut), self)
            shortcut.activated.connect(lambda key=page.key: self._open_by_shortcut(key))
        escape = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        escape.activated.connect(self.close_drawer)

        self._status_collapsed = False  # medium layout: the user hid the panel
        self._drawer_open = False  # compact layout: the drawer is showing
        self._spec: LayoutSpec | None = None
        self._last_sequence = 0
        self.show_page("chat")
        self._restore_geometry()
        self.apply_layout(layout_for_width(self.width()))
        self.apply_status(None)
        self.refresh_motion()
        self.chat_page.focus_input()  # type straight away

    # ------------------------------------------------------------------ pages, status

    @property
    def current_page(self) -> str:
        current = self.stack.currentWidget()
        return next(key for key, page in self.pages.items() if page is current)

    def show_page(self, key: str) -> None:
        page = self.pages[key]
        self.stack.setCurrentWidget(page)
        self.sidebar.select(key)
        self.header.title.setText(next(p.title for p in PAGES if p.key == key))
        focused = QApplication.focusWidget()
        if focused is not None and self.isAncestorOf(focused) and not focused.isVisible():
            # Focus was on the page just hidden: keystrokes must never go to a hidden
            # field. The sidebar button of the new page takes it (Tab goes on from there).
            self.sidebar.buttons[key].setFocus(Qt.FocusReason.OtherFocusReason)

    def _open_by_shortcut(self, key: str) -> None:
        self.show_page(key)
        self.focus_page(key, Qt.FocusReason.ShortcutFocusReason)

    def focus_page(self, key: str, reason: Qt.FocusReason) -> None:
        """Put keyboard focus where work on a page starts: the message field, the first
        setting, or the placeholder page itself (a screen reader then reads its notice)."""
        page = self.pages[key]
        current = QApplication.focusWidget()
        if current is not None and (current is page or page.isAncestorOf(current)):
            # Qt may already have moved focus here when the old page was hidden; focus
            # again with this reason so keyboard users get their focus ring.
            current.clearFocus()
        if key == "chat":
            self.chat_page.focus_input(reason)
        elif key == "settings":
            self.settings_page.focus_first(reason)
        else:
            page.setFocus(reason)

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        """Show a snapshot. One older than the last shown is ignored: the start-up
        snapshot and live ones can arrive in either order, and status never goes back."""
        if snapshot is not None:
            if snapshot.sequence < self._last_sequence:
                return
            self._last_sequence = snapshot.sequence
        self.chat_page.apply_status(snapshot)
        self.status_panel.apply_status(snapshot)
        self.settings_page.apply_status(snapshot)
        if snapshot is not None:
            self.sidebar.set_version(f"{snapshot.app_name} · {snapshot.version}")

    # ------------------------------------------------------------------ motion

    @property
    def reduced_motion(self) -> bool:
        return resolve_reduced_motion(
            self._backend.preferences().reduce_motion, platform.system_prefers_reduced_motion()
        )

    def refresh_motion(self) -> None:
        """Apply NOVA's reduce_motion setting and Windows' animation setting (checked
        again whenever the window is activated, so a change in Windows is picked up)."""
        system = platform.system_prefers_reduced_motion()
        preference = self._backend.preferences().reduce_motion
        self.chat_page.set_reduced_motion(resolve_reduced_motion(preference, system))
        self.settings_page.set_system_motion(system)

    def _on_preferences_changed(self, preferences: object) -> None:
        """A preference was saved in Settings: apply motion now; the application shell
        adds or removes the tray icon."""
        self.refresh_motion()
        self.preferences_changed.emit(preferences)

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802 - Qt API
        super().changeEvent(event)
        if event.type() is QEvent.Type.ActivationChange and self.isActiveWindow():
            self.refresh_motion()

    # ------------------------------------------------------------------ layout

    @property
    def layout_spec(self) -> LayoutSpec:
        if self._spec is None:
            raise RuntimeError("layout not applied yet")
        return self._spec

    @property
    def status_shown(self) -> bool:
        """True if the status panel is showing (docked, or as an open drawer)."""
        return self._status_shown(self.layout_spec)

    def apply_layout(self, spec: LayoutSpec) -> None:
        previous = self._spec
        self._spec = spec
        if previous is None or previous.mode is not spec.mode:
            logger.debug("Window layout: %s", spec.mode)
            self._drawer_open = False
        self.sidebar.set_compact(spec.sidebar_compact)
        self.sidebar.setFixedWidth(spec.sidebar_width)
        self.header.status_toggle.setVisible(spec.status_collapsible)
        if spec.status_placement is StatusPlacement.DOCKED:
            self._dock_status(spec)
        else:
            self._float_status(spec)
        self.header.set_status_shown(self._status_shown(spec))

    def _status_shown(self, spec: LayoutSpec) -> bool:
        if spec.status_placement is StatusPlacement.DRAWER:
            return self._drawer_open
        return not (spec.status_collapsible and self._status_collapsed)

    def _dock_status(self, spec: LayoutSpec) -> None:
        holder_layout = self.status_holder.layout()
        if self.status_panel.parent() is not self.status_holder and holder_layout is not None:
            self.status_panel.setParent(self.status_holder)
            holder_layout.addWidget(self.status_panel)
        self.status_panel.set_drawer(False)
        self.status_panel.setGraphicsEffect(None)  # type: ignore[arg-type]
        self.status_panel.setMinimumWidth(0)
        self.status_panel.setMaximumWidth(16777215)
        self.status_panel.show()
        self.status_holder.setFixedWidth(spec.status_width + PANEL_GAP)
        self.status_holder.setVisible(self._status_shown(spec))

    def _float_status(self, spec: LayoutSpec) -> None:
        self.status_holder.hide()
        if self.status_panel.parent() is not self.root:
            self.status_panel.setParent(self.root)
        self.status_panel.set_drawer(True)
        self.status_panel.setGraphicsEffect(_drawer_shadow(self.status_panel))
        self.status_panel.setFixedWidth(spec.status_width)
        self._position_drawer()
        self.status_panel.setVisible(self._drawer_open)
        if self._drawer_open:
            self.status_panel.raise_()

    def _position_drawer(self) -> None:
        width = self.status_panel.width()
        self.status_panel.setGeometry(
            self.root.width() - width - DRAWER_MARGIN,
            DRAWER_MARGIN,
            width,
            max(self.root.height() - 2 * DRAWER_MARGIN, 0),
        )

    def toggle_status(self) -> None:
        spec = self.layout_spec
        if spec.status_placement is StatusPlacement.DRAWER:
            self._drawer_open = not self._drawer_open
        elif spec.status_collapsible:
            self._status_collapsed = not self._status_collapsed
        self.apply_layout(spec)
        keyboard = self.header.status_toggle.keyboard_focused
        if keyboard and self._drawer_open and spec.status_placement is StatusPlacement.DRAWER:
            # Keyboard users land inside the drawer (Esc or its close button leaves it).
            self.status_panel.close_button.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def close_drawer(self) -> None:
        if self._drawer_open:
            keyboard = self.status_panel.close_button.keyboard_focused
            self._drawer_open = False
            self.apply_layout(self.layout_spec)
            if keyboard:
                self.header.status_toggle.setFocus(Qt.FocusReason.ShortcutFocusReason)

    def resizeEvent(self, event: QResizeEvent) -> None:  # noqa: N802 - Qt API
        super().resizeEvent(event)
        spec = layout_for_width(event.size().width())
        if self._spec is None or spec != self._spec:
            self.apply_layout(spec)
        elif spec.status_placement is StatusPlacement.DRAWER:
            self._position_drawer()

    # ------------------------------------------------------------------ geometry

    def _default_size(self) -> None:
        available = self.screen().availableGeometry().size() * DEFAULT_SCREEN_FRACTION
        self.resize(QSize(DEFAULT_SIZE).boundedTo(available).expandedTo(MIN_SIZE))

    def _restore_geometry(self) -> None:
        state = self._backend.load_window_state()
        if state:
            try:
                data = QByteArray.fromBase64(state.encode("ascii"))
            except UnicodeEncodeError:
                data = QByteArray()
            if not data.isEmpty() and self.restoreGeometry(data):
                return
            logger.info("Saved window position could not be used; using the default size")
        self._default_size()

    def save_geometry(self) -> None:
        state = bytes(self.saveGeometry().toBase64().data()).decode("ascii")
        self._backend.save_window_state(state)

    def closeEvent(self, event: QCloseEvent) -> None:  # noqa: N802 - Qt API
        self.save_geometry()
        self.chat_page.shutdown()  # stop listening; the history stays saved
        event.accept()  # closing quits NOVA; it never hides to the tray
        self.closed.emit()
        super().closeEvent(event)
