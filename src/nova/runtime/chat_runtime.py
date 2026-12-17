"""The chat window's link to NOVA's AI layer (ADR-0009): conversations and AI providers.

Threads: the window calls in on the GUI thread. Every AI request, reply and provider
change runs on the kernel's event loop (``submit`` hands work over thread-safely,
``spawn`` starts a supervised task there). Chat updates are passed to listeners on the
kernel thread; the UI's bridge moves them onto the GUI thread. Storage is thread-safe.

Network: nothing here contacts anything unless the user has put an AI service in the
provider order AND saved its key, or presses "Check" for one. ``privacy.local_only``
is enforced by the router and refused here for checks. Keys go only to Windows
Credential Manager; they are never logged, stored in the database or shown.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast

from nova.ai.chat import (
    KEY_IN_MESSAGE_NOTICE,
    MAX_INPUT_CHARS,
    ChatBusyError,
    ChatEngine,
    ChatEvent,
    EventKind,
)
from nova.ai.providers import (
    ProviderChoice,
    RevealableKey,
    build_providers,
    key_name,
    known_provider_ids,
    preset,
)
from nova.ai.router import AIRouter, ProviderStatus
from nova.ai.service import AIService
from nova.core.config import AIProviderOptions, NovaSettings
from nova.core.errors import NovaError
from nova.core.redaction import REDACTOR, Redactor
from nova.core.storage import MessageRecord, Storage
from nova.ui.contracts import (
    ActionResult,
    ChatListener,
    ChatMessageView,
    ChatUpdate,
    ChatUpdateKind,
    ConversationSummary,
    MessageRole,
    MessageState,
    ProvidersView,
    ProviderView,
)

logger = logging.getLogger("nova.runtime.chat")

ORDER_KEY = "ai:providers"
MODELS_KEY = "ai:models"
MAX_KEY_CHARS = 4_096
MODEL_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}")
CLOSE_OLD_PROVIDERS_AFTER_S = 120.0  # at most this long waiting for replies to finish
NOT_RUNNING = "NOVA is not running, so nothing was sent."
BUSY = "NOVA is still answering in this conversation. Stop it or wait."
LOCAL_ONLY_CHECK = "Local only is on: NOVA contacts no cloud AI service. Nothing was sent."

Source = Literal["default", "config", "saved"]
Submit = Callable[[Callable[[], object]], bool]
Spawn = Callable[[Coroutine[Any, Any, None], str], "asyncio.Task[None]"]


class KeyVault(Protocol):
    """Where API keys are kept: Windows Credential Manager (``SecretStore``)."""

    @property
    def available(self) -> bool: ...
    @property
    def unavailable_reason(self) -> str: ...
    def set(self, secret_id: str, value: str) -> None: ...
    def delete(self, secret_id: str) -> bool: ...
    def has(self, secret_id: str) -> bool: ...


def _text(value: str) -> str:
    return REDACTOR.redact(value)


# ---------------------------------------------------------------- provider settings


@dataclass(frozen=True, slots=True)
class ProviderPlan:
    choices: tuple[ProviderChoice, ...]
    source: Source
    problems: tuple[str, ...]


class ProviderSettings:
    """The provider order and models: saved in NOVA's database (``ai:`` keys) from the
    Providers page, else ``[ai]`` in config.toml. Never keys."""

    def __init__(self, settings: NovaSettings, storage: Storage) -> None:
        self._config = settings.ai
        self._storage = storage

    def load(self) -> ProviderPlan:
        problems: list[str] = []
        saved_order = self._read(ORDER_KEY, problems)
        source: Source
        if isinstance(saved_order, list) and all(
            isinstance(i, str) for i in cast(list[object], saved_order)
        ):
            source = "saved"
            ids: list[str] = []
            for pid in cast(list[str], saved_order):
                if pid not in known_provider_ids():
                    problems.append(f"The saved AI service '{pid[:40]}' is unknown; ignored.")
                elif pid not in ids:
                    ids.append(pid)
        else:
            if saved_order is not None:
                problems.append("The saved AI service order was not valid; using config.toml.")
            source = "config" if "providers" in self._config.model_fields_set else "default"
            ids = list(self._config.providers)
        models = self.saved_models(problems)
        choices: list[ProviderChoice] = []
        for pid in ids:
            options = self._config.provider.get(pid, AIProviderOptions())
            choices.append(
                ProviderChoice(pid, models.get(pid) or options.model, options.daily_requests)
            )
        return ProviderPlan(tuple(choices), source, tuple(problems))

    def saved_models(self, problems: list[str] | None = None) -> dict[str, str]:
        saved = self._read(MODELS_KEY, problems if problems is not None else [])
        if not isinstance(saved, dict):
            return {}
        return {
            k: v
            for k, v in cast(dict[object, object], saved).items()
            if isinstance(k, str) and isinstance(v, str) and MODEL_PATTERN.fullmatch(v)
        }

    def save_order(self, provider_ids: Sequence[str]) -> None:
        self._storage.set_setting(ORDER_KEY, list(provider_ids))

    def save_models(self, models: Mapping[str, str]) -> None:
        if models:
            self._storage.set_setting(MODELS_KEY, dict(models))
        else:
            self._storage.delete_setting(MODELS_KEY)

    def reset(self) -> None:
        self._storage.delete_setting(ORDER_KEY)
        self._storage.delete_setting(MODELS_KEY)

    def _read(self, key: str, problems: list[str]) -> object:
        try:
            return cast(object, self._storage.get_setting(key))
        except (NovaError, ValueError) as exc:
            logger.warning("Saved AI setting %s could not be read: %s", key, type(exc).__name__)
            problems.append("A saved AI setting could not be read; using config.toml.")
            return None


# ---------------------------------------------------------------- the runtime


@dataclass(slots=True)
class _Live:
    role: MessageRole
    writer: str
    provider_id: str | None
    text: str = ""


def writer_name(role: str, provider_id: str | None) -> str:
    if role == "user":
        return "You"
    if role == "nova" or provider_id is None:
        return "NOVA"
    found = preset(provider_id)
    return found.display_name if found else provider_id


def _role(value: str) -> MessageRole:
    return value if value in ("user", "assistant", "nova") else "nova"


def _state(value: str) -> MessageState:
    if value in ("complete", "streaming", "stopped", "interrupted", "failed"):
        return value
    return "failed"


class ChatRuntime:
    def __init__(
        self,
        *,
        engine: ChatEngine,
        service: Callable[[], AIService],
        storage: Storage,
        settings: NovaSettings,
        vault: KeyVault,
        key_lookup: Callable[[str], RevealableKey | None],
        submit: Submit,
        spawn: Spawn,
        redactor: Redactor = REDACTOR,
    ) -> None:
        self._engine = engine
        self._service = service
        self._storage = storage
        self._settings = settings
        self._prefs = ProviderSettings(settings, storage)
        self._vault = vault
        self._key_lookup = key_lookup
        self._submit = submit
        self._spawn = spawn
        self._redactor = redactor
        self._lock = threading.Lock()
        self._listeners: list[ChatListener] = []
        self._busy: set[int] = set()  # conversations with a reply on its way (any thread)
        self._tasks: dict[int, asyncio.Task[None]] = {}  # kernel thread only
        self._live: dict[tuple[int, int], _Live] = {}
        self._checks: dict[str, str] = {}
        self._keys: dict[str, bool] = {pid: self._has_key(pid) for pid in known_provider_ids()}
        # Read from the AI service on the kernel thread only (refresh_providers); the view
        # itself can be rebuilt on any thread from the saved settings and these.
        self._statuses: dict[str, ProviderStatus] = {}
        self._service_problems: tuple[str, ...] = ()
        self._view = self.refresh_providers()

    # ------------------------------------------------------------ conversations

    def conversations(self) -> tuple[ConversationSummary, ...]:
        try:
            records = self._storage.list_conversations()
        except NovaError as exc:
            logger.warning("Could not read the conversations: %s", exc)
            return ()
        return tuple(
            ConversationSummary(r.id, r.title, r.updated_at, r.message_count) for r in records
        )

    def conversation_messages(self, conversation_id: int) -> tuple[ChatMessageView, ...]:
        try:
            records = self._storage.chat_messages(conversation_id)
        except NovaError as exc:
            logger.warning("Could not read a conversation: %s", exc)
            return ()
        with self._lock:
            live = dict(self._live)
        return tuple(self._view_of(r, live.get((conversation_id, r.id))) for r in records)

    @staticmethod
    def _view_of(record: MessageRecord, live: _Live | None) -> ChatMessageView:
        text = live.text if live is not None and record.state == "streaming" else record.content
        return ChatMessageView(
            record.id,
            _role(record.role),
            writer_name(record.role, record.provider_id),
            text,
            _state(record.state),
            record.provider_id,
            record.created_at,
        )

    def send_message(self, conversation_id: int | None, text: str) -> ActionResult:
        message = text.replace("\r\n", "\n").strip()
        if not message:
            return ActionResult(False, "Type a message first.", conversation_id)
        if len(message) > MAX_INPUT_CHARS:
            return ActionResult(
                False, f"Messages can be up to {MAX_INPUT_CHARS:,} characters.", conversation_id
            )
        if self._redactor.contains_secret(message):
            return ActionResult(False, KEY_IN_MESSAGE_NOTICE, conversation_id)
        if conversation_id is not None and self.is_replying(conversation_id):
            return ActionResult(False, BUSY, conversation_id)
        created = False
        try:
            if conversation_id is None or self._storage.get_conversation(conversation_id) is None:
                conversation_id = self._storage.create_conversation(message)
                created = True
        except NovaError as exc:
            logger.warning("Could not start a conversation: %s", exc)
            return ActionResult(False, f"Could not save the message ({_text(str(exc))}).")
        cid = conversation_id

        def factory() -> Coroutine[Any, Any, object]:
            return self._engine.send(cid, message, self._on_event)

        result = self._begin(cid, factory)
        if not result.ok and created:
            with contextlib.suppress(NovaError):
                self._storage.delete_conversation(cid)
            return ActionResult(False, result.message)
        return result

    def retry_reply(self, conversation_id: int) -> ActionResult:
        if self.is_replying(conversation_id):
            return ActionResult(False, BUSY, conversation_id)

        def factory() -> Coroutine[Any, Any, object]:
            return self._engine.retry(conversation_id, self._on_event)

        return self._begin(conversation_id, factory)

    def stop_reply(self, conversation_id: int) -> None:
        self._submit(lambda: self._stop(conversation_id))

    def is_replying(self, conversation_id: int) -> bool:
        with self._lock:
            return conversation_id in self._busy

    def delete_conversation(self, conversation_id: int) -> ActionResult:
        if self.is_replying(conversation_id):
            return ActionResult(False, "Stop the reply before deleting this conversation.")
        try:
            deleted = self._storage.delete_conversation(conversation_id)
        except NovaError as exc:
            return ActionResult(False, f"Could not delete it ({_text(str(exc))}).")
        if deleted:
            logger.info("A conversation was deleted")
        return ActionResult(deleted, "Deleted." if deleted else "It was already deleted.")

    def delete_all_conversations(self) -> ActionResult:
        with self._lock:
            busy = bool(self._busy)
        if busy:
            return ActionResult(False, "Stop the reply before deleting the history.")
        try:
            count = self._storage.delete_all_conversations()
        except NovaError as exc:
            return ActionResult(False, f"Could not delete the history ({_text(str(exc))}).")
        logger.info("Chat history deleted (%d conversations)", count)
        return ActionResult(True, f"Deleted {count} conversation(s).")

    def watch_chat(self, listener: ChatListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    # ------------------------------------------------------------ replies (kernel thread)

    def _begin(
        self, conversation_id: int, factory: Callable[[], Coroutine[Any, Any, object]]
    ) -> ActionResult:
        with self._lock:
            if conversation_id in self._busy:
                return ActionResult(False, BUSY, conversation_id)
            self._busy.add(conversation_id)
        if not self._submit(lambda: self._start(conversation_id, factory)):
            with self._lock:
                self._busy.discard(conversation_id)
            return ActionResult(False, NOT_RUNNING, conversation_id)
        return ActionResult(True, "", conversation_id)

    def _start(
        self, conversation_id: int, factory: Callable[[], Coroutine[Any, Any, object]]
    ) -> None:
        try:
            task = self._spawn(self._run(conversation_id, factory), f"reply-{conversation_id}")
        except Exception as exc:  # e.g. NOVA is shutting down
            logger.warning("A reply could not start: %s", exc)
            self._emit(ChatUpdate(ChatUpdateKind.ERROR, conversation_id, error=NOT_RUNNING))
            self._idle(conversation_id)
            return
        self._tasks[conversation_id] = task
        task.add_done_callback(lambda _: self._idle(conversation_id))

    async def _run(
        self, conversation_id: int, factory: Callable[[], Coroutine[Any, Any, object]]
    ) -> None:
        try:
            await factory()
        except (ValueError, ChatBusyError) as exc:
            self._emit(ChatUpdate(ChatUpdateKind.ERROR, conversation_id, error=str(exc)))
        except NovaError as exc:
            logger.warning("A chat message could not be saved: %s", exc)
            error = f"Could not save the message ({_text(str(exc))})."
            self._emit(ChatUpdate(ChatUpdateKind.ERROR, conversation_id, error=error))

    def _idle(self, conversation_id: int) -> None:
        self._tasks.pop(conversation_id, None)
        with self._lock:
            was_busy = conversation_id in self._busy
            self._busy.discard(conversation_id)
            for key in [k for k in self._live if k[0] == conversation_id]:
                del self._live[key]
        if was_busy:
            self._emit(ChatUpdate(ChatUpdateKind.IDLE, conversation_id))

    def _stop(self, conversation_id: int) -> None:
        task = self._tasks.get(conversation_id)
        if task is None or task.done():
            return
        self._engine.mark_stop_requested(conversation_id)
        task.cancel()

    def _on_event(self, event: ChatEvent) -> None:
        cid = event.conversation_id
        mid = event.message_id if event.message_id is not None else -1
        if event.kind is EventKind.USER:
            view = ChatMessageView(mid, "user", "You", event.text)
            self._emit(ChatUpdate(ChatUpdateKind.USER, cid, view))
        elif event.kind is EventKind.REFUSED:
            self._emit(ChatUpdate(ChatUpdateKind.REFUSED, cid, error=event.text))
        elif event.kind is EventKind.REPLY_STARTED:
            live = _Live(_role(event.role), event.writer or "NOVA", event.provider_id)
            with self._lock:
                self._live[(cid, mid)] = live
            self._emit(ChatUpdate(ChatUpdateKind.REPLY_STARTED, cid, self._live_view(mid, live)))
        elif event.kind is EventKind.REPLY_TEXT:
            with self._lock:
                live = self._live.get((cid, mid))
                if live is not None:
                    live.text += event.text
            if live is not None:
                self._emit(ChatUpdate(ChatUpdateKind.REPLY_TEXT, cid, self._live_view(mid, live)))
        elif event.kind is EventKind.REPLY_FINISHED:
            with self._lock:
                live = self._live.pop((cid, mid), None)
            if live is not None:
                state = _state(event.state.value if event.state else "failed")
                view = self._live_view(mid, live, state)
                update = ChatUpdate(
                    ChatUpdateKind.REPLY_FINISHED, cid, view, event.error, event.saved
                )
                self._emit(update)

    @staticmethod
    def _live_view(mid: int, live: _Live, state: MessageState = "streaming") -> ChatMessageView:
        return ChatMessageView(mid, live.role, live.writer, live.text, state, live.provider_id)

    def _emit(self, update: ChatUpdate) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(update)
            except Exception:
                logger.exception("A chat listener failed")

    # ------------------------------------------------------------ providers

    def providers(self) -> ProvidersView:
        with self._lock:
            return self._view

    def refresh_providers(self) -> ProvidersView:
        """Read the AI service's state and rebuild the providers view. Call on the
        kernel thread (or before it starts)."""
        service = self._service()
        statuses = {s.provider_id: s for s in service.status()}
        problems = tuple(_text(p) for p in service.problems)
        with self._lock:
            self._statuses = statuses
            self._service_problems = problems
        return self._rebuild_view()

    def _rebuild_view(self) -> ProvidersView:
        """The view from the saved settings and the last known states (any thread), so
        the AI services card shows a change at once, before the kernel applies it."""
        view = self._build_view()
        with self._lock:
            self._view = view
        return view

    def _build_view(self) -> ProvidersView:
        plan = self._prefs.load()
        order = [c.provider_id for c in plan.choices]
        models = {c.provider_id: c.model for c in plan.choices}
        with self._lock:
            statuses = dict(self._statuses)
            service_problems = self._service_problems
            checks = dict(self._checks)
            keys = dict(self._keys)
        views: list[ProviderView] = []
        ids = [
            *(p for p in order if preset(p)),
            *(p for p in known_provider_ids() if p not in order),
        ]
        for pid in ids:
            found = preset(pid)
            if found is None:
                continue
            status = statuses.get(pid)
            in_use = pid in order
            if status is not None:
                state, reason = status.state.value, _text(status.reason)
            elif in_use:  # just switched on: the kernel thread applies it next
                state, reason = "applying", ""
            else:
                state, reason = "not_in_use", "Not in the list, so NOVA never contacts it."
            views.append(
                ProviderView(
                    provider_id=pid,
                    display_name=found.display_name,
                    in_use=in_use,
                    position=order.index(pid) + 1 if in_use else None,
                    model=models.get(pid, "") or self._prefs.saved_models().get(pid, ""),
                    default_model=found.endpoint.default_model,
                    key_saved=keys.get(pid, False),
                    state=state,
                    reason=reason,
                    privacy_note=found.privacy_note,
                    key_page=found.key_page,
                    last_check=checks.get(pid, ""),
                )
            )
        return ProvidersView(
            providers=tuple(views),
            local_only=self._settings.privacy.local_only,
            keys_available=self._vault.available,
            keys_unavailable_reason=_text(self._vault.unavailable_reason),
            source=plan.source,
            problems=tuple(dict.fromkeys((*plan.problems, *service_problems))),
        )

    def set_provider_order(self, provider_ids: tuple[str, ...]) -> ActionResult:
        unknown = [p for p in provider_ids if p not in known_provider_ids()]
        if unknown or len(set(provider_ids)) != len(provider_ids):
            return ActionResult(False, "That is not a valid list of AI services; nothing changed.")
        try:
            self._prefs.save_order(provider_ids)
        except NovaError as exc:
            return ActionResult(False, f"Could not save the order ({_text(str(exc))}).")
        names = ", ".join(writer_name("assistant", p) for p in provider_ids) or "none"
        logger.info("AI service order saved: %s", ", ".join(provider_ids) or "none")
        return self._apply(f"Saved. NOVA asks: {names}.")

    def set_provider_model(self, provider_id: str, model: str) -> ActionResult:
        found = preset(provider_id)
        if found is None:
            return ActionResult(False, "Unknown AI service; nothing changed.")
        model = model.strip()
        if model and (not MODEL_PATTERN.fullmatch(model) or self._redactor.contains_secret(model)):
            return ActionResult(False, "That is not a valid model name; nothing changed.")
        if model:
            trial = build_providers(
                [ProviderChoice(provider_id, model)],
                lambda _: None,  # a trial build: no key is read, nothing is sent
                connect_timeout_s=self._settings.ai.connect_timeout_s,
                read_timeout_s=self._settings.ai.read_timeout_s,
            )
            if trial.problems:
                return ActionResult(False, _text(trial.problems[0]) + " Nothing changed.")
        models = self._prefs.saved_models()
        if model:
            models[provider_id] = model
        else:
            models.pop(provider_id, None)
        try:
            self._prefs.save_models(models)
        except NovaError as exc:
            return ActionResult(False, f"Could not save the model ({_text(str(exc))}).")
        shown = model or f"the default ({found.endpoint.default_model})"
        return self._apply(f"{found.display_name} will use {shown}.")

    def save_provider_key(self, provider_id: str, key: str) -> ActionResult:
        found = preset(provider_id)
        if found is None:
            return ActionResult(False, "Unknown AI service; nothing was saved.")
        if not self._vault.available:
            reason = _text(self._vault.unavailable_reason)
            return ActionResult(False, f"Keys cannot be saved: {reason}. Nothing was saved.")
        value = key.strip()
        if not value:
            return ActionResult(False, "The key is empty; nothing was saved.")
        if len(value) > MAX_KEY_CHARS or any(c.isspace() for c in value):
            return ActionResult(False, "That does not look like an API key; nothing was saved.")
        try:
            self._vault.set(key_name(provider_id), value)
        except NovaError as exc:
            message = _text(f"The key was not saved: {exc}").replace(value, "[REDACTED]")
            logger.warning("The key for %s was not saved (%s)", provider_id, type(exc).__name__)
            return ActionResult(False, message)
        finally:
            del value
        with self._lock:
            self._keys[provider_id] = True
            self._checks.pop(provider_id, None)
        logger.info("A key for %s was saved in the secure store", provider_id)
        hint = "" if self._in_use(provider_id) else " Add it to the list to use it."
        return self._apply(
            f"The key for {found.display_name} is saved in Windows Credential Manager.{hint}"
        )

    def remove_provider_key(self, provider_id: str) -> ActionResult:
        found = preset(provider_id)
        if found is None:
            return ActionResult(False, "Unknown AI service; nothing changed.")
        if not self._vault.available:
            reason = _text(self._vault.unavailable_reason)
            return ActionResult(False, f"Keys cannot be removed: {reason}.")
        try:
            removed = self._vault.delete(key_name(provider_id))
        except NovaError as exc:
            return ActionResult(False, _text(f"The key was not removed: {exc}"))
        with self._lock:
            self._keys[provider_id] = False
            self._checks.pop(provider_id, None)
        logger.info("The key for %s was removed", provider_id)
        return self._apply("The key was removed." if removed else "No key was saved.")

    def check_provider(self, provider_id: str) -> ActionResult:
        found = preset(provider_id)
        if found is None:
            return ActionResult(False, "Unknown AI service; nothing was sent.")
        if self._settings.privacy.local_only:
            return ActionResult(False, LOCAL_ONLY_CHECK)
        with self._lock:
            has_key = self._keys.get(provider_id, False)
        if not has_key:
            return ActionResult(False, "Save a key first. Nothing was sent.")
        with self._lock:
            self._checks[provider_id] = "Checking..."
        started = self._submit(
            lambda: self._spawn(self._check(provider_id), f"check-{provider_id}")
        )
        if not started:
            with self._lock:
                self._checks.pop(provider_id, None)
            return ActionResult(False, NOT_RUNNING)
        self._rebuild_view()
        return ActionResult(True, f"Asking {found.display_name} whether the key works...")

    def reset_providers(self) -> ActionResult:
        try:
            self._prefs.reset()
        except NovaError as exc:
            return ActionResult(False, f"Could not reset ({_text(str(exc))}).")
        return self._apply("The AI services from config.toml apply again.")

    # ------------------------------------------------------------ provider helpers

    def _in_use(self, provider_id: str) -> bool:
        return any(c.provider_id == provider_id for c in self._prefs.load().choices)

    def _has_key(self, provider_id: str) -> bool:
        if not self._vault.available:
            return False
        try:
            return self._vault.has(key_name(provider_id))
        except NovaError as exc:
            logger.warning("Could not look up the key for %s: %s", provider_id, exc)
            return False

    def _apply(self, message: str) -> ActionResult:
        """Use the changed settings: on the kernel thread, between replies."""
        if self._submit(self.reconfigure):
            self._rebuild_view()
            return ActionResult(True, message)
        self.refresh_providers()
        return ActionResult(True, f"{message} It applies when NOVA next starts.")

    def reconfigure(self) -> None:
        """Rebuild the providers from the settings in effect. Kernel thread."""
        plan = self._prefs.load()
        built = build_providers(
            plan.choices,
            self._key_lookup,
            connect_timeout_s=self._settings.ai.connect_timeout_s,
            read_timeout_s=self._settings.ai.read_timeout_s,
        )
        service = self._service()
        old = service.router
        service.reconfigure(
            built.providers, allowances=built.allowances, problems=(*plan.problems, *built.problems)
        )
        try:
            self._spawn(self._close_when_idle(old), "close-old-providers")
        except Exception as exc:  # shutting down: the connections close with the process
            logger.debug("Old AI connections not closed: %s", exc)
        self.refresh_providers()

    async def _close_when_idle(self, old: AIRouter) -> None:
        waited = 0.0
        try:
            while self._tasks and waited < CLOSE_OLD_PROVIDERS_AFTER_S:
                await asyncio.sleep(0.5)
                waited += 0.5
        finally:
            try:
                await old.aclose()
            except Exception as exc:
                logger.debug("Closing old AI connections failed: %s", exc)

    async def _check(self, provider_id: str) -> None:
        plan = self._prefs.load()
        model = next((c.model for c in plan.choices if c.provider_id == provider_id), "")
        model = model or self._prefs.saved_models().get(provider_id, "")
        built = build_providers(
            [ProviderChoice(provider_id, model)],
            self._key_lookup,
            connect_timeout_s=self._settings.ai.connect_timeout_s,
            read_timeout_s=self._settings.ai.read_timeout_s,
        )
        if not built.providers:
            result = _text("; ".join(built.problems)) or "Could not set it up."
        else:
            provider = built.providers[0]
            try:
                problem = provider.setup_problem()
                if problem:
                    result = f"{_text(problem)} Nothing was sent."
                else:
                    health = await provider.health_check()
                    result = {
                        "available": "OK: the key works.",
                        "unauthenticated": "The key was refused. Save a new one.",
                    }.get(health.value, "The service could not be reached.")
            except Exception as exc:
                logger.warning("Checking %s failed: %s", provider_id, type(exc).__name__)
                result = "The service could not be reached."
            finally:
                await provider.aclose()
        logger.info("Checked AI service %s: %s", provider_id, result)
        with self._lock:
            self._checks[provider_id] = result
        self.refresh_providers()
