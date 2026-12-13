"""Native platform touches for the desktop window.

Everything here is optional styling: every function returns False instead of raising,
and the window works the same without it.
"""

from __future__ import annotations

import sys

from nova.ui.platform import windows


def style_native_frame(window_id: int) -> bool:
    """Dark title bar on Windows 10 (20H1+) and 11. False elsewhere or on failure."""
    if sys.platform != "win32":
        return False
    return windows.use_dark_title_bar(window_id)


def system_prefers_reduced_motion() -> bool:
    """True when Windows animations are turned off. False elsewhere or if unknown."""
    if sys.platform != "win32":
        return False
    return windows.client_area_animation_enabled() is False
