"""The main window: pages, responsive layout, close behaviour and saved geometry."""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QShortcut
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from nova.ui import resources
from nova.ui.main_window import MIN_SIZE, WINDOW_TITLE, MainWindow
from nova.ui.tray import HIDE_TEXT, QUIT_TEXT, SHOW_TEXT, Tray
from nova.ui.viewmodels.layout import (
    PAGES,
    SIDEBAR_COMPACT_WIDTH,
    SIDEBAR_FULL_WIDTH,
    STATUS_NARROW_WIDTH,
    STATUS_WIDE_WIDTH,
    LayoutMode,
)
from nova.ui.widgets.pages import MEMORY_NOTICE, SKILLS_NOTICE, PlaceholderPage
from tests.gui.fakes import FakeBackend
from tests.ui.snapshots import snapshot


def make_window(backend: FakeBackend) -> MainWindow:
    window = MainWindow(backend)
    window.show()
    QApplication.processEvents()
    return window


@pytest.fixture
def window(qapp: QApplication) -> Iterator[MainWindow]:
    win = make_window(FakeBackend())
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


def resize(window: MainWindow, width: int, height: int = 800) -> None:
    window.resize(width, height)
    QApplication.processEvents()


def test_window_basics(window: MainWindow) -> None:
    assert window.windowTitle() == WINDOW_TITLE
    assert window.minimumSize() == MIN_SIZE
    assert window.current_page == "chat"
    assert window.sidebar.buttons["chat"].isChecked()
    assert window.header.title.text() == "Chat"


def test_page_icons_are_in_the_vendored_set() -> None:
    assert {p.icon for p in PAGES} <= resources.ICON_NAMES


@pytest.mark.parametrize("page", PAGES, ids=lambda p: p.key)
def test_every_page_can_be_opened_from_the_sidebar(window: MainWindow, page: object) -> None:
    key = page.key  # type: ignore[attr-defined]
    button = window.sidebar.buttons[key]
    QTest.mouseClick(button, Qt.MouseButton.LeftButton)
    assert window.current_page == key
    assert button.isChecked()
    assert window.header.title.text() == button.page.title
    assert button.accessibleName() == button.page.title


def test_keyboard_shortcuts_open_pages(window: MainWindow) -> None:
    shortcuts = {s.key().toString(): s for s in window.findChildren(QShortcut)}
    for page in PAGES:
        shortcuts[page.shortcut].activated.emit()
        assert window.current_page == page.key


def test_future_features_say_so_plainly(window: MainWindow) -> None:
    memory = window.pages["memory"]
    skills = window.pages["skills"]
    assert isinstance(memory, PlaceholderPage)
    assert isinstance(skills, PlaceholderPage)
    assert memory.notice.text() == MEMORY_NOTICE
    assert "does not learn or store memories yet" in MEMORY_NOTICE
    assert skills.notice.text() == SKILLS_NOTICE


def test_live_status_reaches_every_part(window: MainWindow) -> None:
    window.apply_status(snapshot())
    assert window.chat_page.headline.text() == "Ready"
    assert window.status_panel.headline.text() == "Ready"
    assert window.sidebar.version.text() == "NOVA 2.0 · 0.1.0"


def test_wide_layout_has_three_columns(window: MainWindow) -> None:
    resize(window, 1600)
    assert window.layout_spec.mode is LayoutMode.WIDE
    assert not window.sidebar.compact
    assert window.sidebar.width() == SIDEBAR_FULL_WIDTH
    assert window.status_holder.isVisible()
    assert window.status_panel.parent() is window.status_holder
    assert window.status_holder.width() == STATUS_WIDE_WIDTH + 16
    assert not window.header.status_toggle.isVisible()


def test_medium_layout_panel_is_narrower_and_collapsible(window: MainWindow) -> None:
    resize(window, 1280)
    assert window.layout_spec.mode is LayoutMode.MEDIUM
    assert window.status_holder.width() == STATUS_NARROW_WIDTH + 16
    toggle = window.header.status_toggle
    assert toggle.isVisible()
    assert toggle.accessibleName() == "Hide system status"
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert not window.status_holder.isVisible()
    assert not window.status_shown
    assert toggle.accessibleName() == "Show system status"
    QTest.mouseClick(toggle, Qt.MouseButton.LeftButton)
    assert window.status_holder.isVisible()


