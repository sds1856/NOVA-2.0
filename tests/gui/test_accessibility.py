"""Keyboard navigation, focus order, accessible names, focus rings and screen-reader
announcements across Chat, Memory, Skills and Settings (M4.9)."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QAbstractButton, QApplication, QLabel, QWidget

from nova import app
from nova.core.health import ServiceState
from nova.core.redaction import REDACTOR
from nova.ui import platform
from nova.ui.contracts import Health, Phase
from nova.ui.main_window import MainWindow
from nova.ui.viewmodels.chat import VOICE_NOTICE
from nova.ui.widgets import announce as announce_module
from nova.ui.widgets.pages import PlaceholderPage
from tests.gui.fakes import FakeBackend
from tests.gui.test_chat import answer, send
from tests.gui.test_settings import real_backend, start
from tests.ui.test_status_panel_model import all_services, running

TAB = Qt.Key.Key_Tab
BACKTAB = Qt.Key.Key_Backtab
CTRL = Qt.KeyboardModifier.ControlModifier
VOICE = "Voice input (not available yet)"


def make_window(backend: FakeBackend, width: int = 1600, height: int = 900) -> MainWindow:
    win = MainWindow(backend)
    win.resize(width, height)
    win.show()
    win.activateWindow()
    QApplication.processEvents()
    return win


@pytest.fixture(autouse=True)
def _still(monkeypatch: pytest.MonkeyPatch) -> None:  # pyright: ignore[reportUnusedFunction]
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)


@pytest.fixture
def window(qapp: QApplication) -> Iterator[MainWindow]:
    win = make_window(FakeBackend(running()))
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


@pytest.fixture
def announced() -> Iterator[list[tuple[str, bool]]]:
    heard: list[tuple[str, bool]] = []
    stop = announce_module.watch_announcements(lambda text, loud: heard.append((text, loud)))
    yield heard
    stop()


def focused() -> QWidget:
    widget = QApplication.focusWidget()
    assert widget is not None
    return widget


def press(key: Qt.Key, modifier: Qt.KeyboardModifier = Qt.KeyboardModifier.NoModifier) -> None:
    QTest.keyClick(focused(), key, modifier)
    QApplication.processEvents()


def cycle(key: Qt.Key = TAB, limit: int = 30) -> list[str]:
    """Press Tab (or Shift+Tab) until focus comes back; the accessible names in order."""
    start = focused()
    names: list[str] = []
    for _ in range(limit):
        press(key)
        widget = focused()
        assert widget.isVisible(), f"focus went to a hidden widget: {widget!r}"
        names.append(widget.accessibleName())
        if widget is start:
            return names
    raise AssertionError(f"Tab never came back: {names}")


def shortcut(window: MainWindow, number: int) -> None:
    QTest.keyClick(window, getattr(Qt.Key, f"Key_{number}"), CTRL)
    QApplication.processEvents()


# ---------------------------------------------------------------- focus order

# The AI services card with the fake backend: Alpha AI is on with a key, Beta AI is off
# without one (so its Remove key and Check key buttons are disabled and skipped).
AI_SERVICE_CONTROLS = [
    "Use Alpha AI",
    "Alpha AI API key",
    "Save the Alpha AI key",
    "Remove the Alpha AI key",
    "Check the Alpha AI key",
    "Alpha AI model",
    "Save the Alpha AI model",
    "Use Beta AI",
    "Beta AI API key",
    "Save the Beta AI key",
    "Beta AI model",
    "Save the Beta AI model",
]


@pytest.mark.parametrize(
    ("number", "first", "order"),
    [
        (
            1,
            "Message",
            ["System status details", "Chat", "New chat", "Conversation history", VOICE, "Message"],
        ),
        (2, "Memory", ["System status details", "Memory", "Memory"]),
        (3, "Skills", ["System status details", "Skills", "Skills"]),
        (
            4,
            "Reduce motion: System",
            [
                *AI_SERVICE_CONTROLS,
                "System status details",
                "Settings",
                "Settings sections",
                "Reduce motion: System",
            ],
        ),
    ],
)  # fmt: skip
def test_every_page_has_a_complete_tab_cycle(
    window: MainWindow, number: int, first: str, order: list[str]
) -> None:
    shortcut(window, number)
    assert focused().accessibleName() == first
    assert cycle() == order
    assert cycle(BACKTAB) == [*reversed(order[:-1]), first]


def test_a_conversation_is_in_the_tab_order(window: MainWindow) -> None:
    send(window.chat_page, "Hello")
    window.chat_page.input_bar.editor.setPlainText("draft")  # Send is enabled
    names = cycle()
    assert names.index("Chat") < names.index("Conversation") < names.index("Message")


@pytest.mark.parametrize(
    ("width", "toggle"), [(1200, "Hide system status"), (1000, "Show system status")]
)
def test_narrower_layouts_add_the_status_button_after_the_sidebar(
    qapp: QApplication, width: int, toggle: str
) -> None:
    win = make_window(FakeBackend(running()), width)
    try:
        names = cycle()
        assert names.index("Chat") + 1 == names.index(toggle)
        if width < 1100:
            assert "System status details" not in names  # the closed drawer is skipped
    finally:
        win.close()


def test_every_focusable_widget_has_an_accessible_name(window: MainWindow) -> None:
    for key in ("chat", "memory", "skills", "settings"):
        window.show_page(key)
        QApplication.processEvents()
        for widget in window.findChildren(QWidget):
            if widget.isVisibleTo(window) and widget.focusPolicy() & Qt.FocusPolicy.TabFocus:
                assert widget.accessibleName().strip(), (key, widget)


def test_every_button_has_an_accessible_name(window: MainWindow) -> None:
    for button in window.findChildren(QAbstractButton):
        assert button.accessibleName().strip() or button.text().strip(), button


# ---------------------------------------------------------------- sidebar


def test_only_the_current_page_is_a_tab_stop_in_the_sidebar(window: MainWindow) -> None:
    for key in ("memory", "settings", "chat"):
        window.show_page(key)
        stops = [
            k
            for k, b in window.sidebar.buttons.items()
            if b.focusPolicy() != Qt.FocusPolicy.NoFocus
        ]
        assert stops == [key]


def test_arrow_keys_home_and_end_move_through_the_pages(window: MainWindow) -> None:
    window.sidebar.buttons["chat"].setFocus(Qt.FocusReason.TabFocusReason)
    steps = [
        (Qt.Key.Key_Down, "memory"),
        (Qt.Key.Key_Right, "skills"),
        (Qt.Key.Key_Down, "settings"),
        (Qt.Key.Key_Down, "chat"),  # wraps
        (Qt.Key.Key_Up, "settings"),  # wraps back
        (Qt.Key.Key_Left, "skills"),
        (Qt.Key.Key_Home, "chat"),
        (Qt.Key.Key_End, "settings"),
    ]
    for key, page in steps:
        press(key)
        assert window.current_page == page
        assert focused() is window.sidebar.buttons[page]
        assert window.sidebar.buttons[page].keyboard_focused


# ---------------------------------------------------------------- shortcuts and focus


@pytest.mark.parametrize(
    ("number", "target"),
    [(1, "editor"), (2, "memory"), (3, "skills"), (4, "settings")],
)
def test_page_shortcuts_put_focus_where_work_starts(
    window: MainWindow, number: int, target: str
) -> None:
    shortcut(window, 4 if number == 1 else 1)
    shortcut(window, number)
    widget = focused()
    if target == "editor":
        assert widget is window.chat_page.input_bar.editor
    elif target == "settings":
        assert widget is window.settings_page.motion.segments["system"]
    else:
        assert widget is window.pages[target]


def test_focus_never_stays_on_a_hidden_page(window: MainWindow) -> None:
    assert focused() is window.chat_page.input_bar.editor
    for key in ("memory", "skills", "settings"):
        window.sidebar.buttons[key].click()  # a mouse user switching pages
        QApplication.processEvents()
        assert focused().isVisible()
        assert not window.chat_page.isAncestorOf(focused())


def test_placeholder_pages_read_their_notice_and_show_a_focus_ring(window: MainWindow) -> None:
    page = window.pages["memory"]
    assert isinstance(page, PlaceholderPage)
    assert page.accessibleDescription() == page.notice.text()
    shortcut(window, 2)
    assert page.card.focus_ring
    page.clearFocus()
    QApplication.processEvents()
    assert not page.card.focus_ring
    page.setFocus(Qt.FocusReason.MouseFocusReason)
    assert not page.card.focus_ring  # keyboard focus only


def test_scroll_areas_show_a_focus_outline(window: MainWindow) -> None:
    for scroller in (window.status_panel.scroller, window.settings_page.scroller):
        assert scroller.focusPolicy() == Qt.FocusPolicy.TabFocus
        assert "QScrollArea:focus" in scroller.styleSheet()


def test_escape_closes_the_status_drawer_and_returns_focus(qapp: QApplication) -> None:
    win = make_window(FakeBackend(running()), 1000)
    try:
        win.header.status_toggle.setFocus(Qt.FocusReason.TabFocusReason)
        press(Qt.Key.Key_Space)
        assert win.status_shown
        assert focused() is win.status_panel.close_button
        press(Qt.Key.Key_Escape)
        assert not win.status_shown
        assert focused() is win.header.status_toggle
    finally:
        win.close()


# ---------------------------------------------------------------- announcements


def test_a_finished_reply_is_announced_once_with_who_wrote_it(
    window: MainWindow, announced: list[tuple[str, bool]]
) -> None:
    send(window.chat_page, "one", then_idle=False)
    answer(window.chat_page, "Hel", "lo")
    assert announced.count(("Alpha AI: Hello", False)) == 1
    assert ("Alpha AI is writing...", False) in announced


def test_hints_are_announced(window: MainWindow, announced: list[tuple[str, bool]]) -> None:
    window.chat_page.input_bar.voice_button.click()
    assert (VOICE_NOTICE, False) in announced


def test_settings_results_are_announced_and_failures_are_assertive(
    window: MainWindow, announced: list[tuple[str, bool]]
) -> None:
    window.show_page("settings")
    window.settings_page.motion.segments["on"].click()
    assert announced[-1] == ("Saved.", False)
    backend = window.settings_page._backend  # pyright: ignore[reportPrivateUsage]
    assert isinstance(backend, FakeBackend)
    backend.fail_saves = True
    window.settings_page.motion.segments["off"].click()
    text, assertive = announced[-1]
    assert text.startswith("Could not save the setting")
    assert assertive


def test_a_change_of_health_is_announced_once(
    window: MainWindow, announced: list[tuple[str, bool]]
) -> None:
    window.apply_status(running(sequence=4))  # Starting -> Ready: announced
    assert [text for text, _ in announced] == [
        "NOVA: Ready. All services OK · 1 of 1 module running"
    ]
    announced.clear()
    window.apply_status(running(sequence=5))
    assert announced == []  # nothing changed
    degraded = running(
        sequence=6,
        overall=Health.DEGRADED,
        services=all_services(storage=(Health.DEGRADED, "slow")),
    )
    window.apply_status(degraded)
    window.apply_status(running(sequence=7, overall=Health.DEGRADED, services=degraded.services))
    assert len(announced) == 1
    assert announced[0][0].startswith("NOVA: Degraded")


def test_the_orb_describes_its_state(window: MainWindow) -> None:
    orb = window.chat_page.orb
    assert orb.accessibleName() == "NOVA core"
    before = orb.accessibleDescription()
    window.apply_status(running(sequence=9, phase=Phase.STOPPING))
    assert orb.accessibleDescription() != before


# ---------------------------------------------------------------- no secrets anywhere


def window_text(window: MainWindow) -> str:
    parts = [window.windowTitle()]
    for widget in [window, *window.findChildren(QWidget)]:
        parts += [widget.accessibleName(), widget.accessibleDescription(), widget.toolTip()]
        if isinstance(widget, (QLabel, QAbstractButton)):
            parts.append(widget.text())
    return "\n".join(parts)


def test_no_secret_reaches_any_label_tooltip_or_accessibility_metadata(
    qapp: QApplication, nova_home: Path, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "sk-test-a11y-0123456789abcdefSECRET"  # dummy value
    REDACTOR.register(secret, "test key")
    services: app.CoreServices = start()
    heard: list[tuple[str, bool]] = []
    stop = announce_module.watch_announcements(lambda text, loud: heard.append((text, loud)))
    try:
        services.health.set("secrets", ServiceState.DEGRADED, f"key {secret} rejected")
        backend = real_backend(services, problems=(f"bad {secret}",))
        with caplog.at_level(logging.DEBUG):
            win = MainWindow(backend)
            win.resize(1600, 2400)
            win.show()
            win.apply_status(backend.refresh())
            for key in ("chat", "memory", "skills", "settings"):
                win.show_page(key)
                QApplication.processEvents()
                text = window_text(win)
                assert secret not in text
                assert "sk-test-a11y" not in text
            win.close()
        assert "rejected" in text  # the reason itself is still shown
        assert secret not in caplog.text
        assert all(secret not in said for said, _ in heard)
    finally:
        stop()
        services.close()
