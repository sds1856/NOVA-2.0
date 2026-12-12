"""Bundled fonts and icons: present, licensed, loadable, and recoloured correctly."""

from __future__ import annotations

import pytest
from PySide6.QtCore import QSize
from PySide6.QtWidgets import QApplication

from nova.ui import resources

ASSETS = resources.ASSETS_DIR


def test_licence_notices_ship_with_the_assets() -> None:
    notices = ASSETS.joinpath("NOTICES.md").read_text(encoding="utf-8")
    assert "SIL Open Font License" in notices
    assert "ISC" in notices
    assert "MIT" in notices
    assert "SIL OPEN FONT LICENSE Version 1.1" in ASSETS.joinpath("fonts", "OFL.txt").read_text(
        encoding="utf-8"
    )
    lucide = ASSETS.joinpath("icons", "lucide", "LICENSE").read_text(encoding="utf-8")
    assert "ISC License" in lucide
    assert "Cole Bemis" in lucide  # the Feather MIT notice


def test_the_vendored_icon_set_is_exactly_the_used_subset() -> None:
    folder = ASSETS.joinpath("icons", "lucide")
    files = {p.name.removesuffix(".svg") for p in folder.iterdir() if p.name.endswith(".svg")}
    assert files == resources.ICON_NAMES


@pytest.mark.parametrize("name", sorted(resources.ICON_NAMES))
def test_icon_svgs_are_plain_drawings(name: str) -> None:
    svg = resources.icon_svg(name, "#ECECF1").lower()
    for unsafe in (b"<script", b"href", b"<foreignobject", b"url(", b"<image"):
        assert unsafe not in svg, unsafe
    assert b"currentcolor" not in svg


def test_bundled_fonts_register_space_grotesk(qapp: QApplication) -> None:
    report = resources.load_fonts()
    assert not report.failed
    assert "Space Grotesk" in report.families


@pytest.mark.parametrize("name", sorted(resources.ICON_NAMES))
def test_every_icon_renders(qapp: QApplication, name: str) -> None:
    pixmap = resources.icon(name, "#ECECF1").pixmap(QSize(24, 24))
    assert not pixmap.isNull()
    image = pixmap.toImage()
    opaque = sum(
        1
        for x in range(image.width())
        for y in range(image.height())
        if image.pixelColor(x, y).alpha()
    )
    assert opaque > 10  # something was drawn


def test_icons_are_recoloured(qapp: QApplication) -> None:
    image = resources.icon("x", "#FF0000").pixmap(QSize(96, 96)).toImage()
    colours = [
        image.pixelColor(x, y)
        for x in range(image.width())
        for y in range(image.height())
        if image.pixelColor(x, y).alpha() == 255
    ]
    assert colours
    assert all(c.red() > 200 and c.green() < 40 and c.blue() < 40 for c in colours)


def test_app_icon_renders(qapp: QApplication) -> None:
    assert not resources.app_icon().pixmap(QSize(32, 32)).isNull()


def test_unknown_icons_and_bad_colours_are_rejected() -> None:
    with pytest.raises(KeyError):
        resources.icon_svg("../../secrets", "#FFFFFF")
    for colour in ("red", "#FFF", "#GGGGGG", "url(x)"):
        with pytest.raises(ValueError, match=r".*"):
            resources.icon_svg("x", colour)
