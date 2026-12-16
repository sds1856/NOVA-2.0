"""WCAG AA text contrast, measured on what is actually drawn (M4.9).

Every visible, enabled label on every page and in every status state is rendered; its
background is the most common pixel and its text colour the pixel that contrasts most
with it (the glyph core). Both must reach 4.5:1 (WCAG 1.4.3, normal-size text). Text
that widgets paint themselves (sidebar, segments, chat bubbles, placeholder) is checked
from the tokens, with translucent fills composited onto the surface under them.
Disabled controls are exempt under WCAG and are not measured.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterator
from dataclasses import replace

import pytest
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QApplication, QLabel

from nova.ui import platform, resources, theme
from nova.ui.contracts import Health, Phase
from nova.ui.main_window import MainWindow
from tests.gui.fakes import FakeBackend
from tests.gui.test_chat import send
from tests.gui.test_theme import contrast
from tests.ui.test_status_panel_model import all_services, running

AA_TEXT = 4.5
RGB = tuple[int, int, int]


def _hex(rgb: RGB) -> str:
    return "#{:02X}{:02X}{:02X}".format(*rgb)


def over(rgba: tuple[int, int, int, int], surface: str) -> str:
    """A translucent fill composited onto an opaque surface."""
    base = QColor(surface)
    alpha = rgba[3] / 255
    mixed = (
        round(rgba[0] * alpha + base.red() * (1 - alpha)),
        round(rgba[1] * alpha + base.green() * (1 - alpha)),
        round(rgba[2] * alpha + base.blue() * (1 - alpha)),
    )
    return _hex(mixed)


def measured(image: QImage) -> tuple[str, str]:
    pixels: Counter[RGB] = Counter()
    for y in range(image.height()):
        for x in range(image.width()):
            c = image.pixelColor(x, y)
            pixels[(c.red(), c.green(), c.blue())] += 1
    background = pixels.most_common(1)[0][0]
    foreground = max(pixels, key=lambda c: contrast(_hex(c), _hex(background)))
    return _hex(foreground), _hex(background)


def audit(window: MainWindow) -> list[tuple[float, str, str, str]]:
    """(contrast, text, foreground, background) for every visible enabled label."""
    QApplication.processEvents()
    full = window.grab().toImage()
    ratio = full.devicePixelRatio()
    found: list[tuple[float, str, str, str]] = []
    for label in window.findChildren(QLabel):
        if not label.isVisibleTo(window) or not label.isEnabled() or not label.text().strip():
            continue
        if label.visibleRegion().boundingRect() != label.rect():
            continue  # partly scrolled out of view: measured where it is fully shown
        top_left = label.mapTo(window, label.rect().topLeft())
        area = QRect(
            round(top_left.x() * ratio),
            round(top_left.y() * ratio),
            round(label.width() * ratio),
            round(label.height() * ratio),
        ).intersected(full.rect())
        if area.isEmpty():
            continue
        fg, bg = measured(full.copy(area))
        found.append((contrast(fg, bg), label.text()[:50], fg, bg))
    return found


def assert_readable(window: MainWindow) -> int:
    found = audit(window)
    failing = [row for row in found if row[0] < AA_TEXT]
    assert not failing, failing
    return len(found)


@pytest.fixture
def window(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MainWindow]:
    resources.load_fonts()
    theme.apply_theme(qapp)  # as nova --gui does
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: True)
    backend = FakeBackend(running())
    win = MainWindow(backend)
    win.resize(1600, 1000)
    win.show()
    win.apply_status(running())
    QApplication.processEvents()
    yield win
    win.close()
    win.deleteLater()
    QApplication.processEvents()


@pytest.mark.parametrize("page", ["chat", "memory", "skills"])
def test_every_label_on_the_page_meets_aa(window: MainWindow, page: str) -> None:
    window.show_page(page)
    assert assert_readable(window) > 20


def test_the_whole_settings_page_meets_aa_including_errors(window: MainWindow) -> None:
    window.resize(1600, 2400)  # tall enough to show every card without scrolling
    window.show_page("settings")
    backend = window.settings_page._backend  # pyright: ignore[reportPrivateUsage]
    assert isinstance(backend, FakeBackend)
    backend.fail_saves = True
    window.settings_page.motion.segments["on"].click()  # the red save-error message
    assert window.settings_page.motion_row.message.isVisible()
    assert assert_readable(window) > 60


def test_a_conversation_meets_aa(window: MainWindow) -> None:
    send(window.chat_page, "Hello NOVA")
    assert assert_readable(window) > 20


@pytest.mark.parametrize(
    "snapshot",
    [
        pytest.param(None, id="waiting"),
        pytest.param(
            running(
                overall=Health.DEGRADED, services=all_services(storage=(Health.DEGRADED, "slow"))
            ),
            id="degraded",
        ),
        pytest.param(
            running(
                phase=Phase.FAILED,
                overall=Health.FAILED,
                kernel=None,
                services=all_services(kernel=(Health.FAILED, "start-up failed")),
            ),
            id="failed",
        ),
    ],
)
def test_every_status_state_meets_aa(window: MainWindow, snapshot: object) -> None:
    from nova.ui.contracts import StatusSnapshot

    fresh = MainWindow(FakeBackend())
    try:
        fresh.resize(1600, 1000)
        fresh.show()
        if isinstance(snapshot, StatusSnapshot):
            fresh.apply_status(replace(snapshot, sequence=snapshot.sequence + 10))
        assert assert_readable(fresh) > 20
    finally:
        fresh.close()


def test_the_compact_drawer_meets_aa(window: MainWindow) -> None:
    window.resize(1000, 700)
    QApplication.processEvents()
    window.toggle_status()
    assert window.status_shown
    assert assert_readable(window) > 15


# ---------------------------------------------------------------- painted text, from tokens

T = theme.TOKENS
WHITE = (255, 255, 255)
CARD_TOP = over((*WHITE, 14), T.surface)  # the brightest part of a glass panel
PAINTED = [
    # (what, text colour, background under it)
    ("sidebar item", T.text_muted, T.surface),
    ("sidebar item, hover", T.text, over((*WHITE, 12), T.surface)),
    ("sidebar item, selected", T.text, over((225, 29, 72, 30), T.surface)),
    ("segment", T.text_muted, T.surface),
    ("segment, hover", T.text_muted, over((*WHITE, 14), T.surface)),
    ("segment, selected", "#FFFFFF", T.accent),
    ("badge Active", T.ok, over((61, 220, 151, 26), CARD_TOP)),
    ("badge Read-only", T.text_muted, over((*WHITE, 15), CARD_TOP)),
    ("badge Later milestone", T.warning, over((245, 184, 75, 26), CARD_TOP)),
    ("chat sender and time", T.text_faint, T.background),
    ("your message", T.text, T.accent_dim),
    ("NOVA's notice", T.text_muted, T.surface_raised),
    ("message field", T.text, T.surface_raised),
    ("message field placeholder", T.text_faint, T.surface_raised),
    ("button", T.text, T.surface_raised),
    ("tooltip", T.text, T.surface_raised),
    ("faint text on a glass panel", T.text_faint, CARD_TOP),
    ("error text on a glass panel", T.error, CARD_TOP),
    ("notice text", T.accent_bright, T.background),
]


@pytest.mark.parametrize(("what", "fg", "bg"), PAINTED, ids=[p[0] for p in PAINTED])
def test_painted_text_meets_aa(what: str, fg: str, bg: str) -> None:
    assert contrast(fg, bg) >= AA_TEXT, (what, fg, bg, round(contrast(fg, bg), 2))
