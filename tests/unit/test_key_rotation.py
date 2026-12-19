"""S25: cloud API key rotation and removal, with the real adapter, the real router and a
keyring-backed secret store held in memory (never the owner's Credential Manager).

The key is read from the store at the moment of each request and never kept by the
adapter or the router, so a replaced key is used at once and a removed key stops all
requests. A refused key stays refused until the providers are rebuilt (the GUI does this
after a key is saved or removed) or the router forgets the failure.
"""

from __future__ import annotations

import gc
import json
import logging

import httpx
import pytest

from nova.ai.errors import NoProviderAvailableError
from nova.ai.providers import key_name
from nova.ai.providers.chat_completions import ChatCompletionsProvider
from nova.ai.providers.presets import PRESETS
from nova.ai.router import AIRouter, ProviderState
from nova.ai.types import ChatMessage, Role
from nova.app import api_key_lookup
from nova.core.secret_store import KeyringSecretStore
from tests.fakes import MemoryIndex, MemoryKeyring

KEY_A = "gsk_rotation_test_key_AAAAAAAAAAAAAAAA"
KEY_B = "gsk_rotation_test_key_BBBBBBBBBBBBBBBB"
HELLO = [ChatMessage(Role.USER, "hello")]


def ok(_: httpx.Request) -> httpx.Response:
    body = "".join(
        f"data: {json.dumps(e)}\n\n"
        for e in (
            {"choices": [{"index": 0, "delta": {"content": "hi"}, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {"content": ""}, "finish_reason": "stop"}]},
        )
    )
    return httpx.Response(
        200,
        content=(body + "data: [DONE]\n\n").encode(),
        headers={"content-type": "text/event-stream"},
    )


def refused(_: httpx.Request) -> httpx.Response:
    return httpx.Response(401, json={"error": {"message": "Invalid API Key"}})


class Rig:
    def __init__(self) -> None:
        self.store = KeyringSecretStore(MemoryKeyring(), index=MemoryIndex())
        self.requests: list[httpx.Request] = []
        self.handler = ok
        self.router = self.rebuild()

    def _record(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def rebuild(self) -> AIRouter:
        """What the GUI does after a key is saved or removed: new providers, new router."""
        found = PRESETS["groq"]
        lookup = api_key_lookup(self.store)
        self.provider = ChatCompletionsProvider(
            "groq",
            display_name=found.display_name,
            endpoint=found.endpoint,
            key=lambda: lookup(key_name("groq")),
            transport=httpx.MockTransport(self._record),
        )
        self.router = AIRouter([self.provider])
        return self.router

    async def ask(self) -> str:
        return "".join([c.text async for c in self.router.chat(HELLO)])

    def sent_keys(self) -> list[str]:
        return [r.headers["authorization"].removeprefix("Bearer ") for r in self.requests]

    def state(self) -> ProviderState:
        return self.router.status()[0].state


def holds(obj: object, secret: str) -> bool:
    """Whether the object, or anything it refers to directly, is the secret string."""
    seen = [obj, *gc.get_referents(obj)]
    for item in list(seen):
        if isinstance(item, dict):
            seen.extend(item.values())  # pyright: ignore[reportUnknownArgumentType, reportUnknownMemberType]
    return any(isinstance(item, str) and secret in item for item in seen)


async def test_a_replaced_key_is_used_at_once_and_the_old_one_never_again() -> None:
    rig = Rig()
    rig.store.set(key_name("groq"), KEY_A)
    assert await rig.ask() == "hi"
    rig.store.set(key_name("groq"), KEY_B)  # replaced, no rebuild needed
    assert await rig.ask() == "hi"
    assert await rig.ask() == "hi"
    assert rig.sent_keys() == [KEY_A, KEY_B, KEY_B]
    for obj in (rig.provider, rig.router):
        assert not holds(obj, KEY_A)
        assert not holds(obj, KEY_B)
        assert KEY_B not in repr(obj)


async def test_a_removed_key_stops_requests_with_a_no_key_message() -> None:
    rig = Rig()
    rig.store.set(key_name("groq"), KEY_A)
    assert await rig.ask() == "hi"
    assert rig.store.delete(key_name("groq"))
    with pytest.raises(NoProviderAvailableError) as caught:
        await rig.ask()
    assert len(rig.requests) == 1  # nothing was sent without a key
    assert "No API key is saved for Groq" in str(caught.value.reasons)
    rig.rebuild()  # what the GUI does after the removal
    assert rig.state() is ProviderState.NOT_SET_UP
    with pytest.raises(NoProviderAvailableError):
        await rig.ask()
    assert len(rig.requests) == 1


async def test_a_refused_key_stays_refused_until_the_key_changes() -> None:
    rig = Rig()
    rig.store.set(key_name("groq"), KEY_A)
    rig.handler = refused
    with pytest.raises(NoProviderAvailableError):
        await rig.ask()
    assert rig.state() is ProviderState.KEY_REFUSED
    with pytest.raises(NoProviderAvailableError):  # not tried again with the same key
        await rig.ask()
    assert rig.sent_keys() == [KEY_A]
    rig.handler = ok
    rig.store.set(key_name("groq"), KEY_B)
    assert rig.state() is ProviderState.KEY_REFUSED  # still refused until reconfigured
    rig.rebuild()  # the GUI rebuilds the providers after a key is saved
    assert rig.state() is ProviderState.READY
    assert await rig.ask() == "hi"
    assert rig.sent_keys() == [KEY_A, KEY_B]


async def test_reset_forgets_a_refusal_without_a_rebuild() -> None:
    rig = Rig()
    rig.store.set(key_name("groq"), KEY_A)
    rig.handler = refused
    with pytest.raises(NoProviderAvailableError):
        await rig.ask()
    rig.store.set(key_name("groq"), KEY_B)
    rig.handler = ok
    rig.router.reset("groq")
    assert await rig.ask() == "hi"
    assert rig.sent_keys() == [KEY_A, KEY_B]


async def test_no_key_appears_in_logs_status_or_errors(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    rig = Rig()
    rig.store.set(key_name("groq"), KEY_A)
    rig.handler = refused
    with pytest.raises(NoProviderAvailableError) as caught:
        await rig.ask()
    rig.store.set(key_name("groq"), KEY_B)
    rig.rebuild()
    rig.handler = ok
    await rig.ask()
    rig.store.delete(key_name("groq"))
    with pytest.raises(NoProviderAvailableError) as removed:
        await rig.ask()
    seen = [caplog.text, repr(rig.router.status()), str(caught.value), repr(caught.value)]
    seen += [str(removed.value), repr(removed.value), repr(rig.store)]
    for text in seen:
        assert KEY_A not in text
        assert KEY_B not in text
