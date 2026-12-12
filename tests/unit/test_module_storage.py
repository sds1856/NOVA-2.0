"""ModuleStorage: strict namespacing. A module can never reach another module's keys or
core settings."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from nova.core.errors import ModuleError, StorageError
from nova.core.module_storage import MAX_VALUE_BYTES, ModuleStorage, module_prefix
from nova.core.redaction import REDACTOR
from nova.core.storage import Storage


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


async def test_round_trip_under_own_prefix(db: Storage) -> None:
    store = ModuleStorage(db, "chat")
    await store.set("history.count", 3)
    await store.set("prefs", {"theme": "dark", "n": [1, 2]})
    assert await store.get("history.count") == 3
    assert await store.get("prefs") == {"theme": "dark", "n": [1, 2]}
    assert await store.get("missing", "default") == "default"
    assert db.get_setting("module:chat:history.count") == 3
    assert await store.keys() == ["history.count", "prefs"]
    assert await store.delete("prefs") is True
    assert await store.delete("prefs") is False
    assert await store.keys() == ["history.count"]


async def test_modules_cannot_see_each_other(db: Storage) -> None:
    chat = ModuleStorage(db, "chat")
    chat_x = ModuleStorage(db, "chat_x")
    chatx = ModuleStorage(db, "chatx")
    await chat.set("k", "chat")
    await chat_x.set("k", "chat_x")
    await chatx.set("k", "chatx")
    assert await chat.get("k") == "chat"
    assert await chat_x.get("k") == "chat_x"
    assert await chat.keys() == ["k"]
    assert await chat_x.keys() == ["k"]
    await chat.delete("k")
    assert await chat_x.get("k") == "chat_x"
    assert await chatx.get("k") == "chatx"


async def test_core_settings_are_unreachable(db: Storage) -> None:
    db.set_setting("kernel:module_enabled:chat", False)
    db.set_setting("ui.theme", "light")
    db.set_setting("module:other:token_name", "x")
    store = ModuleStorage(db, "chat")
    assert await store.keys() == []
    for key in ["kernel:module_enabled:chat", "module:other:token_name"]:
        with pytest.raises(ModuleError, match="Invalid storage key"):
            await store.get(key)
    # A key that looks like a core setting is still confined to the module's namespace.
    assert await store.get("ui.theme") is None
    await store.set("ui.theme", "dark")
    assert db.get_setting("ui.theme") == "light"
    assert db.get_setting("module:chat:ui.theme") == "dark"
    assert db.get_setting("kernel:module_enabled:chat") is False


ADVERSARIAL_KEYS = [
    "",
    ":",
    "a:b",
    ":kernel",
    "../kernel",
    "/etc",
    "A",
    "Key",
    "a b",
    "a\nb",
    "a\n",
    "a\x00b",
    "é",
    "\uff41",  # full-width letter a
    "a%",
    "a*",
    "_a",
    ".a",
    "-a",
    "x" * 129,
    "k​",  # zero-width space
]


@pytest.mark.parametrize("key", ADVERSARIAL_KEYS)
async def test_adversarial_keys_rejected_everywhere(db: Storage, key: str) -> None:
    store = ModuleStorage(db, "chat")
    with pytest.raises(ModuleError):
        await store.get(key)
    with pytest.raises(ModuleError):
        await store.set(key, 1)
    with pytest.raises(ModuleError):
        await store.delete(key)
    assert db.list_setting_keys() == []


@pytest.mark.parametrize("key", [1, None, b"k", ("k",)])
async def test_non_string_keys_rejected(db: Storage, key: object) -> None:
    with pytest.raises(ModuleError):
        await ModuleStorage(db, "chat").get(key)  # type: ignore[arg-type]


@pytest.mark.parametrize("key", ["a", "0", "a.b-c_d", "x" * 128, "v2.cache"])
async def test_valid_keys(db: Storage, key: str) -> None:
    store = ModuleStorage(db, "chat")
    await store.set(key, True)
    assert await store.get(key) is True


@pytest.mark.parametrize("name", ["", "Chat", "chat:x", "a.b", "1chat", "x" * 33, "chat\n"])
def test_invalid_module_names(db: Storage, name: str) -> None:
    with pytest.raises(ModuleError):
        ModuleStorage(db, name)


async def test_value_limits(db: Storage) -> None:
    store = ModuleStorage(db, "chat")
    with pytest.raises(StorageError, match="too large"):
        await store.set("big", "x" * MAX_VALUE_BYTES)
    with pytest.raises(StorageError, match="not plain JSON"):
        await store.set("obj", object())
    with pytest.raises(StorageError, match="not plain JSON"):
        await store.set("nan", float("nan"))
    assert await store.keys() == []


async def test_secrets_refused(db: Storage) -> None:
    REDACTOR.register("module-storage-secret-123456", "api")
    store = ModuleStorage(db, "chat")
    with pytest.raises(StorageError, match="contains a secret"):
        await store.set("x", {"nested": "module-storage-secret-123456"})


def test_prefix_and_repr(db: Storage) -> None:
    assert module_prefix("chat") == "module:chat:"
    assert repr(ModuleStorage(db, "chat")) == "ModuleStorage(module='chat')"