def test_compact_layout_icon_sidebar_and_drawer(window: MainWindow) -> None:
    resize(window, 1000, 700)
    assert window.layout_spec.mode is LayoutMode.COMPACT
    assert window.sidebar.compact
    assert window.sidebar.width() == SIDEBAR_COMPACT_WIDTH
    assert not window.sidebar.wordmark.isVisible()
    assert window.sidebar.buttons["chat"].toolTip() == "Chat (Ctrl+1)"
    assert not window.status_panel.isVisible()  # the drawer starts closed

    QTest.mouseClick(window.header.status_toggle, Qt.MouseButton.LeftButton)
    panel = window.status_panel
    assert panel.isVisible()
    assert panel.parent() is window.root
    assert panel.close_button.isVisible()
    geometry = panel.geometry()
    assert geometry.right() <= window.root.width()
    assert geometry.left() > window.sidebar.width()
    assert geometry.height() > 0

    QTest.keyClick(window, Qt.Key.Key_Escape)
    QApplication.processEvents()
    if panel.isVisible():  # offscreen shortcuts need an active window; call the slot
        window.close_drawer()
    assert not panel.isVisible()

    window.toggle_status()
    QTest.mouseClick(panel.close_button, Qt.MouseButton.LeftButton)
    assert not panel.isVisible()


def test_growing_again_docks_the_panel(window: MainWindow) -> None:
    resize(window, 1000, 700)
    window.toggle_status()
    resize(window, 1600)
    assert window.status_panel.parent() is window.status_holder
    assert window.status_panel.isVisible()
    assert not window.status_panel.close_button.isVisible()
    assert window.status_panel.graphicsEffect() is None


def test_the_minimum_size_is_enforced(window: MainWindow) -> None:
    resize(window, 700, 400)
    assert window.width() >= MIN_SIZE.width()
    assert window.height() >= MIN_SIZE.height()


def test_geometry_is_saved_on_close_and_restored(qapp: QApplication) -> None:
    backend = FakeBackend()
    first = make_window(backend)
    first.resize(1234, 777)
    first.move(QPoint(40, 50))
    QApplication.processEvents()
    first.close()
    first.deleteLater()
    assert backend.window_state is not None
    assert 0 < len(backend.window_state) < 8192
    second = make_window(backend)
    try:
        assert (second.width(), second.height()) == (1234, 777)
    finally:
        second.close()
        second.deleteLater()


@pytest.mark.parametrize("state", ["not base64 at all !!!", "AAAA", "ünïcode", ""])
def test_unusable_saved_geometry_falls_back_to_defaults(qapp: QApplication, state: str) -> None:
    backend = FakeBackend()
    backend.window_state = state
    win = make_window(backend)
    try:
        assert win.width() >= MIN_SIZE.width()
        assert win.height() >= MIN_SIZE.height()
    finally:
        win.close()
        win.deleteLater()


def test_close_emits_closed_and_never_hides_to_the_tray(window: MainWindow) -> None:
    closed: list[bool] = []
    window.closed.connect(lambda: closed.append(True))
    assert window.close()
    assert closed == [True]
    assert not window.isVisible()


def test_tray_show_hide_and_quit(window: MainWindow) -> None:
    quits: list[bool] = []
    tray = Tray(window, lambda: quits.append(True))
    assert isinstance(Tray.available(), bool)
    texts = [a.text() for a in tray.menu.actions() if not a.isSeparator()]
    assert texts == [HIDE_TEXT, QUIT_TEXT]

    tray.toggle_window()
    assert not window.isVisible()
    assert tray.toggle_action.text() == SHOW_TEXT
    tray.toggle_window()
    assert window.isVisible()
    assert tray.toggle_action.text() == HIDE_TEXT

    tray._on_activated(tray.icon.ActivationReason.Trigger)  # pyright: ignore[reportPrivateUsage]
    assert not window.isVisible()
    tray._on_activated(tray.icon.ActivationReason.Context)  # pyright: ignore[reportPrivateUsage]
    assert not window.isVisible()  # right-click opens the menu only

    tray.quit_action.trigger()
    assert quits == [True]
    tray.hide()
