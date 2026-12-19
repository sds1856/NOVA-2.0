"""M4-M7 verification probe: NOVA's real window, kernel thread, chat runtime and
database, driven like a person would (keyboard, buttons, menus), one phase per process.

Run by ``scripts/verify-m4-m7.ps1`` on a Windows PC (Qt's real Windows platform: a
NOVA window appears for a few seconds) and by ``test_m7_probe.py`` in CI and on Linux
(offscreen)::

    python -m tests.gui.m7_probe PHASE --home DIR --state DIR

Phases, in the order the verification script runs them (``chat``, ``crash``, ``reopen``
and ``final`` share one home: they are NOVA started, stopped and started again):

* ``chat``    default settings: NOVA answers without AI and sends nothing; then a
               scripted test service streams replies; Stop, Retry, New chat, History,
               Delete all (cancelled), key-shaped messages refused; NOVA is closed while
               a reply streams.
* ``crash``   the process is ended abruptly (like "End task") while a reply streams.
* ``reopen``  after the restart: history, states ("cut off"), Retry, Delete all.
* ``final``   after one more restart: nothing is left.
* ``privacy`` ``local_only = true`` with Groq switched on and a (fake) key saved through
               the AI services card: nothing is sent, Check key is refused; the card's
               controls (switch, order, model, reset, remove key).
* ``nokey``   Groq listed in config.toml without a key: NOVA explains, nothing is sent.
* ``scale``   streaming and the layout of Chat and Settings at the current
               QT_SCALE_FACTOR.

What is real and what is not:

* Real: NOVA's core services, database, kernel thread, chat runtime, AI service,
  router, the cloud adapter (request building, SSE parsing, streaming, errors), the
  window and its widgets, the secret store code and its redaction.
* Scripted, never presented as AI: the "scripted test service". It is the real cloud
  adapter with an in-process HTTP transport that replays fixed text. Its replies are
  labelled ``scripted-test-not-ai`` in the window and every reply says "[scripted test
  reply - not AI]". No socket is opened for it.
* In memory: the key store's backend (``tests.fakes.MemoryKeyring``), so Windows
  Credential Manager is never read or written here. The real Credential Manager is
  checked separately (``tests/integration/test_windows_credential_manager.py``) with a
  throw-away test entry.

Network: every phase installs a Python audit hook that records AND blocks any
connection or DNS lookup to anything but loopback, so even a bug could not send a
request. A positive control (a blocked attempt to 192.0.2.1, a documentation-only
address) proves the hook works before each phase is judged.

Secrets: the fake key ("canary") comes from NOVA_VERIFY_CANARY (or is random). It is
saved through the real code paths, then searched for in every file under the home
folder (config, logs, database and its WAL), in every text of the window and in the
chat history. This probe never prints it.

Output: one ``CHECK <id> PASS|FAIL | <title> | <detail>`` line per check, then
``RESULT: PASS`` or ``RESULT: FAIL``; exit code 0 or 1. ``crash`` ends itself on
purpose while a reply streams, after printing its checks, as Task Manager's "End task"
would (TerminateProcess on Windows, SIGKILL elsewhere).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import io
import json
import os
import secrets
import signal
import socket
import sqlite3
import sys
import threading
import time
import traceback
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx

PROVIDER_ID = "scripted-test-not-ai"
DISPLAY_NAME = "Scripted test service (not AI)"
MARK = "[scripted test reply - not AI]"
SHORT_WORDS = 8
LONG_WORDS = 30
CHUNK_DELAY_S = 0.12
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost", "0.0.0.0", "::", ""}  # noqa: S104
CONTROL_ADDRESS = "192.0.2.1"  # TEST-NET-1 (RFC 5737): documentation only, never routed
STATE_FILE = "expected.json"


def scripted_text(kind: str) -> str:
    words = SHORT_WORDS if kind == "short" else LONG_WORDS
    body = " ".join(f"word{n:02d}" for n in range(1, words + 1))
    return f"{MARK} {kind} reply: {body}."


def chunks_of(text: str) -> list[str]:
    parts = text.split(" ")
    return [part + (" " if i < len(parts) - 1 else "") for i, part in enumerate(parts)]


# ---------------------------------------------------------------- network audit


@dataclass
class NetworkAudit:
    """Records and blocks every non-loopback connection or DNS lookup in this process."""

    attempts: list[str] = field(default_factory=list[str])
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def install(self) -> None:
        sys.addaudithook(self._hook)

    def _hook(self, event: str, args: tuple[Any, ...]) -> None:
        target: str | None = None
        if event in ("socket.connect", "socket.sendto", "socket.sendmsg") and len(args) > 1:
            address = args[1]
            if isinstance(address, tuple) and address:
                host = str(address[0])  # pyright: ignore[reportUnknownArgumentType]
                if host not in LOOPBACK_HOSTS:
                    target = f"{event} {host}"
        elif event == "socket.getaddrinfo" and args:
            host = args[0]
            if isinstance(host, bytes):
                host = host.decode(errors="replace")
            if host is not None and str(host) not in LOOPBACK_HOSTS:
                target = f"{event} {host}"
        if target is not None:
            with self._lock:
                self.attempts.append(target)
            raise ConnectionRefusedError(f"blocked by the verification probe: {target}")

    def positive_control(self) -> bool:
        """A connection to a documentation-only address must be recorded and blocked."""
        before = len(self.attempts)
        try:
            with socket.create_connection((CONTROL_ADDRESS, 9), timeout=1):
                return False
        except ConnectionRefusedError as exc:
            blocked = "verification probe" in str(exc)
        except OSError:
            blocked = False
        with self._lock:
            recorded = len(self.attempts) == before + 1
            del self.attempts[before:]  # the control is not a finding
        return blocked and recorded

    def count(self) -> int:
        with self._lock:
            return len(self.attempts)


AUDIT = NetworkAudit()


# ---------------------------------------------------------------- scripted test service


class _ScriptedStream(httpx.AsyncByteStream):
    def __init__(self, service: ScriptedService, text: str) -> None:
        self._service = service
        self._text = text

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in chunks_of(self._text):
            await asyncio.sleep(CHUNK_DELAY_S)
            self._service.chunks_sent += 1
            event = {"choices": [{"index": 0, "delta": {"content": piece}}]}
            yield f"data: {json.dumps(event)}\n\n".encode()
        done: dict[str, object] = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
        yield f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode()
        self._service.completed += 1

    async def aclose(self) -> None:
        self._service.closed += 1


class ScriptedService(httpx.AsyncBaseTransport):
    """Replays fixed text in the OpenAI-compatible streaming format. In process only."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.auth_ok: list[bool] = []
        self.expected_auth = ""
        self.chunks_sent = 0
        self.completed = 0
        self.closed = 0

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(await request.aread())
        self.requests.append(body)
        self.auth_ok.append(request.headers.get("authorization") == self.expected_auth)
        last = str(body["messages"][-1]["content"]).lower()
        text = scripted_text("long" if "long" in last else "short")
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=_ScriptedStream(self, text),
        )


