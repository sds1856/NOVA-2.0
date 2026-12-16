"""M6: cloud AI wired into NOVA: [ai] settings, keys in Credential Manager, the console
commands, and "no key / local only / not listed = no traffic".

HTTP goes to ``httpx.MockTransport`` (in-process); the autouse network guard fails any
test that tries a real connection. Replies from the mock imitate a service; they are
test data, never shown to a user as AI answers.
"""

from __future__ import annotations

import io
import json
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

from nova import app
from nova.ai.providers.chat_completions import ChatCompletionsProvider
from nova.ai.router import ProviderState
from nova.core.health import ServiceState
from nova.core.secret_store import UnavailableSecretStore
from tests.fakes import MemoryKeyring, memory_store_factory

KEY = "integration-dummy-ai-key-0123456789ABCDEF"


class FakeServices:
    """Records every HTTP request the adapters make and answers it."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], httpx.Response] = self.hello

    @staticmethod
    def hello(_: httpx.Request) -> httpx.Response:
        events = [
            {"choices": [{"delta": {"content": "Hel"}, "finish_reason": None}]},
            {"choices": [{"delta": {"content": "lo"}, "finish_reason": "stop"}]},
        ]
        body = "".join(f"data: {json.dumps(e)}\n\n" for e in events) + "data: [DONE]\n\n"
        return httpx.Response(200, content=body.encode())

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        return self.answer(request)


@pytest.fixture
def services_http(monkeypatch: pytest.MonkeyPatch) -> FakeServices:
    fake = FakeServices()
    real_client = ChatCompletionsProvider._client  # pyright: ignore[reportPrivateUsage]

    def client(self: ChatCompletionsProvider) -> httpx.AsyncClient:
        self._transport = httpx.MockTransport(fake.handle)  # pyright: ignore[reportPrivateUsage]
        return real_client(self)

    monkeypatch.setattr(ChatCompletionsProvider, "_client", client)
    return fake


@pytest.fixture
def keyring() -> MemoryKeyring:
    return MemoryKeyring()


def write_config(nova_home: Path, text: str) -> None:
    nova_home.mkdir(parents=True, exist_ok=True)
    (nova_home / "config.toml").write_text(text, encoding="utf-8")


def run(
    command: Callable[..., int],
    *args: object,
    keyring: MemoryKeyring,
    read_secret: Callable[[str], str] | None = None,
) -> tuple[int, str]:
    out = io.StringIO()
    extra: dict[str, object] = {} if read_secret is None else {"read_secret": read_secret}
    code = command(*args, secret_store_factory=memory_store_factory(keyring), out=out, **extra)
    return code, out.getvalue()


def save_key(keyring: MemoryKeyring, provider_id: str = "groq") -> None:
    code, text = run(app.set_key, provider_id, keyring=keyring, read_secret=lambda _p: KEY)
    assert code == app.EXIT_OK, text


# ---------------------------------------------------------------- defaults: no traffic


def test_by_default_no_provider_is_set_up_and_nothing_is_sent(
    keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    code, text = run(app.ask, "hello", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert text.startswith("[NOVA, not AI]\nAI is unavailable, so I can't answer that: No AI")
    assert services_http.requests == []


def test_a_saved_key_is_not_used_until_the_provider_is_listed(
    keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    code, text = run(app.set_key, "groq", keyring=keyring, read_secret=lambda _p: KEY)
    assert code == app.EXIT_OK
    assert "listed in [ai] providers" in text
    code, _ = run(app.ask, "hello", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert services_http.requests == []


def test_a_listed_provider_without_a_key_is_not_set_up_and_never_contacted(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq"]\n')
    code, text = run(app.ask, "hello", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert "- Groq: No API key is saved for Groq." in text
    assert "nova --set-key groq" in text
    assert services_http.requests == []
    svc = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory(keyring)
    )
    try:
        assert svc.ai.status()[0].state is ProviderState.NOT_SET_UP
        state, reason = svc.health.services["ai"].state, svc.health.services["ai"].reason
        assert state is ServiceState.DEGRADED
        assert "No API key is saved for Groq" in reason
        report = app.render_diagnostics(svc)
        assert "provider       Groq (cloud): not_set_up" in report
        assert "privacy        groq: Messages are sent to Groq" in report
    finally:
        svc.close()


# ---------------------------------------------------------------- a working provider


def test_ask_streams_the_reply_and_labels_the_writer(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq"]\n')
    save_key(keyring)
    code, text = run(app.ask, "  hi there ", keyring=keyring)
    assert (code, text) == (app.EXIT_OK, "[Groq]\nHello\n")
    request = services_http.requests[0]
    assert request.url.host == "api.groq.com"
    assert request.headers["authorization"] == f"Bearer {KEY}"
    assert json.loads(request.content)["messages"] == [{"role": "user", "content": "hi there"}]


def test_commands_never_reach_a_provider(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq"]\n')
    save_key(keyring)
    code, text = run(app.ask, "/providers", keyring=keyring)
    assert code == app.EXIT_OK
    assert text.startswith("[NOVA, not AI]\nAI providers, in the order NOVA asks them:")
    assert "- Groq (cloud): ready" in text
    assert services_http.requests == []


def test_fallback_to_the_next_provider_after_a_refused_key(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq", "gemini"]\n')
    save_key(keyring, "groq")
    save_key(keyring, "gemini")

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.groq.com":
            return httpx.Response(401, json={"error": {"message": f"bad key {KEY}"}})
        return FakeServices.hello(request)

    services_http.answer = answer
    code, text = run(app.ask, "hello", keyring=keyring)
    assert (code, text) == (app.EXIT_OK, "[Google Gemini]\nHello\n")
    assert [r.url.host for r in services_http.requests] == [
        "api.groq.com",
        "generativelanguage.googleapis.com",
    ]


def test_a_cut_off_reply_is_reported_as_such(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq"]\n')
    save_key(keyring)
    body = 'data: {"choices": [{"delta": {"content": "Hel"}}]}\n\n'
    services_http.answer = lambda _r: httpx.Response(200, content=body.encode())
    code, text = run(app.ask, "hello", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert text == "[Groq]\nHel\n[The reply was cut off: The reply from Groq ended early]\n"


# ---------------------------------------------------------------- local only


def test_local_only_sends_nothing_even_with_a_key(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[privacy]\nlocal_only = true\n[ai]\nproviders = ["groq"]\n')
    save_key(keyring)
    code, text = run(app.ask, "hello", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert "Cloud AI is turned off" in text
    code, text = run(app.check_provider, "groq", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert "Nothing was sent" in text
    assert services_http.requests == []


# ---------------------------------------------------------------- keys


def test_keys_go_only_to_credential_manager(
    nova_home: Path, keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    write_config(nova_home, '[ai]\nproviders = ["groq"]\n')
    code, text = run(app.set_key, "groq", keyring=keyring, read_secret=lambda _p: f"  {KEY}\n")
    assert code == app.EXIT_OK
    assert KEY not in text
    assert "https://console.groq.com/keys" in text
    assert list(keyring.data.values()) == [KEY]  # stripped, in the keyring
    run(app.ask, "hello", keyring=keyring)
    for path in nova_home.rglob("*"):
        if path.is_file():
            assert KEY.encode() not in path.read_bytes(), path


def test_set_key_refuses_empty_keys_and_unknown_ids(keyring: MemoryKeyring) -> None:
    code, text = run(app.set_key, "groq", keyring=keyring, read_secret=lambda _p: "   ")
    assert (code, text.splitlines()[-1]) == (
        app.EXIT_DEGRADED,
        "Nothing saved (the key was empty).",
    )
    code, text = run(app.set_key, "nosuch", keyring=keyring, read_secret=lambda _p: KEY)
    assert code == app.EXIT_DEGRADED
    assert text.startswith("Unknown AI provider 'nosuch'. Known: groq, gemini, openrouter.")
    assert keyring.data == {}


def test_set_key_without_credential_manager_saves_nothing() -> None:
    # Never the real store: on Windows that would overwrite the user's real saved key.
    def unavailable(**_: object) -> UnavailableSecretStore:
        return UnavailableSecretStore("not on this OS")

    out = io.StringIO()
    code = app.set_key(
        "groq", secret_store_factory=unavailable, read_secret=lambda _p: KEY, out=out
    )
    assert code == app.EXIT_DEGRADED
    assert out.getvalue() == (
        "Cannot save the key: not on this OS. NOVA keeps API keys only in Windows "
        "Credential Manager.\n"
    )


def test_remove_key(keyring: MemoryKeyring) -> None:
    save_key(keyring)
    assert run(app.remove_key, "groq", keyring=keyring) == (app.EXIT_OK, "The key was removed.\n")
    assert run(app.remove_key, "groq", keyring=keyring) == (app.EXIT_OK, "No key was saved.\n")
    assert keyring.data == {}


# ---------------------------------------------------------------- explicit check


def test_check_provider_sends_one_request_only_when_asked(
    keyring: MemoryKeyring, services_http: FakeServices
) -> None:
    code, text = run(app.check_provider, "groq", keyring=keyring)
    assert code == app.EXIT_DEGRADED
    assert "No API key is saved for Groq" in text
    assert services_http.requests == []
    save_key(keyring)
    code, text = run(app.check_provider, "groq", keyring=keyring)
    assert (code, text.splitlines()[-1]) == (app.EXIT_OK, "OK: the key works.")
    assert [r.url.path for r in services_http.requests] == ["/openai/v1/models"]


# ---------------------------------------------------------------- settings problems


def test_settings_problems_are_reported_not_hidden(nova_home: Path, keyring: MemoryKeyring) -> None:
    write_config(
        nova_home,
        '[ai]\nproviders = ["nosuch", "openrouter"]\n'
        '[ai.provider.openrouter]\nmodel = "paid/model"\napi_key = "x"\n',
    )
    svc = app.start_core_services(
        console_stream=io.StringIO(), secret_store_factory=memory_store_factory(keyring)
    )
    try:
        ai = svc.health.services["ai"]
        assert ai.state is ServiceState.DEGRADED
        assert "unknown AI provider 'nosuch'" in ai.reason
        assert "could cost money" in ai.reason
        assert any("ai.provider.openrouter.api_key" in w for w in svc.config.warnings)
        assert "PROBLEM        unknown AI provider 'nosuch'" in app.render_diagnostics(svc)
    finally:
        svc.close()


def test_the_cli_parses_the_new_commands() -> None:
    parser = app.build_parser()
    assert parser.parse_args(["--set-key", "groq"]).set_key == "groq"
    assert parser.parse_args(["--ask", "hi"]).ask == "hi"
    assert parser.parse_args(["--test-provider", "gemini"]).test_provider == "gemini"
    with pytest.raises(SystemExit):
        parser.parse_args(["--ask", "hi", "--gui"])
