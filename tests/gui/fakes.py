"""A scripted ``Backend`` for in-process UI tests (no kernel, no storage)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import replace

from nova.ui.contracts import (
    ActionResult,
    ChatListener,
    ChatMessageView,
    ChatUpdate,
    ChatUpdateKind,
    ConfigEntry,
    ConfigSection,
    ConfigurationView,
    ConversationSummary,
    PreferenceState,
    ProvidersView,
    ProviderView,
    SaveResult,
    StatusListener,
    StatusSnapshot,
    UiPreferences,
)

FAKE_CONFIGURATION = ConfigurationView(
    config_file="C:/Users/test/AppData/Local/NOVA/config.toml",
    config_file_present=False,
    sources=("defaults",),
    problems=(),
    sections=(
        ConfigSection(
            "ui", (ConfigEntry("reduce_motion", "system"), ConfigEntry("tray_icon", "true"))
        ),
        ConfigSection("privacy", (ConfigEntry("local_only", "false"),)),
        ConfigSection(
            "connectivity",
            (ConfigEntry("targets", "none (no network checks, zero network traffic)"),),
        ),
    ),
)


class FakeBackend:
    def __init__(self, latest: StatusSnapshot | None = None) -> None:
        self._latest = latest
        self._listeners: list[StatusListener] = []
        self._lock = threading.Lock()
        self.window_state: str | None = None
        self.quit_requests = 0
        self.prefs = UiPreferences()
        self.saved = False  # True once a preference was saved (source "saved")
        self.fail_saves = False  # simulate a storage failure
        self.saves: list[UiPreferences] = []
        self.config_view = FAKE_CONFIGURATION
        # chat: an in-memory history; replies are only what a test publishes
        self.titles: dict[int, str] = {}
        self.messages: dict[int, list[ChatMessageView]] = {}
        self.sent: list[tuple[int, str]] = []
        self.retries: list[int] = []
        self.stops: list[int] = []
        self.replying: set[int] = set()
        self.chat_listeners: list[ChatListener] = []
        self.provider_view = FAKE_PROVIDERS
        self.provider_calls: list[tuple[str, ...]] = []
        self.next_result = ActionResult(True, "Saved.")
        self._ids = 0

    def preferences(self) -> UiPreferences:
        return self.prefs

    def preference_state(self) -> PreferenceState:
        source = "saved" if self.saved else "default"
        return PreferenceState(self.prefs, source, source)

    def save_preferences(self, preferences: UiPreferences) -> SaveResult:
        if self.fail_saves:
            message = "Could not save the setting (Database write failed)."
            return SaveResult(False, message, self.preference_state())
        self.saves.append(preferences)
        self.prefs = replace(preferences)
        self.saved = True
        return SaveResult(True, "Saved.", self.preference_state())

    def reset_preferences(self) -> SaveResult:
        self.prefs = UiPreferences()
        self.saved = False
        return SaveResult(True, "Settings reset.", self.preference_state())

    def configuration(self) -> ConfigurationView:
        return self.config_view

    def latest_status(self) -> StatusSnapshot | None:
        return self._latest

    def watch_status(self, listener: StatusListener) -> Callable[[], None]:
        with self._lock:
            self._listeners.append(listener)

        def unsubscribe() -> None:
            with self._lock:
                if listener in self._listeners:
                    self._listeners.remove(listener)

        return unsubscribe

    @property
    def listener_count(self) -> int:
        with self._lock:
            return len(self._listeners)

    def publish(self, snapshot: StatusSnapshot) -> None:
        """Like the real backend: store, then notify (from whatever thread calls this)."""
        self._latest = snapshot
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            listener(snapshot)

    def publish_from_thread(self, snapshot: StatusSnapshot) -> None:
        thread = threading.Thread(target=self.publish, args=(snapshot,), name="fake-kernel")
        thread.start()
        thread.join(5)

    def load_window_state(self) -> str | None:
        return self.window_state

    def save_window_state(self, state: str) -> None:
        self.window_state = state

    def request_quit(self) -> None:
        self.quit_requests += 1

    # ------------------------------------------------------------------ chat

    def _next_id(self) -> int:
        self._ids += 1
        return self._ids

    def conversations(self) -> tuple[ConversationSummary, ...]:
        return tuple(
            ConversationSummary(
                cid, title, f"2026-01-01T00:00:{cid:02d}+00:00", len(self.messages[cid])
            )
            for cid, title in sorted(self.titles.items(), reverse=True)
        )

    def conversation_messages(self, conversation_id: int) -> tuple[ChatMessageView, ...]:
        return tuple(self.messages.get(conversation_id, ()))

    def add_conversation(self, title: str, *messages: ChatMessageView) -> int:
        cid = self._next_id()
        self.titles[cid] = title
        self.messages[cid] = list(messages)
        return cid

    def send_message(self, conversation_id: int | None, text: str) -> ActionResult:
        message = text.strip()
        if not message:
            return ActionResult(False, "Type a message first.", conversation_id)
        if conversation_id is None or conversation_id not in self.titles:
            conversation_id = self.add_conversation(message[:80])
        if conversation_id in self.replying:
            return ActionResult(False, "busy", conversation_id)
        self.sent.append((conversation_id, message))
        self.replying.add(conversation_id)
        user = ChatMessageView(self._next_id(), "user", "You", message)
        self.messages[conversation_id].append(user)
        self.publish_chat(ChatUpdate(ChatUpdateKind.USER, conversation_id, user))
        return ActionResult(True, "", conversation_id)

    def retry_reply(self, conversation_id: int) -> ActionResult:
        self.retries.append(conversation_id)
        self.replying.add(conversation_id)
        return ActionResult(True, "", conversation_id)

    def stop_reply(self, conversation_id: int) -> None:
        self.stops.append(conversation_id)

    def is_replying(self, conversation_id: int) -> bool:
        return conversation_id in self.replying

    def delete_conversation(self, conversation_id: int) -> ActionResult:
        found = self.titles.pop(conversation_id, None) is not None
        self.messages.pop(conversation_id, None)
        return ActionResult(found, "Deleted." if found else "It was already deleted.")

    def delete_all_conversations(self) -> ActionResult:
        count = len(self.titles)
        self.titles.clear()
        self.messages.clear()
        return ActionResult(True, f"Deleted {count} conversation(s).")

    def watch_chat(self, listener: ChatListener) -> Callable[[], None]:
        self.chat_listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self.chat_listeners:
                self.chat_listeners.remove(listener)

        return unsubscribe

    def publish_chat(self, update: ChatUpdate) -> None:
        """Deliver an update as the real backend would (a test plays the AI's part)."""
        if update.kind is ChatUpdateKind.IDLE:
            self.replying.discard(update.conversation_id)
        if update.kind is ChatUpdateKind.REPLY_FINISHED and update.message is not None:
            stored = self.messages.setdefault(update.conversation_id, [])
            stored[:] = [m for m in stored if m.message_id != update.message.message_id]
            stored.append(update.message)
        for listener in list(self.chat_listeners):
            listener(update)

    # ------------------------------------------------------------------ providers

    def providers(self) -> ProvidersView:
        return self.provider_view

    def _record(self, *call: str) -> ActionResult:
        self.provider_calls.append(call)
        return self.next_result

    def set_provider_order(self, provider_ids: tuple[str, ...]) -> ActionResult:
        return self._record("order", *provider_ids)

    def set_provider_model(self, provider_id: str, model: str) -> ActionResult:
        return self._record("model", provider_id, model)

    def save_provider_key(self, provider_id: str, key: str) -> ActionResult:
        return self._record("key", provider_id, f"{len(key)} chars")  # never the key

    def remove_provider_key(self, provider_id: str) -> ActionResult:
        return self._record("remove-key", provider_id)

    def check_provider(self, provider_id: str) -> ActionResult:
        return self._record("check", provider_id)

    def reset_providers(self) -> ActionResult:
        return self._record("reset")


def _provider(pid: str, name: str, position: int | None, key: bool, state: str) -> ProviderView:
    return ProviderView(
        provider_id=pid,
        display_name=name,
        in_use=position is not None,
        position=position,
        model="",
        default_model=f"{pid}-model",
        key_saved=key,
        state=state,
        reason="" if state == "ready" else "No key saved.",
        privacy_note=f"Messages are sent to {name}.",
        key_page=f"https://example.invalid/{pid}",
    )


FAKE_PROVIDERS = ProvidersView(
    providers=(
        _provider("alpha", "Alpha AI", 1, True, "ready"),
        _provider("beta", "Beta AI", None, False, "not_in_use"),
    ),
    local_only=False,
    keys_available=True,
    keys_unavailable_reason="",
    source="default",
)