# ---------------------------------------------------------------- report


class CheckFailedError(Exception):
    pass


def expect(condition: object, message: str) -> None:
    if not condition:
        raise CheckFailedError(message)


class Report:
    def __init__(self, phase: str, canary: str) -> None:
        self.phase = phase
        self._canary = canary
        self.results: list[dict[str, str]] = []

    def _clean(self, text: str) -> str:
        return text.replace(self._canary, "[CANARY]").replace("\n", " ").replace("|", "/")

    def run(self, cid: str, title: str, body: Callable[[], object]) -> bool:
        try:
            detail = body()
            status = "PASS"
            text = "" if detail is None else str(detail)
        except CheckFailedError as exc:
            status, text = "FAIL", str(exc)
        except Exception as exc:  # a check that cannot run is a failure, never a pass
            status = "FAIL"
            text = f"{type(exc).__name__}: {exc} @ {traceback.format_exc(limit=3)[-300:]}"
        self.add(cid, title, status, text)
        return status == "PASS"

    def add(self, cid: str, title: str, status: str, detail: str = "") -> None:
        row = {"id": cid, "title": title, "status": status, "detail": self._clean(detail)}
        self.results.append(row)
        print(f"CHECK {cid} {status} | {title} | {row['detail']}", flush=True)

    @property
    def ok(self) -> bool:
        return bool(self.results) and all(r["status"] == "PASS" for r in self.results)


# ---------------------------------------------------------------- a NOVA session


def wait_until(condition: Callable[[], bool], timeout_s: float, what: str) -> None:
    from PySide6.QtTest import QTest

    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() > deadline:
            raise CheckFailedError(f"timed out after {timeout_s:g}s waiting for {what}")
        QTest.qWait(20)


