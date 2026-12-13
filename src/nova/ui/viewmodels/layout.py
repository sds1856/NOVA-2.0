"""Responsive layout rules (ADR-0006), in logical pixels (Qt scales them for 100-200%).

* >= 1440: three columns: full sidebar, content, docked status panel.
* 1100-1439: full sidebar; the status panel is narrower and can be collapsed.
* < 1100: icon-only sidebar; the status panel is a drawer over the content.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

WIDE_MIN_WIDTH = 1440
MEDIUM_MIN_WIDTH = 1100
MIN_WINDOW_WIDTH = 960
MIN_WINDOW_HEIGHT = 600

SIDEBAR_FULL_WIDTH = 224
SIDEBAR_COMPACT_WIDTH = 68
STATUS_WIDE_WIDTH = 340
STATUS_NARROW_WIDTH = 288
STATUS_DRAWER_WIDTH = 320


class LayoutMode(StrEnum):
    WIDE = "wide"
    MEDIUM = "medium"
    COMPACT = "compact"


class StatusPlacement(StrEnum):
    DOCKED = "docked"
    DRAWER = "drawer"


@dataclass(frozen=True, slots=True)
class LayoutSpec:
    mode: LayoutMode
    sidebar_compact: bool
    sidebar_width: int
    status_placement: StatusPlacement
    status_width: int
    status_collapsible: bool  # the header shows a button to show / hide the panel


def layout_for_width(width: int) -> LayoutSpec:
    if width >= WIDE_MIN_WIDTH:
        return LayoutSpec(
            LayoutMode.WIDE,
            sidebar_compact=False,
            sidebar_width=SIDEBAR_FULL_WIDTH,
            status_placement=StatusPlacement.DOCKED,
            status_width=STATUS_WIDE_WIDTH,
            status_collapsible=False,
        )
    if width >= MEDIUM_MIN_WIDTH:
        return LayoutSpec(
            LayoutMode.MEDIUM,
            sidebar_compact=False,
            sidebar_width=SIDEBAR_FULL_WIDTH,
            status_placement=StatusPlacement.DOCKED,
            status_width=STATUS_NARROW_WIDTH,
            status_collapsible=True,
        )
    return LayoutSpec(
        LayoutMode.COMPACT,
        sidebar_compact=True,
        sidebar_width=SIDEBAR_COMPACT_WIDTH,
        status_placement=StatusPlacement.DRAWER,
        status_width=STATUS_DRAWER_WIDTH,
        status_collapsible=True,
    )


@dataclass(frozen=True, slots=True)
class Page:
    key: str
    title: str
    icon: str  # a name from nova.ui.resources.ICON_NAMES
    shortcut: str  # Ctrl+<n>


PAGES = (
    Page("chat", "Chat", "message-square", "Ctrl+1"),
    Page("memory", "Memory", "brain", "Ctrl+2"),
    Page("skills", "Skills", "puzzle", "Ctrl+3"),
    Page("settings", "Settings", "settings", "Ctrl+4"),
)
