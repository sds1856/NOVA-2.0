"""Bundled fonts and icons, loaded from ``nova/ui/assets`` (no network, no registry).

Licences: ``assets/NOTICES.md``. Icons are the vendored Lucide subset in
``ICON_NAMES``; a name outside it is a programming error (``KeyError``), so no path built
from text can reach the file system.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from PySide6.QtCore import QByteArray, QSize, Qt
from PySide6.QtGui import QFontDatabase, QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

logger = logging.getLogger("nova.ui")

FONT_FILES = ("SpaceGrotesk-Medium.ttf", "SpaceGrotesk-Bold.ttf")
ICON_NAMES = frozenset(
    {
        "activity",
        "brain",
        "circle-check",
        "circle-x",
        "cpu",
        "database",
        "hard-drive",
        "info",
        "menu",
        "message-square",
        "mic",
        "panel-right-close",
        "panel-right-open",
        "power",
        "puzzle",
        "send-horizontal",
        "settings",
        "shield-check",
        "triangle-alert",
        "wifi",
        "wifi-off",
        "x",
    }
)
ICON_PIXMAP_SIZES = (16, 20, 24, 32, 40, 48, 64, 96)
# Installed as plain files with the package (checked: they are in the wheel).
ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def asset_bytes(*parts: str) -> bytes:
    return ASSETS_DIR.joinpath(*parts).read_bytes()


@dataclass(frozen=True, slots=True)
class FontReport:
    families: tuple[str, ...]
    failed: tuple[str, ...]


@cache
def load_fonts() -> FontReport:
    """Register the bundled display font with Qt (once). Failure is logged, not fatal:
    Qt then uses the next family in the theme's fallback list."""
    families: list[str] = []
    failed: list[str] = []
    for name in FONT_FILES:
        try:
            data = asset_bytes("fonts", name)
        except OSError as exc:
            logger.warning("Bundled font %s could not be read: %s", name, exc)
            failed.append(name)
            continue
        font_id = QFontDatabase.addApplicationFontFromData(QByteArray(data))
        if font_id < 0:
            logger.warning("Bundled font %s could not be loaded by Qt", name)
            failed.append(name)
            continue
        families.extend(QFontDatabase.applicationFontFamilies(font_id))
    return FontReport(tuple(dict.fromkeys(families)), tuple(failed))


def _render_svg(svg: bytes, size: int) -> QPixmap:
    renderer = QSvgRenderer(QByteArray(svg))
    pixmap = QPixmap(QSize(size, size))
    pixmap.fill(Qt.GlobalColor.transparent)
    if renderer.isValid():
        painter = QPainter(pixmap)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            renderer.render(painter)
        finally:
            painter.end()
    return pixmap


def _icon_from_svg(svg: bytes) -> QIcon:
    icon = QIcon()
    for size in ICON_PIXMAP_SIZES:
        icon.addPixmap(_render_svg(svg, size))
    return icon


@cache
def icon_svg(name: str, color: str) -> bytes:
    """A Lucide icon's SVG with ``currentColor`` replaced by ``color`` (``#RRGGBB``)."""
    if name not in ICON_NAMES:
        raise KeyError(f"unknown icon {name!r}")
    if not (len(color) == 7 and color.startswith("#")):
        raise ValueError(f"icon colours are #RRGGBB, not {color!r}")
    int(color[1:], 16)  # ValueError if not hex
    svg = asset_bytes("icons", "lucide", f"{name}.svg")
    return svg.replace(b"currentColor", color.encode("ascii"))


@cache
def icon(name: str, color: str) -> QIcon:
    return _icon_from_svg(icon_svg(name, color))


@cache
def app_icon() -> QIcon:
    return _icon_from_svg(asset_bytes("icons", "nova.svg"))