class Session:
    """NOVA as ``nova --gui`` starts it (see ``app.run_gui``), except that the key
    store's backend is in memory and the scripted test service can be added."""

    def __init__(self, home: Path, canary: str) -> None:
        from nova import app
        from nova.runtime.kernel_thread import KernelThread
        from nova.runtime.ui_backend import CoreUiBackend
        from nova.ui.application import _Shell  # pyright: ignore[reportPrivateUsage]
        from tests.fakes import memory_store_factory

        os.environ["NOVA_HOME"] = str(home)
        self.home = home
        self.canary = canary
        started = time.monotonic()
        self.services = app.start_core_services(
            console_stream=io.StringIO(), secret_store_factory=memory_store_factory()
        )
        self.kernel = app.create_kernel(self.services, app.BUILTIN_MODULES)
        self.host = KernelThread(self.kernel, tick_interval_s=app.GUI_STATUS_INTERVAL_S)
        self.chat = app.create_chat_runtime(self.services, self.kernel, self.host)
        services = self.services
        self.backend = CoreUiBackend(
            health=services.health,
            kernel=self.kernel,
            connectivity=services.connectivity,
            settings=services.config.settings,
            storage=services.storage,
            data_folder=services.paths.home,
            app_name=app.APP_NAME,
            version="verify",
            phase=lambda: self.host.phase,
            config_file=services.paths.config_file,
            config_sources=services.config.sources,
            config_problems=(*services.config.errors, *services.config.warnings),
            chat=self.chat,
        )

        def tick() -> None:
            app.refresh_ai_health(services)
            self.chat.refresh_providers()
            self.backend.refresh()

        self.host.on_tick = tick
        self.backend.refresh()
        self.host.start(app.GUI_KERNEL_START_WAIT_S)
        self.shell = _Shell(self.backend, None)
        self.window = self.shell.window
        self.page = self.window.chat_page
        self.service: ScriptedService | None = None
        wait_until(lambda: self.host.phase.name == "RUNNING", 20, "the kernel to run")
        self.start_s = time.monotonic() - started
        self.announced: list[str] = []
        from nova.ui.widgets import announce

        self._stop_watch = announce.watch_announcements(
            lambda text, _loud: self.announced.append(text)
        )
        self.partials: list[str] = []
        self.page.bridge.update.connect(self._record)

    def _record(self, _update: object) -> None:
        # Connected after the page's own handler: this sees what the window shows.
        messages = self.page.chat.messages
        if messages and messages[-1].state == "streaming":
            self.partials.append(messages[-1].text)

    # ------------------------------------------------------------ helpers

    def add_scripted_service(self) -> ScriptedService:
        """Use the scripted test service from now on (as if it were the only AI service)."""
        from nova.ai.providers import key_name
        from nova.ai.providers.chat_completions import ChatCompletionsProvider, Endpoint

        secrets_store = self.services.secrets
        secrets_store.set(key_name(PROVIDER_ID), self.canary)  # registered for redaction
        service = ScriptedService()
        service.expected_auth = f"Bearer {self.canary}"
        provider = ChatCompletionsProvider(
            PROVIDER_ID,
            display_name=DISPLAY_NAME,
            endpoint=Endpoint(
                base_url="https://scripted-test.invalid/v1", default_model="scripted"
            ),
            key=lambda: secrets_store.get(key_name(PROVIDER_ID)),
            transport=service,
        )
        done = threading.Event()

        def use() -> None:
            self.services.ai.reconfigure([provider])
            done.set()

        expect(self.host.call_soon(use), "the kernel thread did not take the change")
        wait_until(done.is_set, 10, "the AI service to use the scripted test service")
        self.service = service
        return service

    def type_and_send(self, text: str) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        editor = self.page.input_bar.editor
        self.partials.clear()  # pieces of this reply only
        self.window.show_page("chat")
        editor.setFocus()
        editor.setPlainText(text)
        QTest.keyClick(editor, Qt.Key.Key_Return)  # Enter sends

    def idle(self, timeout_s: float = 20) -> None:
        wait_until(lambda: not self.page.chat.busy, timeout_s, "the reply to finish")

    def press(self, button: Any) -> None:
        """Keyboard activation: focus the button and press Space."""
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        expect(button.isVisible() and button.isEnabled(), f"{button.text()!r} is not usable")
        button.setFocus()
        QTest.keyClick(button, Qt.Key.Key_Space)

    def click(self, widget: Any) -> None:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        QTest.mouseClick(widget, Qt.MouseButton.LeftButton)

    def open_history(self) -> Any:
        """Click History; return the menu once it is on screen."""
        page = self.page
        page.history_menu = None
        self.click(page.conversation_bar.history_button)
        wait_until(lambda: page.history_menu is not None, 5, "the History menu")
        menu = page.history_menu
        assert menu is not None
        wait_until(menu.isVisible, 5, "the History menu to show")
        return menu

    def stored(self, conversation_id: int) -> list[tuple[str, str, str | None, str]]:
        records = self.services.storage.chat_messages(conversation_id)
        return [(r.role, r.state, r.provider_id, r.content) for r in records]

    def window_texts(self) -> list[str]:
        """Every text the window holds or gives to a screen reader."""
        from PySide6.QtWidgets import (
            QAbstractButton,
            QLabel,
            QLineEdit,
            QPlainTextEdit,
            QTextEdit,
            QWidget,
        )

        texts: list[str] = []
        for widget in self.window.findChildren(QWidget):
            texts += [widget.accessibleName(), widget.accessibleDescription(), widget.toolTip()]
            if isinstance(widget, QLabel | QAbstractButton | QLineEdit):
                texts.append(widget.text())
            if isinstance(widget, QPlainTextEdit | QTextEdit):
                texts.append(widget.toPlainText())
        texts += [m.accessible_text for m in self.page.chat.messages]
        texts += self.announced
        return texts

    def close(self) -> tuple[float, bool]:
        """Close the window and stop NOVA the way run_gui does. Returns (seconds, clean)."""
        from nova import app

        started = time.monotonic()
        self._stop_watch()
        self.shell.quit()
        self.shell.close()
        self.host.request_stop("window closed")
        deadline_s = self.services.config.settings.kernel.shutdown_timeout_s
        summary = self.host.join(deadline_s + app.GUI_KERNEL_JOIN_MARGIN_S)
        self.services.close()
        from PySide6.QtWidgets import QApplication

        QApplication.processEvents()
        return time.monotonic() - started, summary is not None


# ---------------------------------------------------------------- shared checks


def scan_files(home: Path, canary: str) -> list[str]:
    """Files under ``home`` whose bytes contain the canary (UTF-8 or UTF-16)."""
    needles = (canary.encode(), canary.encode("utf-16-le"))
    found: list[str] = []
    for path in sorted(home.rglob("*")):
        if path.is_file():
            data = path.read_bytes()
            if any(n in data for n in needles):
                found.append(str(path.relative_to(home)))
    return found


def common_start(report: Report, s: Session) -> None:
    report.run(
        "startup",
        "NOVA starts: core services, kernel thread and window",
        lambda: (
            f"running after {s.start_s:.1f}s; window shown: {s.window.isVisible()}"
            if s.window.isVisible()
            else expect(False, "window not visible")
        ),
    )


