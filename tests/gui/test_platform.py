"""The native dark title bar is optional styling: it never raises and never breaks."""

from __future__ import annotations

import sys

import pytest

from nova.ui import platform
from nova.ui.platform import windows


def test_colorref_is_bgr() -> None:
    assert windows.colorref((0x11, 0x22, 0x33)) == 0x332211


def test_an_invalid_window_is_ignored_on_every_platform() -> None:
    assert platform.style_native_frame(0) is False
    assert windows.use_dark_title_bar(0) is False


def test_off_windows_nothing_is_attempted(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    assert windows.use_dark_title_bar(12345) is False
    assert platform.style_native_frame(12345) is False
