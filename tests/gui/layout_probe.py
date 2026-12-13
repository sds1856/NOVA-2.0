"""Layout checks for the whole window: no cut-off text, nothing outside its parent and
no overlapping neighbours, on every page and in every layout state.

Used in process by test_layout_sizes.py (100 %) and, because Qt fixes the scale per
process, run as ``python -m tests.gui.layout_probe`` with QT_SCALE_FACTOR set for 125,
150 and 200 %. Prints one JSON line: {"scale": ..., "checked": n, "problems": [...]}.
"""

from __future__ import annotations

import json
import os
import sys

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication, QLabel, QScrollArea, QWidget

from tests.gui.conftest import OFFSCREEN_ARGV

# The five window sizes M4.9 verifies (logical pixels: what Windows calls the size at
# the current scale).
SIZES = ((1920, 1080), (1440, 900), (1366, 768), (1280, 720), (960, 600))
# Work areas smaller than NOVA's 960 x 600 minimum. Windows ignores a window's minimum
# size when it maximises it, so a maximised NOVA gets exactly the work area:
# 1366 x 768 at 125 %, 1920 x 1080 at 200 % (both minus the taskbar), and the
# smallest work area NOVA supports.
SMALL_WORK_AREAS = ((1093, 566), (960, 492), (640, 480))
PAGES = ("chat", "memory", "skills", "settings")
SLACK = 1  # pixels of rounding allowed


def _where(widget: QWidget) -> str:
    name = widget.accessibleName() or widget.objectName()
    text = widget.text()[:30] if isinstance(widget, QLabel) else ""
    return f"{type(widget).__name__}({name or text!r})"


def _cut_text(label: QLabel) -> str | None:
    if not label.text() or not label.pixmap().isNull():
        return None
    room = label.contentsRect()
    if label.wordWrap():
        needed = label.heightForWidth(label.width())
        if needed > label.height() + SLACK:
            return f"needs {needed}px height, has {label.height()}"
        return None
    lines = label.text().splitlines() or [""]
    widest = max(label.fontMetrics().horizontalAdvance(line) for line in lines)
    if widest > room.width() + SLACK:
        return f"text {widest}px wide, room {room.width()}"
    return None


def _scroll_contents(window: QWidget) -> set[QWidget]:
    """Widgets inside a scroll area may extend past its viewport (they scroll)."""
    found: set[QWidget] = set()
    for area in window.findChildren(QScrollArea):
        inner = area.widget()
        if inner is not None:
            found.add(inner)
    return found


def problems(window: QWidget, state: str) -> list[str]:
    """Every layout problem in the window as it is now."""
    QApplication.processEvents()
    found: list[str] = []
    scrolling = _scroll_contents(window)
    for widget in window.findChildren(QWidget):
        if not widget.isVisibleTo(window) or widget.isWindow():
            continue
        parent = widget.parentWidget()
        if isinstance(widget, QLabel):
            cut = _cut_text(widget)
            if cut:
                found.append(f"{state}: {_where(widget)} cut off: {cut}")
        if parent is not None and widget not in scrolling and not widget.graphicsEffect():
            box = parent.rect().adjusted(-SLACK, -SLACK, SLACK, SLACK)
            if not box.contains(widget.geometry()):
                found.append(
                    f"{state}: {_where(widget)} {widget.geometry().getRect()} outside "
                    f"{_where(parent)} {parent.rect().getRect()}"
                )
        layout = widget.layout()
        if layout is None:
            continue
        children: list[QWidget] = []
        for i in range(layout.count()):
            item = layout.itemAt(i)
            child = item.widget() if item is not None else None
            if child is not None and child.isVisibleTo(window):
                children.append(child)
        for i, first in enumerate(children):
            for second in children[i + 1 :]:
                overlap = QRect(first.geometry()).intersected(second.geometry())
                if overlap.width() > SLACK and overlap.height() > SLACK:
                    found.append(f"{state}: {_where(first)} overlaps {_where(second)}")
    return found


def check_all(app: QApplication) -> tuple[int, list[str]]:
    """Every size x page, plus a conversation, a save error and the open drawer."""
    from nova.ui import platform, resources, theme
    from nova.ui.main_window import MainWindow
    from tests.gui.fakes import FakeBackend
    from tests.ui.test_status_panel_model import running

    resources.load_fonts()
    theme.apply_theme(app)
    platform.system_prefers_reduced_motion = lambda: True
    backend = FakeBackend(running())
    window = MainWindow(backend)
    window.show()
    window.apply_status(running())
    page = window.chat_page
    checked = 0
    found: list[str] = []
    for conversation in (False, True):
        if conversation:
            for number in range(6):
                text = f"Message {number}: " + "a longer line of text that has to wrap " * 3
                page.input_bar.editor.setPlainText(text)
                page.input_bar.submit()
            backend.fail_saves = True
            window.show_page("settings")
            window.settings_page.motion.segments["on"].click()  # the red error message
        for width, height in SIZES:
            window.resize(width, height)
            QApplication.processEvents()
            for key in PAGES:
                window.show_page(key)
                state = f"{width}x{height} {key}{' +conversation' if conversation else ''}"
                found += problems(window, state)
                checked += 1
            if window.header.status_toggle.isVisible():
                window.toggle_status()  # medium: panel hidden; narrow: the drawer open
                shown = "status shown" if window.status_shown else "status hidden"
                for key in PAGES:
                    window.show_page(key)
                    found += problems(window, f"{width}x{height} {key} {shown}")
                    checked += 1
                window.toggle_status()
    # Maximised into a small work area (the minimum size does not apply then).
    window.setMinimumSize(1, 1)
    for width, height in SMALL_WORK_AREAS:
        window.resize(width, height)
        QApplication.processEvents()
        for key in PAGES:
            window.show_page(key)
            found += problems(window, f"work area {width}x{height} {key}")
            checked += 1
    window.close()
    return checked, found


def main() -> None:
    app = QApplication(["nova-layout-probe", *OFFSCREEN_ARGV[1:]])
    checked, found = check_all(app)
    scale = os.environ.get("QT_SCALE_FACTOR", "1")
    print(json.dumps({"scale": scale, "checked": checked, "problems": found}))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
