"""The action contract (F6): declarations only, strict validation (plan S27, S28 parts)."""

from __future__ import annotations

import pytest

from nova.core.actions import (
    MAX_ARGS_JSON_CHARS,
    ActionDeclaration,
    ActionError,
    ActionRegistry,
    Origin,
    OriginKind,
    RiskLevel,
)

USER = Origin(OriginKind.USER)
MODEL = Origin(OriginKind.BRAIN, "qwen3-1.7b")


@pytest.fixture
def registry() -> ActionRegistry:
    reg = ActionRegistry()
    reg.declare(
        ActionDeclaration(
            "apps.open", RiskLevel.REVERSIBLE, "Open an app", {"app": "str"}, frozenset({"app"})
        )
    )
    reg.declare(
        ActionDeclaration(
            "files.delete",
            RiskLevel.DESTRUCTIVE,
            "Move files to the Recycle Bin",
            {"paths": "list", "confirm": "bool"},
            frozenset({"paths"}),
            permission="filesystem.write",
        )
    )
    return reg


def propose(registry: ActionRegistry, action: object, args: object, **kw: object) -> object:
    return registry.propose(
        action,
        args,
        origin=kw.get("origin", USER),  # type: ignore[arg-type]
        reason=kw.get("reason", "you asked"),
        correlation_id="c1",
    )


def test_a_valid_proposal(registry: ActionRegistry) -> None:
    request = registry.propose(
        "apps.open", {"app": "notepad"}, origin=USER, reason="  open   it ", correlation_id="c"
    )
    assert (request.action, dict(request.args), request.risk) == (
        "apps.open",
        {"app": "notepad"},
        RiskLevel.REVERSIBLE,
    )
    assert request.reason == "open it"
    assert not request.requires_approval


def test_a_model_proposal_always_needs_approval(registry: ActionRegistry) -> None:
    request = registry.propose(
        "apps.open", {"app": "notepad"}, origin=MODEL, reason="r", correlation_id="c"
    )
    assert request.requires_approval


def test_sensitive_and_destructive_actions_need_approval(registry: ActionRegistry) -> None:
    request = registry.propose(
        "files.delete", {"paths": ["C:/x"]}, origin=USER, reason="r", correlation_id="c"
    )
    assert request.requires_approval
    assert request.permission == "filesystem.write"


def test_arguments_are_frozen(registry: ActionRegistry) -> None:
    request = registry.propose(
        "apps.open", {"app": "notepad"}, origin=USER, reason="r", correlation_id="c"
    )
    with pytest.raises(TypeError):
        request.args["app"] = "cmd"  # type: ignore[index]


@pytest.mark.parametrize(
    ("action", "args"),
    [
        ("apps.run_shell", {"app": "x"}),  # unknown action
        ("Apps.Open", {"app": "x"}),
        (None, {"app": "x"}),
        ("apps.open", "app=notepad"),  # not an object
        ("apps.open", {}),  # missing required
        ("apps.open", {"app": "x", "shell": True}),  # extra field
        ("apps.open", {"app": 5}),  # wrong type
        ("apps.open", {"app": True}),
        ("files.delete", {"paths": "C:/x"}),
        ("files.delete", {"paths": ["x"], "confirm": "yes"}),
        ("files.delete", {"paths": [[[[[[[["deep"]]]]]]]]}),  # nesting
        ("files.delete", {"paths": ["x" * MAX_ARGS_JSON_CHARS]}),  # oversized
        ("apps.open", {"app": "note\x00pad"}),  # control characters
        ("apps.open", {"app": "x\x1b[31m"}),
        ("apps.open", {1: "x"}),
        ("files.delete", {"paths": [float("nan")]}),
    ],
)
def test_malformed_proposals_are_rejected_not_repaired(
    registry: ActionRegistry, action: object, args: object
) -> None:
    with pytest.raises(ActionError):
        propose(registry, action, args)


@pytest.mark.parametrize("reason", ["", "   ", None, "x" * 501, 42])
def test_a_reason_is_required(registry: ActionRegistry, reason: object) -> None:
    with pytest.raises(ActionError):
        propose(registry, "apps.open", {"app": "x"}, reason=reason)


def test_declarations_are_checked() -> None:
    with pytest.raises(ValueError, match="invalid action name"):
        ActionDeclaration("open", RiskLevel.READ_ONLY, "s")
    with pytest.raises(ValueError, match="not declared"):
        ActionDeclaration("a.b", RiskLevel.READ_ONLY, "s", {}, frozenset({"x"}))
    reg = ActionRegistry()
    reg.declare(ActionDeclaration("a.b", RiskLevel.READ_ONLY, "s"))
    with pytest.raises(ValueError, match="already declared"):
        reg.declare(ActionDeclaration("a.b", RiskLevel.READ_ONLY, "s"))
    assert reg.names() == ["a.b"]


def test_the_registry_cannot_execute_anything() -> None:
    public = {name for name in dir(ActionRegistry) if not name.startswith("_")}
    assert public == {"declare", "get", "names", "propose"}