def common_end(report: Report, s: Session | None, home: Path, canary: str) -> None:
    if s is not None:

        def ui_scan() -> str:
            hits = [t for t in s.window_texts() if canary in t]
            expect(not hits, f"the fake key is shown in {len(hits)} window text(s)")
            return "no window text, accessible name or announcement holds the fake key"

        report.run("key-window", "The fake key appears nowhere in the window", ui_scan)

        def shutdown() -> str:
            seconds, clean = s.close()
            expect(clean, f"the kernel thread did not finish ({seconds:.1f}s)")
            expect(seconds < 15, f"shutdown took {seconds:.1f}s")
            return f"stopped cleanly in {seconds:.1f}s"

        report.run("shutdown", "NOVA stops cleanly and within its deadline", shutdown)

    def files() -> str:
        hits = scan_files(home, canary)
        expect(not hits, f"the fake key is in: {', '.join(hits)}")
        count = sum(1 for p in home.rglob("*") if p.is_file())
        return f"{count} files searched (config, logs, database, WAL): no fake key"

    report.run("key-files", "The fake key is in no file: config, logs, database", files)
    count = AUDIT.count()
    report.add(
        "network",
        "No connection or DNS lookup except loopback during the whole phase",
        "PASS" if count == 0 else "FAIL",
        "0 attempts" if count == 0 else "; ".join(AUDIT.attempts[:5]),
    )


def write_config(home: Path, text: str) -> None:
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(text, encoding="utf-8")


def digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def load_state(state: Path) -> dict[str, Any]:
    path = state / STATE_FILE
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def save_state(state: Path, data: dict[str, Any]) -> None:
    state.mkdir(parents=True, exist_ok=True)
    merged = {**load_state(state), **data}
    (state / STATE_FILE).write_text(json.dumps(merged, indent=2), encoding="utf-8")


def stream_checks(s: Session, kind: str) -> tuple[str, list[str]]:
    """Send a message to the scripted service; return the final text and the partial
    texts the window showed while it streamed."""
    s.type_and_send(f"Please send the {kind} scripted test reply.")
    s.idle()
    return s.page.chat.messages[-1].text, list(s.partials)


# ---------------------------------------------------------------- phases


