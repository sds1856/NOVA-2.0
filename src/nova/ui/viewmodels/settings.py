"""What the Settings page says, without Qt (M4.8).

Only two preferences can be changed (ADR-0006): ``reduce_motion`` and ``tray_icon``.
Everything else on the page is information: the look (fixed), the configuration in
effect (read-only) and features that arrive in later milestones (clearly marked, with
no control that pretends to work).
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nova.ui.contracts import PreferenceSource, ReduceMotion

REDUCE_MOTION_OPTIONS: tuple[tuple[ReduceMotion, str], ...] = (
    ("system", "System"),
    ("on", "On"),
    ("off", "Off"),
)
SOURCE_TEXT: dict[PreferenceSource, str] = {
    "saved": "Saved in NOVA",
    "config": "From config.toml",
    "default": "Default",
}
RESET_HELP = (
    "A choice saved here takes precedence over config.toml. "
    "Reset to go back to config.toml (or the defaults)."
)
UNEXPECTED_ERROR = "The setting could not be changed. The previous value stays in effect."


class Availability(StrEnum):
    ACTIVE = "Active"  # works now (a preference, or a fixed part of the look)
    READ_ONLY = "Read-only"  # shown, changed only in config.toml
    LATER = "Later milestone"  # not in this version; nothing here pretends to work


@dataclass(frozen=True, slots=True)
class InfoRow:
    label: str
    value: str
    availability: Availability
    detail: str = ""


APPEARANCE = (
    InfoRow("Theme", "NOVA Dark: black with crimson accents", Availability.ACTIVE),
    InfoRow(
        "Fonts",
        "Segoe UI Variable; Space Grotesk for headings",
        Availability.ACTIVE,
        "Space Grotesk is bundled (SIL Open Font License).",
    ),
    InfoRow(
        "Display scaling",
        "Follows Windows (100 % to 200 %)",
        Availability.ACTIVE,
        "Change it in Windows Settings > Display.",
    ),
)
KEYBOARD = (
    InfoRow("Ctrl+1 to Ctrl+4", "Chat, Memory, Skills, Settings", Availability.ACTIVE),
    InfoRow("Enter / Shift+Enter", "Send the message / start a new line", Availability.ACTIVE),
    InfoRow("Esc", "Close the status drawer", Availability.ACTIVE),
)
WINDOW = (
    InfoRow(
        "Close button",
        "Quits NOVA",
        Availability.ACTIVE,
        "NOVA never hides itself when you close the window.",
    ),
    InfoRow(
        "Window size and position",
        "Remembered between starts",
        Availability.ACTIVE,
        "Saved in NOVA's own database.",
    ),
)
PRIVACY_FIXED = (
    InfoRow(
        "Secrets",
        "Only in Windows Credential Manager",
        Availability.ACTIVE,
        "Values are never shown, logged or saved anywhere else.",
    ),
    InfoRow(
        "Chat history",
        "Not saved",
        Availability.ACTIVE,
        "The conversation is kept in memory and gone when NOVA closes.",
    ),
)
LATER = (
    InfoRow(
        "AI providers and API keys",
        "Not connected",
        Availability.LATER,
        "Set up in a console with nova --set-key; this window uses them from M7 and sends "
        "nothing today.",
    ),
    InfoRow("Voice input", "Not available", Availability.LATER, "NOVA never opens a microphone."),
    InfoRow("Memory", "Not available", Availability.LATER, "NOVA does not store memories yet."),
)


def motion_summary(choice: ReduceMotion, system_prefers_reduced: bool) -> str:
    """What the reduce-motion choice does right now, in words."""
    if choice == "on":
        return "Reduced: the orb is still and scrolling jumps instead of gliding."
    if choice == "off":
        return "Full motion: the orb animates, even if Windows animations are off."
    if system_prefers_reduced:
        return "Following Windows: animations are off there, so the orb is still."
    return "Following Windows: animations are on there, so the orb animates."


def tray_summary(enabled: bool, available: bool) -> str:
    if not available:
        return "This desktop has no notification area, so no tray icon can be shown."
    if enabled:
        return "NOVA's icon is in the notification area, with Show/Hide and Quit."
    return "No tray icon. Close the window to quit NOVA."


def source_text(source: PreferenceSource) -> str:
    return SOURCE_TEXT[source]
