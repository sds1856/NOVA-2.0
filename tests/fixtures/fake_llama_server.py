"""A scripted stand-in for ``llama-server`` (tests only; CI never downloads a model).

Started by NOVA's real Process Supervisor as ``python -I -c <runner> <llama options>``.
It reads the same options NOVA gives the real server, binds only ``--host``/``--port``
(127.0.0.1), and behaves like llama-server where NOVA depends on it:

* ``GET /health`` needs no key: 503 while "loading", then 200.
* Every other route needs ``Authorization: Bearer <--api-key>``, else 401 (S24).
* ``POST /v1/chat/completions`` streams a short reply; ``GET /v1/models`` lists the
  ``--alias``; ``POST /tokenize`` returns one token per UTF-8 byte.

Like llama-server, it "thinks" unless started with ``--reasoning off``: the reply then
is hidden reasoning (``reasoning_content``) and no visible text.

The "model" file named by ``--model`` is JSON that scripts the run:
``load_delay_s``, ``exit_at_start`` (exit code before binding), ``max_life_s``,
``unknown_options`` (comma-separated options this "older build" rejects, exiting 1
as llama-server does), ``think_tags`` (the model writes ``<think>`` into its visible reply anyway).
It never contacts anything: it only listens on 127.0.0.1.
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ARGS = sys.argv[1:]


def option(name: str) -> str:
    return ARGS[ARGS.index(name) + 1]


HOST = option("--host")
PORT = int(option("--port"))
KEY = option("--api-key")
ALIAS = option("--alias")
with open(option("--model"), encoding="utf-8") as handle:
    SCRIPT: dict[str, object] = json.load(handle)

REJECTED = str(SCRIPT.get("unknown_options", "")).split(",")  # e.g. "--reasoning"
for unknown in REJECTED:
    if unknown and unknown in ARGS:
        print(f"error: invalid argument: {unknown}", file=sys.stderr)
        sys.exit(1)

THINKING = "--reasoning" not in ARGS or option("--reasoning") != "off"

if SCRIPT.get("exit_at_start"):
    sys.exit(int(str(SCRIPT["exit_at_start"])))

READY_AT = time.monotonic() + float(str(SCRIPT.get("load_delay_s", 0)))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def _send(self, status: int, payload: object) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        return self.headers.get("Authorization") == f"Bearer {KEY}"

    def do_GET(self) -> None:
        if self.path == "/health":
            if time.monotonic() < READY_AT:
                self._send(503, {"error": {"code": 503, "message": "Loading model"}})
            else:
                self._send(200, {"status": "ok"})
            return
        if not self._authorized():
            self._send(401, {"error": {"code": 401, "message": "Invalid API Key"}})
            return
        if self.path in ("/v1/models", "/models"):
            self._send(200, {"data": [{"id": ALIAS}]})
            return
        self._send(404, {"error": {"code": 404, "message": "not found"}})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(length) or b"{}")
        if not self._authorized():
            self._send(401, {"error": {"code": 401, "message": "Invalid API Key"}})
            return
        if self.path == "/tokenize":
            content = str(body.get("content", ""))
            self._send(200, {"tokens": list(range(len(content.encode("utf-8"))))})
            return
        if self.path != "/v1/chat/completions":
            self._send(404, {"error": {"code": 404, "message": "not found"}})
            return
        count = len(body.get("messages", []))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()
        if THINKING:  # the whole budget goes to hidden reasoning, as seen with Qwen3
            parts: tuple[tuple[str, str], ...] = (("reasoning_content", "Okay, the user"),)
        else:
            reply = f"reply to {count} message(s) from {ALIAS}"
            parts = (("content", "Local "), ("content", reply))
            if SCRIPT.get("think_tags"):
                parts = (("content", "<think>\nhmm\n</think>\n\n"), *parts)
        for name, part in parts:
            event = {"choices": [{"delta": {name: part}}]}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
        prompt_n = sum(len(str(m.get("content", "")).encode()) for m in body.get("messages", []))
        done: dict[str, object] = {
            "choices": [{"delta": {}, "finish_reason": "stop"}],
            "timings": {
                "prompt_n": prompt_n,
                "prompt_ms": 5.0,
                "prompt_per_second": prompt_n / 0.005,
                "predicted_n": 2,
                "predicted_ms": 10.0,
                "predicted_per_second": 200.0,
            },
        }
        self.wfile.write(f"data: {json.dumps(done)}\n\ndata: [DONE]\n\n".encode())


def main() -> None:
    try:
        server = ThreadingHTTPServer((HOST, PORT), Handler)
    except OSError:
        sys.exit(4)  # the port is taken
    life = float(str(SCRIPT.get("max_life_s", 120)))
    stopper = threading.Timer(life, server.shutdown)  # never outlive a broken test
    stopper.daemon = True
    stopper.start()
    server.serve_forever()


main()
