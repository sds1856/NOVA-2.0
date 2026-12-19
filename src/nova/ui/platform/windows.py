"""Windows-only: dark title bar (DWM) and the "Show animations" setting (ctypes).

``DwmSetWindowAttribute`` with ``DWMWA_USE_IMMERSIVE_DARK_MODE`` asks Windows to draw the
title bar, the minimise, maximise and close buttons and the frame in dark colours; on
Windows 11 the caption and border colours are also set. Windows keeps drawing and
handling the frame (snap layouts, accessibility, scaling): NOVA only picks the colours.

Each call is ignored when it fails (an older Windows, a missing DLL, an invalid window).
This module is the only place in the UI that may use ``ctypes`` (architecture rule).
"""

from __future__ import annotations

import ctypes
import logging
import sys

logger = logging.getLogger("nova.ui.platform")

DWMWA_USE_IMMERSIVE_DARK_MODE = 20  # Windows 10 20H1 and later
DWMWA_USE_IMMERSIVE_DARK_MODE_OLD = 19  # Windows 10 1809 to 1909
DWMWA_BORDER_COLOR = 34  # Windows 11
DWMWA_CAPTION_COLOR = 35  # Windows 11
S_OK = 0

CAPTION_COLOR_RGB = (0x07, 0x07, 0x0A)  # the window background: the frame blends in
BORDER_COLOR_RGB = (0x2A, 0x0D, 0x14)  # a very dark crimson hairline


def colorref(rgb: tuple[int, int, int]) -> int:
    """A Win32 COLORREF (0x00BBGGRR)."""
    red, green, blue = rgb
    return red | (green << 8) | (blue << 16)


def _set_attribute(hwnd: int, attribute: int, value: int) -> bool:
    if sys.platform != "win32" or not hwnd:
        return False
    try:
        dwmapi = ctypes.WinDLL("dwmapi")
        data = ctypes.c_int(value)
        result = dwmapi.DwmSetWindowAttribute(
            ctypes.c_void_p(hwnd),
            ctypes.c_uint(attribute),
            ctypes.byref(data),
            ctypes.c_uint(ctypes.sizeof(data)),
        )
    except (OSError, AttributeError, ValueError, TypeError) as exc:
        logger.debug("DwmSetWindowAttribute(%d) unavailable: %s", attribute, exc)
        return False
    return int(result) == S_OK


def use_dark_title_bar(hwnd: int) -> bool:
    """True if Windows accepted the dark title bar. Never raises."""
    applied = _set_attribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, 1) or _set_attribute(
        hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE_OLD, 1
    )
    if applied:  # Windows 11 only; ignored on Windows 10
        _set_attribute(hwnd, DWMWA_CAPTION_COLOR, colorref(CAPTION_COLOR_RGB))
        _set_attribute(hwnd, DWMWA_BORDER_COLOR, colorref(BORDER_COLOR_RGB))
    return applied


SPI_GETCLIENTAREAANIMATION = 0x1042


def client_area_animation_enabled() -> bool | None:
    """Windows' "Show animations in Windows" (Settings > Accessibility > Visual
    effects). None if it cannot be read (not Windows, or the call failed)."""
    if sys.platform != "win32":
        return None
    try:
        user32 = ctypes.WinDLL("user32")
        enabled = ctypes.c_int(1)
        ok = user32.SystemParametersInfoW(
            ctypes.c_uint(SPI_GETCLIENTAREAANIMATION),
            ctypes.c_uint(0),
            ctypes.byref(enabled),
            ctypes.c_uint(0),
        )
    except (OSError, AttributeError, ValueError, TypeError) as exc:
        logger.debug("SystemParametersInfoW unavailable: %s", exc)
        return None
    return bool(enabled.value) if ok else None
