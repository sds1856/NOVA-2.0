"""Responsive layout rules (Qt-free)."""

from __future__ import annotations

import pytest

from nova.ui.viewmodels.layout import (
    PAGES,
    SIDEBAR_COMPACT_WIDTH,
    SIDEBAR_FULL_WIDTH,
    STATUS_NARROW_WIDTH,
    STATUS_WIDE_WIDTH,
    LayoutMode,
    StatusPlacement,
    layout_for_width,
)


@pytest.mark.parametrize(
    ("width", "mode"),
    [
        (960, LayoutMode.COMPACT),
        (1099, LayoutMode.COMPACT),
        (1100, LayoutMode.MEDIUM),
        (1439, LayoutMode.MEDIUM),
        (1440, LayoutMode.WIDE),
        (3840, LayoutMode.WIDE),
    ],
)
def test_breakpoints(width: int, mode: LayoutMode) -> None:
    assert layout_for_width(width).mode is mode


def test_wide_is_three_fixed_columns() -> None:
    spec = layout_for_width(1600)
    assert not spec.sidebar_compact
    assert spec.sidebar_width == SIDEBAR_FULL_WIDTH
    assert spec.status_placement is StatusPlacement.DOCKED
    assert spec.status_width == STATUS_WIDE_WIDTH
    assert not spec.status_collapsible


def test_medium_has_a_narrower_collapsible_panel() -> None:
    spec = layout_for_width(1280)
    assert not spec.sidebar_compact
    assert spec.status_placement is StatusPlacement.DOCKED
    assert spec.status_width == STATUS_NARROW_WIDTH < STATUS_WIDE_WIDTH
    assert spec.status_collapsible


def test_compact_has_icon_sidebar_and_status_drawer() -> None:
    spec = layout_for_width(1000)
    assert spec.sidebar_compact
    assert spec.sidebar_width == SIDEBAR_COMPACT_WIDTH
    assert spec.status_placement is StatusPlacement.DRAWER
    assert spec.status_collapsible


def test_pages_are_the_four_approved_ones_with_unique_shortcuts() -> None:
    assert [p.key for p in PAGES] == ["chat", "memory", "skills", "settings"]
    assert len({p.shortcut for p in PAGES}) == len(PAGES)
