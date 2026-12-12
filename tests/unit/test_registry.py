"""ServiceRegistry: typed lookups, ownership, scoping, and no secret objects."""

from __future__ import annotations

import pytest

from nova.core.errors import RegistryError
from nova.core.registry import ServiceKey, ServiceRegistry, validate_service_name
from nova.core.secret_store import SecretValue, UnavailableSecretStore


class History:
    def __init__(self) -> None:
        self.items: list[str] = []


HISTORY = ServiceKey("chat.history", History)


def test_register_and_get_typed() -> None:
    reg = ServiceRegistry()
    history = History()
    reg.register(HISTORY, history, owner="chat")
    assert reg.get(HISTORY) is history
    assert reg.has("chat.history")
    assert reg.owner_of("chat.history") == "chat"
    assert reg.names() == ["chat.history"]


def test_wrong_type_refused() -> None:
    reg = ServiceRegistry()
    with pytest.raises(RegistryError, match="must be a History"):
        reg.register(HISTORY, "not a history", owner="chat")  # type: ignore[arg-type]


def test_lookup_with_wrong_type_key_refused() -> None:
    reg = ServiceRegistry()
    reg.register(HISTORY, History(), owner="chat")
    with pytest.raises(RegistryError, match="is not a str"):
        reg.get(ServiceKey("chat.history", str))


def test_duplicates_refused() -> None:
    reg = ServiceRegistry()
    reg.register(HISTORY, History(), owner="chat")
    with pytest.raises(RegistryError, match="already registered"):
        reg.register(HISTORY, History(), owner="other")


def test_missing_service() -> None:
    with pytest.raises(RegistryError, match="not available"):
        ServiceRegistry().get(HISTORY)


def test_unregister_owner() -> None:
    reg = ServiceRegistry()
    reg.register(HISTORY, History(), owner="chat")
    reg.register(ServiceKey("voice.engine", object), object(), owner="voice")
    assert reg.unregister_owner("chat") == ["chat.history"]
    assert reg.names() == ["voice.engine"]
    assert reg.owner_of("chat.history") is None


@pytest.mark.parametrize(
    "instance",
    [SecretValue("p/k", "registry-secret-123456"), UnavailableSecretStore("test")],
)
def test_secret_store_objects_can_never_be_registered(instance: object) -> None:
    reg = ServiceRegistry()
    with pytest.raises(RegistryError, match="secret-store objects") as info:
        reg.register(ServiceKey("chat.thing", object), instance, owner="chat")
    assert "registry-secret-123456" not in str(info.value)


@pytest.mark.parametrize("name", ["chat", "Chat.history", "chat.", ".x", "chat..x", "a.b-c", ""])
def test_invalid_service_names(name: str) -> None:
    with pytest.raises(RegistryError):
        validate_service_name(name)
    with pytest.raises(RegistryError):
        ServiceKey(name, object)


def test_scoped_services_follow_the_manifest() -> None:
    reg = ServiceRegistry()
    chat = reg.scoped("chat", provides=["chat.history"], uses=[])
    voice = reg.scoped("voice", provides=[], uses=["chat.history"])
    rogue = reg.scoped("rogue", provides=[], uses=[])

    history = History()
    chat.register(HISTORY, history)
    assert voice.get(HISTORY) is history
    with pytest.raises(RegistryError, match="cannot use"):
        rogue.get(HISTORY)
    with pytest.raises(RegistryError, match="cannot register"):
        rogue.register(ServiceKey("chat.other", object), object())
    with pytest.raises(RegistryError, match="cannot use"):
        chat.get(HISTORY)  # providing is not using
    assert reg.owner_of("chat.history") == "chat"
    assert "chat" in repr(chat)