def phase_chat(report: Report, s: Session, state: Path) -> None:
    from nova.ui.viewmodels.chat import NEW_TITLE, NOVA_LABEL, Sender

    page = s.page

    def default_notice() -> str:
        text = page.empty_notice.label.text()
        expect("No AI service is set up" in text, f"empty chat says {text!r}")
        in_use = [p for p in s.backend.providers().providers if p.in_use]
        expect(not in_use, f"services in use by default: {[p.provider_id for p in in_use]}")
        return "the empty chat says no AI service is set up; none is in use"

    report.run("default-no-ai", "Default settings: no AI service, said honestly", default_notice)

    def nova_answers() -> str:
        s.type_and_send("hello")
        s.idle()
        user, reply = page.chat.messages[-2:]
        expect(user.sender is Sender.USER and user.text == "hello", "question not shown")
        expect(reply.sender is Sender.NOVA, f"reply from {reply.sender}")
        expect(reply.sender_label == NOVA_LABEL, f"label {reply.sender_label!r}")
        expect(reply.state == "complete", f"state {reply.state}")
        return f"answered by {NOVA_LABEL!r}, not by an AI; nothing was sent"

    report.run("offline-reply", "Without an AI service NOVA answers itself", nova_answers)
    s.add_scripted_service()

    def refuses_keys() -> str:
        before = len(page.chat.messages)
        cid = page.chat.conversation_id
        stored = len(s.stored(cid)) if cid is not None else 0
        shaped = "my key is gsk_" + "Zx9" * 14
        for text in (shaped, f"use this: {s.canary}"):
            s.type_and_send(text)
            QTestWait(300)
            expect(len(page.chat.messages) == before, "a key-shaped message was shown")
            expect(page.input_bar.editor.toPlainText() == text, "the text was not kept")
            page.input_bar.editor.clear()
        expect(cid is None or len(s.stored(cid)) == stored, "a key-shaped message was saved")
        expect("API key" in page.hint.text(), f"hint {page.hint.text()!r}")
        expect(s.service is not None and not s.service.requests, "something was sent")
        return "both refused before sending or saving, with an explanation"

    report.run("key-in-chat", "Messages holding a key are refused, not sent or saved", refuses_keys)

    def streaming() -> str:
        writing: list[str] = []
        stop_seen: list[bool] = []

        def watch(_u: object) -> None:
            writing.append(page.reply_bar.status.text())
            stop_seen.append(page.reply_bar.stop_button.isVisible())

        page.bridge.update.connect(watch)
        try:
            final, partials = stream_checks(s, "short")
        finally:
            page.bridge.update.disconnect(watch)
        expected = scripted_text("short")
        reply = page.chat.messages[-1]
        expect(final == expected, "final text differs from what the service sent")
        growing = sorted({len(p) for p in partials if 0 < len(p) < len(expected)})
        expect(len(growing) >= 3, f"only {len(growing)} partial texts shown while streaming")
        expect(reply.sender is Sender.AI, f"reply from {reply.sender}")
        expect(reply.sender_label == DISPLAY_NAME, f"label {reply.sender_label!r}")
        expect(reply.state == "complete", f"state {reply.state}")
        expect(any(stop_seen), "Stop was never visible while the reply streamed")
        expect(any(w for w in writing), "no 'writing' status while the reply streamed")
        expect(s.service is not None and all(s.service.auth_ok), "the key was not sent")
        cid = page.chat.conversation_id
        expect(cid is not None, "no conversation")
        role, st, pid, content = s.stored(cid)[-1]  # type: ignore[arg-type]
        expect((role, st, pid) == ("assistant", "complete", PROVIDER_ID), f"saved {role} {st}")
        expect(content == expected, "saved text differs")
        return (
            f"{len(growing)} growing partial texts shown, then the full reply; labelled "
            f"{reply.sender_label!r}; saved as complete"
        )

    report.run("streaming", "A reply streams into the window, labelled with its writer", streaming)

    def announced() -> str:
        expected = f"{DISPLAY_NAME}: {scripted_text('short')}"
        hits = [a for a in s.announced if a.startswith(DISPLAY_NAME)]
        expect(hits.count(expected) == 1, f"announcements of the reply: {len(hits)}")
        return "the finished reply was announced once, with who wrote it"

    report.run("announce", "Screen readers are told about the finished reply", announced)

    def stop() -> str:
        service = s.service
        assert service is not None
        sent_before = service.chunks_sent
        s.type_and_send("Please send the long scripted test reply.")
        wait_until(lambda: len(s.partials) >= 3, 10, "three streamed pieces")
        s.press(page.reply_bar.stop_button)
        s.idle()
        QTestWait(CHUNK_DELAY_S * 1000 * 4)
        reply = page.chat.messages[-1]
        full = scripted_text("long")
        expect(reply.state == "stopped", f"state {reply.state}")
        expect(reply.state_label == "stopped", f"label {reply.state_label!r}")
        expect(0 < len(reply.text) < len(full), "the partial text was not kept")
        expect(full.startswith(reply.text.strip()), "the kept text differs from what arrived")
        sent = service.chunks_sent - sent_before
        expect(sent < len(chunks_of(full)), f"the service kept sending ({sent} pieces)")
        expect(page.reply_bar.retry_button.isVisible(), "Retry is not offered")
        cid = page.chat.conversation_id
        assert cid is not None
        expect(s.stored(cid)[-1][1] == "stopped", "not saved as stopped")
        expect("stopped" in reply.accessible_text, "screen-reader text lacks the state")
        return f"stopped after {sent} of {len(chunks_of(full))} pieces; partial text kept"

    report.run("stop", "Stop (keyboard) ends the reply and keeps what arrived", stop)

    def retry() -> str:
        service = s.service
        assert service is not None
        cid = page.chat.conversation_id
        assert cid is not None
        users_before = [m for m in s.stored(cid) if m[0] == "user"]
        stopped_text = page.chat.messages[-1].text
        s.press(page.reply_bar.retry_button)
        wait_until(lambda: page.chat.busy, 5, "the retry to start")
        s.idle()
        users_after = [m for m in s.stored(cid) if m[0] == "user"]
        expect(len(users_after) == len(users_before), "the question was stored twice")
        reply = page.chat.messages[-1]
        expect(reply.state == "complete", f"state {reply.state}")
        expect(reply.text == scripted_text("long"), "retried reply differs")
        sent = service.requests[-1]["messages"]
        complete = {r[3] for r in s.stored(cid) if r[:2] == ("assistant", "complete")}
        context = [str(m["content"]) for m in sent if m["role"] == "assistant"]
        expect(context, "no earlier reply was sent as context")
        expect(
            all(c in complete and c != stopped_text for c in context),
            "a stopped or partial reply was sent to the service as context",
        )
        expect(
            sum(1 for m in sent if m["role"] == "user" and "long" in str(m["content"])) == 1,
            "the question was sent twice",
        )
        return (
            f"the same question answered again, not stored twice; context: {len(context)} "
            "complete reply, the stopped part not sent"
        )

    report.run("retry", "Retry (keyboard) asks the last question again, safely", retry)
    first_id = page.chat.conversation_id
    first_title = page.chat.title

    def new_chat() -> str:
        s.click(page.conversation_bar.new_button)
        expect(page.chat.messages == (), "the new chat is not empty")
        expect(page.chat.title == NEW_TITLE, f"title {page.chat.title!r}")
        expect(page.input_bar.editor.hasFocus() or not s.window.isActiveWindow(), "focus")
        s.type_and_send("A second conversation, short please.")
        s.idle()
        expect(page.chat.messages[-1].state == "complete", "reply not complete")
        expect(page.chat.conversation_id != first_id, "same conversation")
        count = len(s.services.storage.list_conversations())
        expect(count == 2, f"{count} conversations saved")
        return "an empty conversation, then answered; 2 conversations saved"

    report.run("new-chat", "New chat starts an empty conversation", new_chat)
    second_id = page.chat.conversation_id

    def history() -> str:
        menu = s.open_history()
        titles = [a.text() for a in menu.actions() if a.isCheckable()]
        expect(len(titles) == 2, f"menu lists {len(titles)} conversations")
        expect(first_title.replace("&", "&&")[:59] in " ".join(titles), "first title missing")
        target = next(a for a in menu.actions() if a.isCheckable() and not a.isChecked())
        target.trigger()
        menu.close()
        expect(page.chat.conversation_id == first_id, "the first conversation did not open")
        stored = s.stored(first_id)  # type: ignore[arg-type]
        shown = page.chat.messages
        expect(len(shown) == len(stored), f"{len(shown)} shown, {len(stored)} saved")
        expect([m.text for m in shown] == [r[3] for r in stored], "texts differ")
        return f"both listed; the first reopened with its {len(shown)} messages"

    report.run("history", "History lists conversations and reopens one", history)

    def delete_all_cancel() -> str:
        page.ask_delete_all()
        bar = page.confirm_bar
        expect(bar.isVisible(), "no confirmation shown")
        expect("2" in bar.question.text(), f"question {bar.question.text()!r}")
        expect(bar.cancel_button.hasFocus() or not s.window.isActiveWindow(), "focus not on Cancel")
        s.press(bar.cancel_button)
        expect(not bar.isVisible(), "confirmation still shown")
        count = len(s.services.storage.list_conversations())
        expect(count == 2, f"{count} conversations left after Cancel")
        return "confirmation asked first (focus on Cancel); Cancel deleted nothing"

    report.run("delete-cancel", "Delete all asks first; Cancel keeps everything", delete_all_cancel)

    def close_while_streaming() -> str:
        page.open_conversation(second_id)  # type: ignore[arg-type]
        s.type_and_send("Please send the long scripted test reply before closing.")
        wait_until(lambda: len(s.partials) >= 3, 10, "streamed pieces")
        QTestWait(1300)  # the partial text is saved at most once a second
        shown = page.chat.messages[-1].text
        save_state(
            state,
            {
                "conversations": [first_id, second_id],
                "first_title": first_title,
                "closed_conversation": second_id,
                "closed_partial_min": min(len(shown), 20),
            },
        )
        return f"{len(shown)} characters shown when NOVA was closed"

    report.run("close-streaming", "NOVA is closed while a reply streams", close_while_streaming)


