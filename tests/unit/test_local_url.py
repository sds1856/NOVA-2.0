"""Local endpoint rules (plan finding C1; security tests S21 and S22).

S21: only the exact text ``http://127.0.0.1:<port 1024-65535>`` is a local endpoint.
S22: every new local connection is checked against its real peer address before
anything is written; proxy settings are ignored for local requests.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpcore
import pytest

from nova.ai.errors import NetworkOfflineError, ProviderUnavailableError
from nova.ai.providers.chat_completions import (
    ChatCompletionsProvider,
    Endpoint,
    PeerCheckedTransport,
    local_port,
    local_url,
)
from nova.ai.types import ChatMessage, ChatOptions, ProviderKind, Role

PORT = 8080

REFUSED = [
    "http://localhost:8080",
    "http://LOCALHOST:8080",
    "http://127.0.0.2:8080",
    "http://127.1:8080",
    "http://127.0.0.01:8080",
    "http://2130706433:8080",
    "http://0x7f000001:8080",
    "http://192.168.1.10:8080",
    "http://10.0.0.1:8080",
    "http://0.0.0.0:8080",
    "http://[::1]:8080",
    "http://[::ffff:127.0.0.1]:8080",
    "http://[fe80::1]:8080",
    "http://user:pass@127.0.0.1:8080",
    "http://user@127.0.0.1:8080",
    "http://127.0.0.1@evil.example:8080",
    "http://127.0.0.1:8080/",
    "http://127.0.0.1:8080/path",
    "http://127.0.0.1:8080?q=1",
    "http://127.0.0.1:8080#f",
    "http://127.0.0.1:0",
    "http://127.0.0.1:1023",
    "http://127.0.0.1:65536",
    "http://127.0.0.1:99999",
    "http://127.0.0.1:08080",
    "http://127.0.0.1:0x1f90",
    "http://127.0.0.1:+8080",
    "http://127.0.0.1:8080.0",
    "http://127.0.0.1",
    "http://127.0.0.1:",
    "http://127%2E0%2E0%2E1:8080",
    "http://%31%32%37.0.0.1:8080",
    "http://127.0.0.1:%38080",
    "https://127.0.0.1:8080",
    "HTTP://127.0.0.1:8080",
    "http:/127.0.0.1:8080",
    "http//127.0.0.1:8080",
    "ws://127.0.0.1:8080",
    "http://127.0.0.1:\uff18\uff10\uff18\uff10",  # fullwidth digits
    "http://127\u30020\u30020\u30021:8080",  # ideographic full stops
    "http://\u0661\u0662\u0667.0.0.1:8080",  # Arabic-Indic digits
    "http://127.0.0.1:8080\n",
    " http://127.0.0.1:8080",
    "http://127.0.0.1:8080 ",
    "http://127.0.0.1:80\x0080",
    "",
]


@pytest.mark.parametrize("url", REFUSED)
def test_s21_anything_but_the_exact_local_form_is_refused(url: str) -> None:
    with pytest.raises(ValueError, match=r"exactly http://127\.0\.0\.1"):
        local_port(url)
    with pytest.raises(ValueError, match="local endpoint"):
        Endpoint(url, "model", kind=ProviderKind.LOCAL)


@pytest.mark.parametrize("port", [1024, 8080, 49152, 65535])
def test_s21_valid_local_endpoints(port: int) -> None:
    url = f"http://127.0.0.1:{port}"
    assert local_port(url) == port
    assert local_url(port) == url
    endpoint = Endpoint(url, "model", kind=ProviderKind.LOCAL)
    assert endpoint.client_base == url + "/v1"


@pytest.mark.parametrize("port", [0, 80, 1023, 65536, -1])
def test_s21_local_url_refuses_bad_ports(port: int) -> None:
    with pytest.raises(ValueError, match="local endpoint"):
        local_url(port)


def test_s21_cloud_endpoints_stay_https_only() -> None:
    with pytest.raises(ValueError, match="https"):
        Endpoint("http://127.0.0.1:8080", "model")  # cloud is the default kind
    assert Endpoint("https://api.example.com/v1", "m").client_base == "https://api.example.com/v1"


# ---------------------------------------------------------------- S22: peer check


class SessionKey:
    def reveal_for_request(self) -> str:
        return "per-session-test-key"


def _reply() -> bytes:
    events: list[dict[str, object]] = [
        {"choices": [{"delta": {"content": "Hello"}}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
    ]
    body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
    data = body.encode()
    head = (
        "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\n"
        f"Content-Length: {len(data)}\r\nConnection: close\r\n\r\n"
    ).encode()
    return head + data


class FakeStream(httpcore.AsyncNetworkStream):
    """A connection whose reported peer address the test chooses."""

    def __init__(self, peer: tuple[str, int], reply: bytes) -> None:
        self.peer = peer
        self.written = b""
        self.closed = False
        self._reply = reply

    async def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        part, self._reply = self._reply[:max_bytes], self._reply[max_bytes:]
        return part

    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.written += buffer

    async def aclose(self) -> None:
        self.closed = True

    def get_extra_info(self, info: str) -> Any:
        return self.peer if info == "server_addr" else None


class FakeBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, peer: tuple[str, int]) -> None:
        self.peer = peer
        self.connects: list[tuple[str, int]] = []
        self.streams: list[FakeStream] = []

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        self.connects.append((host, port))
        stream = FakeStream(self.peer, _reply())
        self.streams.append(stream)
        return stream

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


def local_provider(
    backend: httpcore.AsyncNetworkBackend | None, port: int = PORT
) -> ChatCompletionsProvider:
    return ChatCompletionsProvider(
        "local",
        display_name="Local AI",
        endpoint=Endpoint(f"http://127.0.0.1:{port}", "qwen3", kind=ProviderKind.LOCAL),
        key=SessionKey,
        network_backend=backend,
    )


async def collect(provider: ChatCompletionsProvider) -> str:
    text = ""
    async for chunk in provider.chat([ChatMessage(Role.USER, "secret question")], ChatOptions()):
        text += chunk.text
    return text


def test_a_local_provider_is_local() -> None:
    assert local_provider(None).kind is ProviderKind.LOCAL


async def test_s22_the_right_peer_gets_the_request() -> None:
    backend = FakeBackend(("127.0.0.1", PORT))
    assert await collect(local_provider(backend)) == "Hello"
    assert backend.connects == [("127.0.0.1", PORT)]
    sent = backend.streams[0].written
    assert sent.startswith(b"POST /v1/chat/completions HTTP/1.1")
    assert b"Authorization: Bearer per-session-test-key" in sent
    assert b"secret question" in sent


@pytest.mark.parametrize(
    "peer",
    [
        ("127.0.0.2", PORT),
        ("192.0.2.1", PORT),
        ("127.0.0.1", PORT + 1),
        ("::1", PORT),
        ("::ffff:127.0.0.1", PORT),
    ],
)
async def test_s22_another_peer_address_aborts_before_anything_is_sent(
    peer: tuple[str, int],
) -> None:
    backend = FakeBackend(peer)
    with pytest.raises(ProviderUnavailableError, match="nothing was sent") as caught:
        await collect(local_provider(backend))
    assert not isinstance(caught.value, NetworkOfflineError)
    stream = backend.streams[0]
    assert stream.written == b""  # not the request line, not the key, not the message
    assert stream.closed


async def test_s22_proxy_settings_are_ignored_for_local_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://192.0.2.1:3128")
    monkeypatch.setenv("NO_PROXY", "")
    backend = FakeBackend(("127.0.0.1", PORT))
    assert await collect(local_provider(backend)) == "Hello"
    assert backend.connects == [("127.0.0.1", PORT)]  # straight to the server, no proxy


async def test_s22_the_transport_refuses_other_hosts_and_schemes() -> None:
    import httpx

    backend = FakeBackend(("127.0.0.1", PORT))
    async with httpx.AsyncClient(transport=PeerCheckedTransport(PORT, backend)) as client:
        for url in (
            f"http://192.0.2.1:{PORT}/v1/models",
            f"http://127.0.0.1:{PORT + 1}/v1/models",
            f"http://localhost:{PORT}/v1/models",
            f"https://127.0.0.1:{PORT}/v1/models",
        ):
            with pytest.raises(httpx.ConnectError):
                await client.get(url)
    assert backend.connects == []  # refused before any connection was opened


async def test_s22_redirects_are_not_followed() -> None:
    reply = b"HTTP/1.1 302 Found\r\nLocation: http://192.0.2.1/\r\nContent-Length: 0\r\n\r\n"

    class RedirectBackend(FakeBackend):
        async def connect_tcp(self, host: str, port: int, *args: Any, **kwargs: Any) -> Any:
            self.connects.append((host, port))
            stream = FakeStream(self.peer, reply)
            self.streams.append(stream)
            return stream

    backend = RedirectBackend(("127.0.0.1", PORT))
    with pytest.raises(ProviderUnavailableError):
        await collect(local_provider(backend))
    assert backend.connects == [("127.0.0.1", PORT)]


async def test_s22_a_local_server_that_is_down_is_unavailable_not_offline() -> None:
    server = await asyncio.start_server(lambda r, w: None, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    server.close()
    await server.wait_closed()
    with pytest.raises(ProviderUnavailableError, match="not reachable") as caught:
        await collect(local_provider(None, port))
    assert not isinstance(caught.value, NetworkOfflineError)


async def test_s22_a_real_loopback_connection_passes_the_peer_check() -> None:
    received: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        received.append(await reader.readuntil(b"\r\n\r\n"))
        writer.write(_reply())
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        assert await collect(local_provider(None, port)) == "Hello"
    finally:
        server.close()
        await server.wait_closed()
    assert received[0].startswith(b"POST /v1/chat/completions")
