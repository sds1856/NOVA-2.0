"""Permissions: reserved permissions are always denied; nothing can grant them."""

from __future__ import annotations

import dataclasses

import pytest

from nova.core import permissions
from nova.core.errors import KernelError, PermissionDeniedError
from nova.core.guards import find_secret_objects, is_secret_object
from nova.core.permissions import (
    DECLARED_ONLY,
    GRANTABLE,
    RESERVED,
    Permission,
    PermissionSet,
    decide,
)
from nova.core.secret_store import SecretValue

RESERVED_NAMES = ["secrets", "microphone", "screen", "pc_control", "filesystem"]


def test_reserved_set_is_exactly_the_m3_list() -> None:
    assert {p.value for p in RESERVED} == set(RESERVED_NAMES)
    assert {p.value for p in GRANTABLE} == {"storage.own", "network"}
    assert {p.value for p in DECLARED_ONLY} == {"network"}
    assert not GRANTABLE & RESERVED
    assert frozenset(Permission) == GRANTABLE | RESERVED  # every permission is classified


@pytest.mark.parametrize("name", RESERVED_NAMES)
def test_each_reserved_permission_is_denied(name: str) -> None:
    result = decide([name])
    assert not result.ok
    assert result.granted == frozenset()
    assert result.denied[0].name == name
    assert "reserved" in result.denied[0].reason
    with pytest.raises(PermissionDeniedError):
        result.require(Permission(name), module="demo")


def test_reserved_denied_even_when_mixed_with_grantable() -> None:
    result = decide(["storage.own", "secrets", "network", "screen"])
    assert result.granted == {Permission.STORAGE_OWN, Permission.NETWORK}
    assert {d.name for d in result.denied} == {"secrets", "screen"}


@pytest.mark.parametrize(
    "name", ["SECRETS", "secrets ", "storage", "storage.*", "*", "", "admin", "network.raw"]
)
def test_unknown_permissions_denied(name: str) -> None:
    result = decide([name])
    assert result.granted == frozenset()
    assert result.denied[0].reason == "unknown permission"


def test_grantable_permissions_granted_and_deduplicated() -> None:
    result = decide(["storage.own", "storage.own"])
    assert result.ok
    assert result.has(Permission.STORAGE_OWN)
    result.require(Permission.STORAGE_OWN, module="demo")  # does not raise
    assert result.describe() == "storage.own"
    assert decide(["network"]).describe() == "network (declared only)"
    assert decide([]).describe() == "none"


def test_permission_set_is_immutable() -> None:
    result = decide(["storage.own"])
    with pytest.raises(dataclasses.FrozenInstanceError):
        result.granted = frozenset(RESERVED)  # type: ignore[misc]
    assert isinstance(result.granted, frozenset)


def test_decide_takes_only_the_manifest_list() -> None:
    """There is no parameter through which config, env or database could grant anything."""
    import inspect

    assert list(inspect.signature(decide).parameters) == ["requested"]


def test_constructing_a_set_by_hand_is_possible_but_not_an_api() -> None:
    """Documented limitation: in-process code can build any PermissionSet object.

    The kernel only ever builds them with decide(); this is a misuse guard, not a sandbox.
    """
    forged = PermissionSet(frozenset({Permission.SECRETS}))
    assert forged.has(Permission.SECRETS)
    assert "not a security boundary or sandbox" in (permissions.__doc__ or "")


def test_permission_denied_is_a_kernel_error() -> None:
    assert issubclass(PermissionDeniedError, KernelError)


# ---------------------------------------------------------------- secret object guard


def test_secret_objects_detected_by_defining_module() -> None:
    secret = SecretValue("x/y", "not-a-real-key-123")
    assert is_secret_object(secret)
    assert not is_secret_object("plain text")
    assert not is_secret_object({"a": 1})


def test_find_secret_objects_recurses_and_never_shows_values() -> None:
    secret = SecretValue("x/y", "not-a-real-key-123")
    payload = {"ok": [1, 2, {"deep": (secret,)}], "fine": "text"}
    found = find_secret_objects(payload)
    assert found == ["payload.value#0[2].value#0[0]"]
    assert "not-a-real-key-123" not in repr(found)
    assert find_secret_objects({"a": [1, {"b": "c"}]}) == []
    assert find_secret_objects({secret: 1}) == ["payload.key#0"]


def test_find_secret_objects_limits_depth() -> None:
    deep: object = "leaf"
    for _ in range(100):
        deep = [deep]
    assert "nested too deeply" in find_secret_objects(deep)[0]