def QTestWait(ms: float) -> None:  # noqa: N802 - mirrors QTest.qWait
    from PySide6.QtTest import QTest

    QTest.qWait(round(ms))


def phase_crash(report: Report, s: Session, state: Path) -> None:
    page = s.page

    def no_tray_icon() -> str:
        # A process ended abruptly never removes its tray icon, so Windows would keep a
        # dead NOVA icon in the notification area after this phase (see run_phase).
        expect(not s.backend.preferences().tray_icon, "the tray icon setting is on")
        expect(s.shell.tray is None, "a tray icon is shown; it would be left behind")
        return "the tray icon is off for this phase, so the abrupt end leaves none behind"

    report.run("crash-no-tray", "No tray icon is left behind by the abrupt end", no_tray_icon)
    s.add_scripted_service()
    page.new_conversation()

    def streaming() -> str:
        s.type_and_send("Please send the long scripted test reply, then crash.")
        wait_until(lambda: len(s.partials) >= 3, 10, "streamed pieces")
        QTestWait(1300)
        cid = page.chat.conversation_id
        save_state(state, {"crashed_conversation": cid})
        return f"{len(page.chat.messages[-1].text)} characters shown; ending abruptly now"

    report.run("crash-streaming", "A reply streams when the process ends abruptly", streaming)


def phase_reopen(report: Report, s: Session, state: Path) -> None:
    from nova.ui.viewmodels.chat import NEW_TITLE

    page = s.page
    expected = load_state(state)

    def persisted() -> str:
        expect(expected, "no record from the earlier phases")
        convs = s.services.storage.list_conversations()
        ids = {c.id for c in convs}
        wanted = {*expected["conversations"], expected["crashed_conversation"]}
        expect(wanted <= ids, f"missing conversations: {sorted(wanted - ids)}")
        titles = [c.title for c in convs]
        expect(expected["first_title"] in titles, "the first conversation's title changed")
        menu = s.open_history()
        listed = [a for a in menu.actions() if a.isCheckable()]
        menu.close()
        expect(len(listed) == len(convs), f"menu lists {len(listed)} of {len(convs)}")
        return f"{len(convs)} conversations kept after the restart and listed in History"

    report.run("history-persists", "History is still there after restarting NOVA", persisted)

    def cut_off(key: str, what: str) -> Callable[[], str]:
        def body() -> str:
            cid = expected[key]
            page.open_conversation(cid)
            reply = page.chat.messages[-1]
            expect(reply.state == "interrupted", f"state {reply.state}")
            expect(reply.state_label == "cut off", f"label {reply.state_label!r}")
            expect(len(reply.text) >= 1, "the partial text was lost")
            expect(scripted_text("long").startswith(reply.text.strip()), "the kept text differs")
            expect(s.stored(cid)[-1][1] == "interrupted", "not saved as interrupted")
            return f"shown as 'cut off' with the {len(reply.text)} characters received ({what})"

        return body

    report.run(
        "interrupted-close",
        "A reply cut by closing NOVA is kept and marked",
        cut_off("closed_conversation", "window closed"),
    )
    report.run(
        "interrupted-crash",
        "A reply cut by a crash is recovered at the next start",
        cut_off("crashed_conversation", "process ended abruptly"),
    )

    def retry_after_restart() -> str:
        s.add_scripted_service()
        expect(page.reply_bar.retry_button.isVisible(), "Retry not offered")
        s.click(page.reply_bar.retry_button)
        wait_until(lambda: page.chat.busy, 5, "the retry to start")
        s.idle()
        expect(page.chat.messages[-1].state == "complete", "not complete")
        return "the cut-off reply was retried and completed"

    report.run(
        "retry-restart", "Retry works on a reply cut off before the restart", retry_after_restart
    )

    def delete_all() -> str:
        page.ask_delete_all()
        bar = page.confirm_bar
        expect(bar.isVisible(), "no confirmation shown")
        s.click(bar.confirm_button)
        expect(not bar.isVisible(), "confirmation still shown")
        expect(s.services.storage.list_conversations() == [], "conversations left")
        expect(page.chat.messages == () and page.chat.title == NEW_TITLE, "window not empty")
        db = s.home / "data" / "nova.db"
        with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
            rows = conn.execute("SELECT count(*) FROM chat_messages").fetchone()[0]
        expect(rows == 0, f"{rows} messages left in the database")
        return "confirmed: every conversation and message deleted from the database"

    report.run("delete-all", "Delete all, confirmed, deletes everything", delete_all)


