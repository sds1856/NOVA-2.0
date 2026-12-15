"""What Windows UI Automation (and so Narrator) really gets from NOVA's window.

Run in its own process on Windows (Qt's real ``windows`` platform). It shows NOVA's
window on the Settings page and, while Qt keeps answering, has Windows PowerShell read
the window through .NET's UI Automation client (``uia_dump.ps1``), the API screen
readers use. Prints one JSON line: Qt's own view of the controls and the UIA tree.

Usage: python -m tests.gui.uia_probe [--lab]
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from PySide6.QtGui import QAccessible
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QCheckBox,
    QRadioButton,
    QVBoxLayout,
    QWidget,
)

DUMP = Path(__file__).with_name("uia_dump.ps1")


class _PaintedRadio(QRadioButton):
    def paintEvent(self, event: object) -> None:  # noqa: N802 - Qt API
        pass


def lab_window() -> QWidget:
    """Reference controls, to tell Qt's behaviour from NOVA's."""
    lab = QWidget()
    lab.setWindowTitle("NOVA UIA lab")
    column = QVBoxLayout(lab)
    plain = QRadioButton("Lab plain radio")
    painted = _PaintedRadio("Lab painted radio")
    painted.setAccessibleName("Lab painted radio")
    box = QCheckBox("Lab check box")
    group = QButtonGroup(lab)
    for text in ("Lab grouped radio A", "Lab grouped radio B"):
        button = QRadioButton(text)
        group.addButton(button)
        column.addWidget(button)
    for widget in (plain, painted, box):
        column.addWidget(widget)
    plain.setChecked(True)
    lab.resize(300, 240)
    return lab


def qt_view(widget: QWidget) -> dict[str, object]:
    node = QAccessible.queryAccessibleInterface(widget)
    assert node is not None
    state = node.state()
    return {
        "type": type(widget).__name__,
        "name": node.text(QAccessible.Text.Name),
        "role": node.role().name,
        "checkable": bool(state.checkable),
        "checked": bool(state.checked),
        "selected": bool(state.selected),
    }


def main() -> None:
    if sys.platform != "win32":
        raise SystemExit("UI Automation exists only on Windows")
    app = QApplication(["nova-uia-probe"])
    from nova.ui import platform, resources, theme
    from nova.ui.main_window import MainWindow
    from tests.gui.fakes import FakeBackend
    from tests.ui.test_status_panel_model import running

    resources.load_fonts()
    theme.apply_theme(app)
    platform.system_prefers_reduced_motion = lambda: True  # a still orb
    window = MainWindow(FakeBackend(running()))
    window.resize(1400, 980)
    window.show()
    window.apply_status(running())
    window.show_page("settings")
    shown: list[QWidget] = [window]
    if "--lab" in sys.argv:
        lab = lab_window()
        lab.show()
        shown.append(lab)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.02)

    qt = {
        "nav": [qt_view(button) for button in window.sidebar.buttons.values()],
        "motion": [qt_view(segment) for segment in window.settings_page.motion.segments.values()],
        "tray": qt_view(window.settings_page.tray),
    }
    powershell = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / (
        r"System32\WindowsPowerShell\v1.0\powershell.exe"
    )
    with tempfile.TemporaryDirectory(prefix="nova-uia-") as folder:
        out_path = Path(folder) / "uia.json"
        err_path = Path(folder) / "uia.err"
        # Files, not pipes: a large tree would fill a pipe and block the reader.
        with out_path.open("wb") as out, err_path.open("wb") as err:
            reader = subprocess.Popen(  # noqa: S603 - fixed local command
                [
                    str(powershell),
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    str(DUMP),
                    "-ProcessId",
                    str(os.getpid()),
                ],
                stdout=out,
                stderr=err,
            )
            started = time.monotonic()
            deadline = started + 300
            while reader.poll() is None and time.monotonic() < deadline:
                app.processEvents()  # Qt answers UI Automation on this thread
                time.sleep(0.01)
            if reader.poll() is None:
                reader.kill()
            reader.wait()
        stdout = out_path.read_bytes().decode("utf-8", "replace").lstrip("\ufeff")
        stderr = err_path.read_bytes().decode("utf-8", "replace")
    try:
        tree: object = json.loads(stdout) if stdout.strip() else []
    except json.JSONDecodeError:
        tree = []
    for widget in shown:
        widget.close()
    app.processEvents()
    print(
        json.dumps(
            {
                "qt": qt,
                "uia": tree,
                "reader_exit": reader.returncode,
                "reader_seconds": round(time.monotonic() - started, 1),
                "reader_stderr": stderr[-3000:],
                "reader_stdout": stdout[:3000] if not tree else "",
            }
        )
    )


if __name__ == "__main__":
    main()
