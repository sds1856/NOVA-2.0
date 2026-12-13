"""NOVA's visual identity: black surfaces, subtle crimson accents, glass panels.

Colours are design tokens (``TOKENS``); widgets read them from here and never hard-code
a colour. Text colours meet WCAG AA contrast on the background (checked in the tests).
Status is never shown by colour alone: widgets pair it with an icon and text.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtGui import QColor, QFont, QPalette
from PySide6.QtWidgets import QApplication

# Segoe UI Variable is the Windows 11 system font; Windows 10 has Segoe UI. Neither is
# bundled: Qt falls back along this list to the platform's default sans-serif font.
UI_FONT_FAMILIES = ("Segoe UI Variable Text", "Segoe UI Variable", "Segoe UI")
UI_FONT_POINT_SIZE = 10
# Bundled (OFL-1.1): the wordmark and headings only.
DISPLAY_FONT_FAMILY = "Space Grotesk"


@dataclass(frozen=True, slots=True)
class Tokens:
    background: str = "#07070A"
    surface: str = "#0E0E13"
    surface_raised: str = "#15151C"
    glass: str = "rgba(255, 255, 255, 0.035)"
    glass_border: str = "rgba(255, 255, 255, 0.07)"
    divider: str = "#1C1C24"
    text: str = "#ECECF1"
    text_muted: str = "#A1A1AE"
    text_faint: str = "#8B8B99"
    accent: str = "#E11D48"  # crimson
    accent_bright: str = "#FF4D6A"
    accent_dim: str = "#4C0519"
    ok: str = "#3DDC97"
    warning: str = "#F5B84B"
    error: str = "#FF6B6B"
    focus: str = "#FF4D6A"


TOKENS = Tokens()


def ui_font() -> QFont:
    font = QFont()
    font.setFamilies(list(UI_FONT_FAMILIES))
    font.setPointSize(UI_FONT_POINT_SIZE)
    font.setStyleHint(QFont.StyleHint.SansSerif)
    return font


def display_font(point_size: int, *, bold: bool = False) -> QFont:
    font = QFont()
    font.setFamilies([DISPLAY_FONT_FAMILY, *UI_FONT_FAMILIES])
    font.setPointSize(point_size)
    font.setWeight(QFont.Weight.Bold if bold else QFont.Weight.Medium)
    return font


def palette(tokens: Tokens = TOKENS) -> QPalette:
    pal = QPalette()
    role = QPalette.ColorRole
    colors = {
        role.Window: tokens.background,
        role.WindowText: tokens.text,
        role.Base: tokens.surface,
        role.AlternateBase: tokens.surface_raised,
        role.Text: tokens.text,
        role.PlaceholderText: tokens.text_faint,
        role.Button: tokens.surface_raised,
        role.ButtonText: tokens.text,
        role.Highlight: tokens.accent,
        role.HighlightedText: "#FFFFFF",
        role.ToolTipBase: tokens.surface_raised,
        role.ToolTipText: tokens.text,
        role.Link: tokens.accent_bright,
        role.BrightText: "#FFFFFF",
    }
    for color_role, value in colors.items():
        pal.setColor(color_role, QColor(value))
    for color_role in (role.WindowText, role.Text, role.ButtonText):
        pal.setColor(QPalette.ColorGroup.Disabled, color_role, QColor(tokens.text_faint))
    return pal


def stylesheet(tokens: Tokens = TOKENS) -> str:
    t = tokens
    return f"""
QMainWindow, QWidget#novaRoot {{ background: {t.background}; }}
QWidget {{ color: {t.text}; }}
QLabel[role="muted"] {{ color: {t.text_muted}; }}
QLabel[role="faint"] {{ color: {t.text_faint}; }}
QLabel[role="notice"] {{ color: {t.accent_bright}; }}
QLabel[role="error"] {{ color: {t.error}; }}
QPushButton {{
    background: {t.surface_raised}; color: {t.text};
    border: 1px solid {t.glass_border}; border-radius: 8px; padding: 6px 14px;
}}
QPushButton:hover {{ border-color: {t.accent}; }}
QPushButton:focus {{ border-color: {t.focus}; }}
QPushButton:disabled {{ color: {t.text_faint}; }}
QPlainTextEdit {{ selection-background-color: {t.accent}; selection-color: #FFFFFF; }}
QToolTip {{
    background: {t.surface_raised}; color: {t.text};
    border: 1px solid {t.glass_border}; padding: 4px 6px;
}}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 0; }}
QScrollBar::handle:vertical {{
    background: {t.divider}; border-radius: 4px; min-height: 32px; margin: 2px;
}}
QScrollBar::handle:vertical:hover {{ background: {t.text_faint}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
"""


def scroll_focus_style(tokens: Tokens = TOKENS) -> str:
    """A scroll area reached with Tab shows a focus outline (keyboard users scroll it
    with the arrow keys). The border is always there, transparent until focused, so the
    content never shifts."""
    return (
        f" QScrollArea {{ border: 1px solid transparent; border-radius: 6px; }}"
        f" QScrollArea:focus {{ border-color: {tokens.focus}; }}"
    )


def apply_theme(app: QApplication) -> None:
    # Fusion draws every standard widget from the palette, so the dark theme is the same
    # on Windows 10 and 11 (the native Windows styles ignore parts of the palette).
    app.setStyle("Fusion")
    app.setPalette(palette())
    app.setFont(ui_font())
    app.setStyleSheet(stylesheet())
