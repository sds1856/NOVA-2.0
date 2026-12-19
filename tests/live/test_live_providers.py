"""Opt-in live tests: one real request to each cloud AI service whose key is saved.

Never run in CI. To run them on your own Windows PC, after saving keys with
``nova --set-key <id>``:

    $env:LIVE_AI_TESTS = "1"; uv run pytest tests/live -m live -v; Remove-Item Env:LIVE_AI_TESTS

Each test reads the key from Windows Credential Manager (read only: nothing is written
or deleted) and sends at most two small requests, which count against that service's
free allowance. A service without a saved key is skipped, not failed. The replies are
checked only for being real, non-empty text; their wording is the service's own.
"""

from __future__ import annotations

import pytest

from nova.ai.providers import ProviderChoice, build_providers, key_name, known_provider_ids
from nova.ai.providers.chat_completions import ChatCompletionsProvider
from nova.ai.types import ChatMessage, ChatOptions, ProviderHealth, Role
from nova.core.secret_store import open_secret_store

pytestmark = pytest.mark.live


def real_provider(provider_id: str) -> ChatCompletionsProvider:
    store = open_secret_store()  # the real Windows Credential Manager, read only
    if not store.available:
        pytest.skip(f"no secure key store here: {store.unavailable_reason}")
    if store.get(key_name(provider_id)) is None:
        pytest.skip(f"no key saved for {provider_id} (nova --set-key {provider_id})")
    built = build_providers(
        [ProviderChoice(provider_id)], store.get, connect_timeout_s=10, read_timeout_s=60
    )
    assert built.problems == ()
    provider = built.providers[0]
    assert isinstance(provider, ChatCompletionsProvider)
    return provider


@pytest.mark.parametrize("provider_id", known_provider_ids())
async def test_the_saved_key_is_accepted(provider_id: str) -> None:
    provider = real_provider(provider_id)
    assert await provider.health_check() is ProviderHealth.AVAILABLE


@pytest.mark.parametrize("provider_id", known_provider_ids())
async def test_a_real_reply_streams(provider_id: str) -> None:
    provider = real_provider(provider_id)
    prompt = [ChatMessage(Role.USER, "Reply with one word: ready")]
    chunks = [c.text async for c in provider.chat(prompt, ChatOptions(max_tokens=50))]
    assert "".join(chunks).strip(), f"{provider_id} sent an empty reply"
