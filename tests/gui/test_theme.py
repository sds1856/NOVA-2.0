"""Theme tokens: readable contrast, and the theme is applied to the application."""

from __future__ import annotations

from dataclasses import fields

import pytest
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QApplication

from nova.ui import theme


def _luminance(hex_colour: str) -> float:
    colour = QColor(hex_colour)

    def channel(value: int) -> float:
        c = value / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return (
        0.2126 * channel(colour.red())
        + 0.7152 * channel(colour.green())
        + 0.0722 * channel(colour.blue())
    )


def contrast(foreground: str, background: str) -> float:
    lighter, darker = sorted((_luminance(foreground), _luminance(background)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.mark.parametrize(
    "token", ["text", "text_muted", "text_faint", "error", "warning", "ok", "accent_bright"]
)
@pytest.mark.parametrize("surface", ["background", "surface", "surface_raised"])
def test_text_colours_meet_wcag_aa(token: str, surface: str) -> None:
    t = theme.TOKENS
    assert contrast(getattr(t, token), getattr(t, surface)) >= 4.5


@pytest.mark.parametrize("token", ["text_faint", "accent", "focus"])
def test_ui_component_colours_meet_wcag_non_text_contrast(token: str) -> None:
    assert contrast(getattr(theme.TOKENS, token), theme.TOKENS.background) >= 3.0


def test_every_solid_token_is_a_valid_colour() -> None:
    for field in fields(theme.Tokens):
        value = getattr(theme.TOKENS, field.name)
        if value.startswith("#"):
            assert QColor(value).isValid(), field.name


def test_apply_theme(qapp: QApplication) -> None:
    theme.apply_theme(qapp)
    assert "QToolTip" in qapp.styleSheet()
    qapp.setStyleSheet("")  # the style sheet wraps the style in a proxy: look underneath
    assert qapp.style().name().lower() == "fusion"
    theme.apply_theme(qapp)
    window = qapp.palette().color(QPalette.ColorRole.Window)
    assert window.name().upper() == theme.TOKENS.background.upper()
    assert qapp.palette().color(QPalette.ColorRole.Highlight).name().upper() == theme.TOKENS.accent
    assert list(qapp.font().families())[: len(theme.UI_FONT_FAMILIES)] == list(
        theme.UI_FONT_FAMILIES
    )


def test_display_font_prefers_space_grotesk() -> None:
    assert theme.display_font(20).families()[0] == theme.DISPLAY_FONT_FAMILY