def phase_final(report: Report, s: Session, _state: Path) -> None:
    def empty() -> str:
        expect(s.services.storage.list_conversations() == [], "conversations came back")
        menu = s.open_history()
        texts = [a.text() for a in menu.actions()]
        menu.close()
        expect("No saved conversations" in texts, f"menu: {texts}")
        return "still empty after a restart; History says 'No saved conversations'"

    report.run("deleted-stays", "Deleted history stays deleted after restarting", empty)


def phase_privacy(report: Report, s: Session, _state: Path) -> None:
    from nova.ai.providers import key_name
    from nova.ui.viewmodels.chat import NOVA_LABEL, Sender

    s.window.show_page("settings")
    section = s.window.settings_page.providers
    groq = section.rows["groq"]

    def note() -> str:
        expect(section.local_only.isVisible(), "the local-only note is hidden")
        expect(groq.switch.isChecked(), "Groq (from config.toml) is not switched on")
        return "the card says local only is on; Groq is listed from config.toml"

    report.run("local-only-note", "AI services card shows that local only is on", note)

    def save_key() -> str:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        groq.key_field.setFocus()
        QTest.keyClicks(groq.key_field, s.canary)
        expect(groq.key_field.echoMode().name == "Password", "the key field is not masked")
        QTest.keyClick(groq.key_field, Qt.Key.Key_Return)
        expect(groq.key_field.text() == "", "the field still holds the key")
        message = groq.message.text()
        expect("saved" in message.lower(), f"message {message!r}")
        expect(s.canary not in message, "the key is echoed")
        stored = s.services.secrets.get(key_name("groq"))
        expect(stored is not None, "not in the key store")
        wait_until(lambda: "saved" in groq.key_status.text().lower(), 5, "the key status")
        return "saved in the key store; field emptied at once; the key is never shown"

    report.run("save-key", "Save key: masked field, emptied, key never shown", save_key)

    def check_refused() -> str:
        expect(not groq.check_button.isEnabled(), "Check key is offered with local only on")
        result = s.backend.check_provider("groq")
        expect(not result.ok, f"check accepted: {result.message!r}")
        QTestWait(500)
        expect(AUDIT.count() == 0, "a connection was attempted")
        return f"refused: {result.message}"

    report.run("check-refused", "Check key is refused while local only is on", check_refused)

    def chat_local_only() -> str:
        s.window.show_page("chat")
        text = s.page.empty_notice.label.text()
        expect("Local only is on" in text, f"empty chat says {text!r}")
        s.type_and_send("hello")
        s.idle()
        reply = s.page.chat.messages[-1]
        expect(reply.sender is Sender.NOVA and reply.sender_label == NOVA_LABEL, "not NOVA")
        expect("turned off" in reply.text.lower(), "the reply does not say cloud AI is off")
        expect(AUDIT.count() == 0, "a connection was attempted")
        return "NOVA (not AI) explains that cloud AI is turned off; nothing was sent"

    report.run(
        "local-only-chat",
        "local_only: a configured service with a key gets nothing",
        chat_local_only,
    )

    def controls() -> str:
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        s.window.show_page("settings")
        gemini = section.rows["gemini"]
        gemini.switch.setFocus()
        QTest.keyClick(gemini.switch, Qt.Key.Key_Space)
        order = s.services.storage.get_setting("ai:providers")
        expect(order == ["groq", "gemini"], f"order after switching on: {order}")
        s.click(gemini.up_button)
        order = s.services.storage.get_setting("ai:providers")
        expect(order == ["gemini", "groq"], f"order after Move up: {order}")
        groq.model_field.setText("not a model name")
        s.click(groq.save_model_button)
        expect(groq.message.property("role") == "error", "a bad model name was accepted")
        groq.model_field.setText("llama-3.1-8b-instant")
        s.click(groq.save_model_button)
        expect(groq.message.property("role") == "notice", groq.message.text())
        raw: object = s.services.storage.get_setting("ai:models")
        models = cast("dict[str, str]", raw) if isinstance(raw, dict) else {}
        expect(models.get("groq") == "llama-3.1-8b-instant", f"models {models}")
        s.click(section.reset_button)
        expect(s.services.storage.get_setting("ai:providers") is None, "reset kept the order")
        expect(section.view.source != "saved", "still using the saved list")
        s.click(groq.remove_key_button)
        expect(s.services.secrets.get(key_name("groq")) is None, "the key is still stored")
        expect(not groq.remove_key_button.isEnabled(), "Remove key still offered")
        expect(AUDIT.count() == 0, "a connection was attempted")
        return "switch, Move up, model (bad refused, good saved), Reset, Remove key; nothing sent"

    report.run("provider-controls", "AI services controls change and save the settings", controls)


def phase_nokey(report: Report, s: Session, _state: Path) -> None:
    from nova.ui.viewmodels.chat import Sender

    def explains() -> str:
        s.type_and_send("hello")
        s.idle()
        reply = s.page.chat.messages[-1]
        expect(reply.sender is Sender.NOVA, f"reply from {reply.sender}")
        expect("no api key" in reply.text.lower(), "the reply does not say a key is missing")
        expect(AUDIT.count() == 0, "a connection was attempted")
        return "NOVA (not AI) says no API key is saved for Groq; nothing was sent"

    report.run("no-key-chat", "A service without a key is never contacted", explains)

    def check() -> str:
        s.window.show_page("settings")
        row = s.window.settings_page.providers.rows["groq"]
        expect(not row.check_button.isEnabled(), "Check key offered without a key")
        result = s.backend.check_provider("groq")
        QTestWait(500)
        expect(not result.ok or "nothing was sent" in result.message.lower(), result.message)
        expect(AUDIT.count() == 0, "a connection was attempted")
        return f"Check key without a key: {result.message}"

    report.run("no-key-check", "Check key without a key sends nothing", check)


