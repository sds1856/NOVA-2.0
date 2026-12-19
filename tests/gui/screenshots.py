"""The desktop window's reference screenshots (M4.9).

Windows CI runs this on Qt's real Windows platform at 100 % and 200 % and uploads the
images as a build artifact; test_screenshots.py runs it too, so it never silently
breaks. The data is the tests' fake backend (no real machine data, no secrets).

Usage: python -m tests.gui.screenshots OUT_DIR
Writes PNG files and prints one JSON line: {"scale": ..., "files": [...]}.
"""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QRect
from PySide6.QtWidgets import QApplication

from tests.gui.conftest import OFFSCREEN_ARGV

WINDOW_SIZES = ((1920, 1080), (1366, 768), (960, 600))
# (question, writer, role, reply, state): the replies are played by the scripted test
# backend to show the layout; they are not AI output.
CONVERSATION = (
    (
        "What can you do today?",
        "NOVA",
        "nova",
        "No AI service is set up, so NOVA answers built-in commands only. Type /help.",
        "complete",
    ),
    (
        "Summarise this paragraph for me, please.",
        "Alpha AI",
        "assistant",
        "Here is a short summary of the paragraph you sent",
        "stopped",
    ),
)


def settle(seconds: float = 0.15) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.01)


def main() -> None:
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    native = sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM") != "offscreen"
    argv = ["nova-screenshots"] if native else ["nova-screenshots", *OFFSCREEN_ARGV[1:]]
    app = QApplication(argv)
    from nova.ui import platform, resources, theme
    from nova.ui.contracts import ChatMessageView, ChatUpdate, ChatUpdateKind, Health, Phase
    from nova.ui.main_window import MainWindow
    from tests.gui.fakes import FakeBackend
    from tests.ui.test_status_panel_model import all_services, running

    resources.load_fonts()
    theme.apply_theme(app)
    platform.system_prefers_reduced_motion = lambda: True  # still frames, reproducible
    scale = os.environ.get("QT_SCALE_FACTOR", "1")
    tag = f"{round(float(scale) * 100)}pct"
    files: list[str] = []

    def save(image_name: str, grab: object) -> None:
        path = out / f"{image_name}-{tag}.png"
        grab.save(str(path))  # type: ignore[attr-defined]
        files.append(path.name)

    backend = FakeBackend(running())
    window = MainWindow(backend)
    window.resize(1440, 900)
    window.show()
    window.apply_status(running())
    settle()

    # Pages at the default size.
    save("chat-empty", window.grab())
    for key in ("memory", "skills"):
        window.show_page(key)
        settle()
        save(key, window.grab())
    window.show_page("settings")
    settle()
    save("settings", window.grab())
    body = window.settings_page.scroller.widget()
    if body is not None:
        save("settings-full", body.grab())
    window.show_page("chat")
    for number, (question, writer, role, text, state) in enumerate(CONVERSATION, start=900):
        window.chat_page.input_bar.editor.setPlainText(question)
        window.chat_page.input_bar.submit()
        cid = window.chat_page.chat.conversation_id
        assert cid is not None
        pid = None if role == "nova" else "alpha"
        view = ChatMessageView(number, role, writer, text, state, pid)  # type: ignore[arg-type]
        backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, view))
        backend.publish_chat(ChatUpdate(ChatUpdateKind.REPLY_FINISHED, cid, view))
        backend.publish_chat(ChatUpdate(ChatUpdateKind.IDLE, cid))
    settle()
    save("chat-messages", window.grab())

    # The whole application at three window sizes.
    for width, height in WINDOW_SIZES:
        window.resize(width, height)
        settle()
        save(f"window-{width}x{height}", window.grab())

    # The five orb states, from real-looking snapshots.
    window.resize(1440, 900)
    states = {
        "booting": running(phase=Phase.STARTING, kernel=None),
        "idle": running(),
        "degraded": running(
            overall=Health.DEGRADED, services=all_services(storage=(Health.DEGRADED, "disk slow"))
        ),
        "error": running(
            phase=Phase.FAILED,
            overall=Health.FAILED,
            kernel=None,
            services=all_services(kernel=(Health.FAILED, "start-up failed")),
        ),
        "shutting-down": running(phase=Phase.STOPPING),
    }
    chat = window.chat_page
    window.close()
    fresh = MainWindow(FakeBackend(running()))
    fresh.resize(1440, 900)
    fresh.show()
    chat = fresh.chat_page
    for number, (name, snapshot) in enumerate(states.items(), start=10):
        fresh.apply_status(replace(snapshot, sequence=number))
        settle()
        top = chat.orb.mapTo(chat, chat.orb.rect().topLeft())
        bottom = chat.detail.mapTo(chat, chat.detail.rect().bottomLeft())
        box = QRect(0, top.y() - 16, chat.width(), bottom.y() - top.y() + 32)
        save(f"orb-{name}", chat.grab(box))
    fresh.close()
    print(json.dumps({"scale": scale, "platform": app.platformName(), "files": files}))
    sys.stdout.flush()


if __name__ == "__main__":
    main()
