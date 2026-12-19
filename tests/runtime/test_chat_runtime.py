"""M7.3: the chat runtime (conversations and AI services, across threads).

The AI services here are scripted test doubles; NOVA never fakes a reply. Keys go to a
fake vault that stands in for Windows Credential Manager; no test touches the real one.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine, Iterator, Sequence
from typing import Any

import pytest

from nova.ai.chat import KEY_IN_MESSAGE_NOTICE, ChatEngine
from nova.ai.provider import AIProvider
from nova.ai.providers import BuiltProviders, ProviderChoice, key_name, known_provider_ids
from nova.ai.service import AIService, create_ai_service
from nova.ai.types import ChatChunk, ChatMessage, ChatOptions, ProviderHealth, ProviderKind
from nova.core.config import NovaSettings
from nova.core.connectivity import ConnectivityMonitor
from nova.core.errors import SecretStoreError
from nova.core.storage import Storage
from nova.runtime import chat_runtime
from nova.runtime.chat_runtime import ORDER_KEY, ChatRuntime
from nova.ui.contracts import ChatUpdate, ChatUpdateKind
from tests.ai_fakes import Reply, ScriptedProvider

FIRST, SECOND = known_provider_ids()[:2]
FAKE_KEY = "gsk_" + "Zz9" * 10  # key-shaped, never real


class FakeVault:
    """Stands in for Windows Credential Manager."""

    def __init__(self, *, available: bool = True, fail: bool = False) -> None:
        self.values: dict[str, str] = {}
        self._available = available
        self.fail = fail

    @property
    def available(self) -> bool:
        return self._available

    @property
    def unavailable_reason(self) -> str:
        return "" if self._available else "no secure store on this PC"

    def set(self, secret_id: str, value: str) -> None:
        if self.fail:
            raise SecretStoreError(f"write failed for {value}")
        self.values[secret_id] = value

    def delete(self, secret_id: str) -> bool:
        return self.values.pop(secret_id, None) is not None

    def has(self, secret_id: str) -> bool:
        return secret_id in self.values


class Blocking(AIProvider):
    def __init__(self) -> None:
        super().__init__("blocking", display_name="Blocking AI", kind=ProviderKind.CLOUD)
        self.started = asyncio.Event()

    async def chat(
        self, messages: Sequence[ChatMessage], options: ChatOptions
    ) -> AsyncIterator[ChatChunk]:
        yield ChatChunk("So far")
        self.started.set()
        await asyncio.Event().wait()

    async def health_check(self) -> ProviderHealth:
        return ProviderHealth.AVAILABLE


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


async def _no_sleep(_: float) -> None:
    return None


class Harness:
    def __init__(
        self,
        db: Storage,
        *providers: AIProvider,
        settings: NovaSettings | None = None,
        vault: FakeVault | None = None,
        running: bool = True,
    ) -> None:
        self.settings = settings or NovaSettings()
        self.service: AIService = create_ai_service(
            providers=providers,
            local_only=self.settings.privacy.local_only,
            connectivity=ConnectivityMonitor(),
            store=db,
        )
        self.service.router._sleep = _no_sleep  # pyright: ignore[reportPrivateUsage]
        self.vault = vault or FakeVault()
        self.running = running
        self.tasks: list[asyncio.Task[None]] = []
        self.updates: list[ChatUpdate] = []
        self.runtime = ChatRuntime(
            engine=ChatEngine(lambda: self.service, db),
            service=lambda: self.service,
            storage=db,
            settings=self.settings,
            vault=self.vault,
            key_lookup=lambda _: None,
            submit=self.submit,
            spawn=self.spawn,
        )
        self.runtime.watch_chat(self.updates.append)

    def submit(self, callback: Callable[[], object]) -> bool:
        if not self.running:
            return False
        asyncio.get_running_loop().call_soon(callback)
        return True

    def spawn(self, coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        task = asyncio.get_running_loop().create_task(coro, name=name)
        self.tasks.append(task)
        return task

    async def settle(self) -> None:
        for _ in range(50):
            await asyncio.sleep(0)
            pending = [t for t in self.tasks if not t.done()]
            if pending:
                await asyncio.wait(pending, timeout=5)

    def kinds(self) -> list[ChatUpdateKind]:
        return [u.kind for u in self.updates]


# ------------------------------------------------------------------ chat


async def test_a_message_is_answered_with_streamed_updates_and_saved(db: Storage) -> None:
    h = Harness(db, ScriptedProvider("cloud", Reply(("Hel", "lo"))))
    result = h.runtime.send_message(None, "Hi")
    assert result.ok
    cid = result.conversation_id
    assert cid is not None
    assert h.runtime.is_replying(cid)
    await h.settle()

    assert h.kinds() == [
        ChatUpdateKind.USER,
        ChatUpdateKind.REPLY_STARTED,
        ChatUpdateKind.REPLY_TEXT,
        ChatUpdateKind.REPLY_TEXT,
        ChatUpdateKind.REPLY_FINISHED,
        ChatUpdateKind.IDLE,
    ]
    texts = [u.message.text for u in h.updates if u.kind is ChatUpdateKind.REPLY_TEXT and u.message]
    assert texts == ["Hel", "Hello"]  # the whole text so far, every time
    finished = h.updates[4].message
    assert finished is not None
    assert (finished.writer, finished.state, finished.role) == (
        "Scripted cloud",
        "complete",
        "assistant",
    )
    assert not h.runtime.is_replying(cid)
    stored = h.runtime.conversation_messages(cid)
    assert [(m.role, m.writer, m.text) for m in stored] == [
        ("user", "You", "Hi"),
        ("assistant", "cloud", "Hello"),  # a test provider has no preset name
    ]
    assert [c.title for c in h.runtime.conversations()] == ["Hi"]


async def test_without_ai_services_nova_answers_honestly_and_sends_nothing(db: Storage) -> None:
    h = Harness(db)
    cid = h.runtime.send_message(None, "Tell me a joke").conversation_id
    await h.settle()
    finished = next(u for u in h.updates if u.kind is ChatUpdateKind.REPLY_FINISHED)
    assert finished.message is not None
    assert (finished.message.role, finished.message.writer) == ("nova", "NOVA")
    assert cid is not None
    assert h.runtime.conversation_messages(cid)[-1].writer == "NOVA"


async def test_invalid_messages_are_refused_at_once_and_nothing_is_saved(db: Storage) -> None:
    h = Harness(db)
    assert not h.runtime.send_message(None, "   ").ok
    refused = h.runtime.send_message(None, f"my key {FAKE_KEY}")
    assert (refused.ok, refused.message) == (False, KEY_IN_MESSAGE_NOTICE)
    assert FAKE_KEY not in repr(refused)
    assert h.runtime.conversations() == ()


async def test_when_nova_is_not_running_nothing_is_sent_or_left_behind(db: Storage) -> None:
    h = Harness(db, running=False)
    result = h.runtime.send_message(None, "hello")
    assert not result.ok
    assert "not running" in result.message
    assert h.runtime.conversations() == ()
    assert h.updates == []


async def test_one_reply_at_a_time_then_stop_keeps_the_part_received(db: Storage) -> None:
    provider = Blocking()
    h = Harness(db, provider)
    cid = h.runtime.send_message(None, "question").conversation_id
    assert cid is not None
    await provider.started.wait()
    await asyncio.sleep(0)

    assert not h.runtime.send_message(cid, "another").ok
    assert not h.runtime.retry_reply(cid).ok
    assert not h.runtime.delete_conversation(cid).ok
    assert not h.runtime.delete_all_conversations().ok
    streaming = h.runtime.conversation_messages(cid)[-1]
    assert (streaming.text, streaming.state) == ("So far", "streaming")  # live text

    h.runtime.stop_reply(cid)
    await h.settle()
    finished = next(u for u in h.updates if u.kind is ChatUpdateKind.REPLY_FINISHED)
    assert finished.message is not None
    assert (finished.message.text, finished.message.state) == ("So far", "stopped")
    assert h.kinds()[-1] is ChatUpdateKind.IDLE
    assert not h.runtime.is_replying(cid)
    assert h.runtime.conversation_messages(cid)[-1].state == "stopped"
    assert h.runtime.delete_conversation(cid).ok


async def test_retry_answers_again_after_a_failure(db: Storage) -> None:
    from nova.ai.errors import ContentRejectedError

    provider = ScriptedProvider("cloud", ContentRejectedError("refused"), Reply(("ok now",)))
    h = Harness(db, provider)
    cid = h.runtime.send_message(None, "question").conversation_id
    await h.settle()
    assert cid is not None
    assert h.runtime.conversation_messages(cid)[-1].state == "failed"
    h.updates.clear()
    assert h.runtime.retry_reply(cid).ok
    await h.settle()
    assert ChatUpdateKind.USER not in h.kinds()
    assert [m.text for m in h.runtime.conversation_messages(cid) if m.role == "user"] == [
        "question"
    ]
    assert h.runtime.conversation_messages(cid)[-1].text == "ok now"


async def test_retry_without_a_question_reports_an_error(db: Storage) -> None:
    h = Harness(db)
    cid = db.create_conversation("empty")
    assert h.runtime.retry_reply(cid).ok  # accepted, then explained
    await h.settle()
    assert h.kinds() == [ChatUpdateKind.ERROR, ChatUpdateKind.IDLE]
    assert "no question" in h.updates[0].error


async def test_a_failing_listener_does_not_break_the_reply(db: Storage) -> None:
    h = Harness(db, ScriptedProvider("cloud", Reply(("fine",))))

    def broken(_: ChatUpdate) -> None:
        raise RuntimeError("listener bug")

    h.runtime.watch_chat(broken)
    cid = h.runtime.send_message(None, "hi").conversation_id
    await h.settle()
    assert cid is not None
    assert h.runtime.conversation_messages(cid)[-1].text == "fine"


async def test_unsubscribed_listeners_hear_nothing(db: Storage) -> None:
    h = Harness(db)
    heard: list[ChatUpdate] = []
    unsubscribe = h.runtime.watch_chat(heard.append)
    unsubscribe()
    h.runtime.send_message(None, "/time")
    await h.settle()
    assert heard == []
    assert h.updates  # the harness listener still hears


async def test_delete_all_conversations(db: Storage) -> None:
    h = Harness(db)
    h.runtime.send_message(None, "/help")
    await h.settle()
    h.runtime.send_message(None, "/time")
    await h.settle()
    assert len(h.runtime.conversations()) == 2
    assert h.runtime.delete_all_conversations().message == "Deleted 2 conversation(s)."
    assert h.runtime.conversations() == ()


# ------------------------------------------------------------------ AI services


async def test_by_default_no_service_is_in_use_and_nothing_is_contacted(db: Storage) -> None:
    h = Harness(db)
    view = h.runtime.providers()
    assert view.source == "default"
    assert [p.provider_id for p in view.providers] == list(known_provider_ids())
    assert all(not p.in_use and p.state == "not_in_use" for p in view.providers)
    assert all(not p.key_saved for p in view.providers)
    assert h.service.status() == ()


async def test_the_order_is_saved_and_used_at_once(db: Storage) -> None:
    h = Harness(db)
    result = h.runtime.set_provider_order((SECOND, FIRST))
    assert result.ok
    await h.settle()
    assert db.get_setting(ORDER_KEY) == [SECOND, FIRST]
    assert [s.provider_id for s in h.service.status()] == [SECOND, FIRST]
    view = h.runtime.providers()
    assert view.source == "saved"
    assert [(p.provider_id, p.position) for p in view.providers[:2]] == [(SECOND, 1), (FIRST, 2)]
    assert all(p.state == "not_set_up" for p in view.providers[:2])  # no key: never contacted

    assert h.runtime.reset_providers().ok
    await h.settle()
    assert db.get_setting(ORDER_KEY) is None
    assert h.service.status() == ()
    assert h.runtime.providers().source == "default"


async def test_the_card_sees_a_change_at_once_before_the_kernel_applies_it(
    db: Storage,
) -> None:
    # Found by the M4-M7 verification probe: the view was rebuilt only on the kernel
    # thread, so for up to a second the card showed the old list (the switch flipped
    # back and Move up did nothing).
    h = Harness(db)
    assert h.runtime.set_provider_order((FIRST, SECOND)).ok
    view = h.runtime.providers()  # the kernel thread has not run yet
    assert [(p.provider_id, p.in_use, p.position) for p in view.providers[:2]] == [
        (FIRST, True, 1),
        (SECOND, True, 2),
    ]
    assert {p.state for p in view.providers[:2]} == {"applying"}
    assert h.service.status() == ()  # not applied yet
    await h.settle()
    assert [p.state for p in h.runtime.providers().providers[:2]] == ["not_set_up"] * 2


async def test_an_invalid_order_changes_nothing(db: Storage) -> None:
    h = Harness(db)
    assert not h.runtime.set_provider_order(("no-such-service",)).ok
    assert not h.runtime.set_provider_order((FIRST, FIRST)).ok
    assert db.get_setting(ORDER_KEY) is None


async def test_the_saved_order_wins_over_config(db: Storage) -> None:
    settings = NovaSettings.model_validate({"ai": {"providers": [FIRST]}})
    h = Harness(db, settings=settings)
    assert h.runtime.providers().source == "config"
    h.runtime.set_provider_order(())
    await h.settle()
    assert h.runtime.providers().source == "saved"
    assert h.service.status() == ()


async def test_a_saved_order_that_is_not_valid_falls_back_to_config(db: Storage) -> None:
    db.set_setting(ORDER_KEY, {"not": "a list"})
    view = Harness(db).runtime.providers()
    assert view.source == "default"
    assert any("not valid" in p for p in view.problems)


async def test_models_are_validated_and_saved(db: Storage) -> None:
    h = Harness(db)
    assert not h.runtime.set_provider_model(FIRST, "has spaces").ok
    assert not h.runtime.set_provider_model(FIRST, FAKE_KEY).ok
    assert not h.runtime.set_provider_model("unknown", "m").ok
    assert h.runtime.set_provider_model(FIRST, "model-1:free").ok
    await h.settle()
    assert next(p for p in h.runtime.providers().providers if p.provider_id == FIRST).model == (
        "model-1:free"
    )
    assert h.runtime.set_provider_model(FIRST, "").ok  # back to the default
    await h.settle()
    assert next(p for p in h.runtime.providers().providers if p.provider_id == FIRST).model == ""


async def test_a_key_goes_only_to_the_vault_and_is_never_shown(
    db: Storage, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    h = Harness(db)
    result = h.runtime.save_provider_key(FIRST, f"  {FAKE_KEY}\n")
    assert result.ok
    await h.settle()
    assert h.vault.values == {key_name(FIRST): FAKE_KEY}
    assert FAKE_KEY not in result.message
    assert FAKE_KEY not in caplog.text
    assert FAKE_KEY not in repr(h.runtime.providers())
    for key in db.list_setting_keys():
        assert FAKE_KEY not in str(db.get_setting(key))
    assert next(p for p in h.runtime.providers().providers if p.provider_id == FIRST).key_saved

    assert h.runtime.remove_provider_key(FIRST).ok
    await h.settle()
    assert h.vault.values == {}
    assert not next(p for p in h.runtime.providers().providers if p.provider_id == FIRST).key_saved


async def test_bad_keys_and_vault_failures_are_explained_without_the_key(db: Storage) -> None:
    h = Harness(db)
    assert not h.runtime.save_provider_key(FIRST, "   ").ok
    assert not h.runtime.save_provider_key(FIRST, "two words").ok
    assert not h.runtime.save_provider_key("unknown", FAKE_KEY).ok

    failing = Harness(db, vault=FakeVault(fail=True))
    result = failing.runtime.save_provider_key(FIRST, FAKE_KEY)
    assert not result.ok
    assert FAKE_KEY not in result.message

    missing = Harness(db, vault=FakeVault(available=False))
    result = missing.runtime.save_provider_key(FIRST, FAKE_KEY)
    assert (result.ok, "no secure store" in result.message) == (False, True)
    assert not missing.runtime.providers().keys_available


async def test_check_is_refused_in_local_only_mode_and_without_a_key(db: Storage) -> None:
    local = Harness(db, settings=NovaSettings.model_validate({"privacy": {"local_only": True}}))
    local.vault.values[key_name(FIRST)] = FAKE_KEY
    result = local.runtime.check_provider(FIRST)
    assert (result.ok, "Local only" in result.message) == (False, True)

    h = Harness(db)
    assert not h.runtime.check_provider(FIRST).ok  # no key saved
    assert not h.runtime.check_provider("unknown").ok
    assert h.tasks == []  # nothing was started, nothing was sent


@pytest.mark.parametrize(
    ("health", "expected"),
    [
        (ProviderHealth.AVAILABLE, "OK: the key works."),
        (ProviderHealth.UNAUTHENTICATED, "The key was refused. Save a new one."),
        (ProviderHealth.UNAVAILABLE, "The service could not be reached."),
    ],
)
async def test_check_asks_the_service_once_when_the_user_asks(
    db: Storage, monkeypatch: pytest.MonkeyPatch, health: ProviderHealth, expected: str
) -> None:
    checked = ScriptedProvider(FIRST, health=health)

    def build(choices: Sequence[ProviderChoice], *_: object, **__: object) -> BuiltProviders:
        return BuiltProviders((checked,))

    monkeypatch.setattr(chat_runtime, "build_providers", build)
    h = Harness(db)
    h.vault.values[key_name(FIRST)] = FAKE_KEY
    h.runtime._keys[FIRST] = True  # pyright: ignore[reportPrivateUsage]
    assert h.runtime.check_provider(FIRST).ok
    await h.settle()
    view = next(p for p in h.runtime.providers().providers if p.provider_id == FIRST)
    assert view.last_check == expected
    assert checked.closed


async def test_reconfiguring_closes_the_old_connections(db: Storage) -> None:
    old = ScriptedProvider("old")
    h = Harness(db, old)
    h.runtime.set_provider_order(())
    await h.settle()
    assert old.closed