def phase_scale(report: Report, s: Session, state: Path) -> None:
    from PySide6.QtWidgets import QApplication

    from tests.gui import layout_probe

    scale = os.environ.get("QT_SCALE_FACTOR", "1")
    s.add_scripted_service()

    def streams() -> str:
        final, partials = stream_checks(s, "short")
        expect(final == scripted_text("short"), "final text differs")
        expect(len({len(p) for p in partials}) >= 3, "not streamed")
        return f"streamed in {len(partials)} updates at scale {scale}"

    report.run("scale-streaming", f"Streaming at {scale}x", streams)

    def layout() -> str:
        found: list[str] = []
        for page_key in ("chat", "settings"):
            s.window.show_page(page_key)
            QApplication.processEvents()
            found += layout_probe.problems(s.window, f"{page_key} at {scale}x")
            shot = state / f"scale-{scale}-{page_key}.png"
            s.window.grab().save(str(shot))
        expect(not found, "; ".join(found[:5]))
        return "Chat (with a reply) and Settings (AI services): nothing cut off or overlapping"

    report.run("scale-layout", f"Layout of Chat and Settings at {scale}x", layout)


PHASES: dict[str, tuple[Callable[[Report, Session, Path], None], str | None]] = {
    "chat": (phase_chat, None),
    "crash": (phase_crash, None),
    "reopen": (phase_reopen, None),
    "final": (phase_final, None),
    "privacy": (
        phase_privacy,
        '[privacy]\nlocal_only = true\n\n[ai]\nproviders = ["groq"]\n',
    ),
    "nokey": (phase_nokey, '[ai]\nproviders = ["groq"]\n'),
    "scale": (phase_scale, None),
}


@dataclass
class Outcome:
    report: Report
    crashed: bool = False


def run_phase(phase: str, home: Path, state: Path, canary: str) -> Outcome:
    from PySide6.QtWidgets import QApplication

    from nova.ui import platform

    platform.system_prefers_reduced_motion = lambda: True  # steady frames, less CPU
    body, config = PHASES[phase]
    report = Report(phase, canary)
    if config is not None:
        write_config(home, config)
    if QApplication.instance() is None:
        QApplication(["nova-m7-probe"])
    report.add(
        "audit-control",
        "The network audit records and blocks a test connection (positive control)",
        "PASS" if AUDIT.positive_control() else "FAIL",
        f"connection to {CONTROL_ADDRESS} (documentation-only address) blocked and seen",
    )
    if phase == "crash":
        # Ended abruptly, NOVA cannot remove its tray icon: Windows would show a dead
        # icon until the mouse passes over it. NOVA's own setting turns it off here.
        os.environ[CRASH_TRAY_SETTING] = "false"
    session: Session | None = None
    try:
        session = Session(home, canary)
        common_start(report, session)
        body(report, session, state)
    except CheckFailedError as exc:
        report.add("phase", f"phase {phase} could not continue", "FAIL", str(exc))
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc} {traceback.format_exc(limit=4)[-400:]}"
        report.add("phase", f"phase {phase} could not continue", "FAIL", detail)
    if phase == "crash":
        return Outcome(report, crashed=True)
    common_end(report, session, home, canary)
    return Outcome(report)


CRASH_TRAY_SETTING = "NOVA_UI__TRAY_ICON"


def end_abruptly(ok: bool) -> None:
    """End this process at once, as Task Manager's "End task" would: no shutdown, no
    cleanup, nothing flushed by NOVA. Exit code 0 on Windows if the checks before it
    passed (1 otherwise); killed by SIGKILL elsewhere."""
    sys.stdout.flush()
    sys.stderr.flush()
    if sys.platform == "win32":
        import ctypes

        kernel32: Any = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)  # noqa: B009
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p  # a 64-bit handle
        kernel32.TerminateProcess.argtypes = (ctypes.c_void_p, ctypes.c_uint)
        kernel32.TerminateProcess(kernel32.GetCurrentProcess(), 0 if ok else 1)
        raise SystemExit(f"TerminateProcess failed (error {ctypes.get_last_error()})")
    sigkill: int = getattr(signal, "SIGKILL")  # noqa: B009 - not on Windows (handled above)
    os.kill(os.getpid(), sigkill)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tests.gui.m7_probe")
    parser.add_argument("phase", choices=sorted(PHASES))
    parser.add_argument("--home", type=Path, required=True, help="isolated NOVA_HOME")
    parser.add_argument("--state", type=Path, required=True, help="shared folder for results")
    args = parser.parse_args(argv)
    canary = os.environ.get("NOVA_VERIFY_CANARY") or "nova-verify-" + secrets.token_hex(16)
    AUDIT.install()
    args.state.mkdir(parents=True, exist_ok=True)
    outcome = run_phase(args.phase, args.home, args.state, canary)
    report = outcome.report
    out = args.state / f"{args.phase}-{os.environ.get('QT_SCALE_FACTOR', '1')}.json"
    out.write_text(json.dumps(report.results, indent=2), encoding="utf-8")
    print("RESULT:", "PASS" if report.ok else "FAIL", flush=True)
    if outcome.crashed:
        end_abruptly(report.ok)
    return 0 if report.ok else 1


def phases_in_order() -> Iterator[str]:
    yield from ("chat", "crash", "reopen", "final", "privacy", "nokey", "scale")


if __name__ == "__main__":
    sys.exit(main())
