"""The action contract (F6, ADR-0010 section 4, ADR-0013 section 6).

An :class:`ActionRequest` is a typed *proposal*: "do this action with these arguments,
for this reason". The Brain's planner produces them in M8 and **nothing executes them**:
this module holds declarations only, and no executor exists in M8 (architecture test).
From M11 the Skill Engine re-validates each request, asks the Permission Broker, and only
then executes it.

AI output can only propose. A request that came from a model or other untrusted text
always needs the user's explicit approval (``requires_approval``), whatever it claims.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from types import MappingProxyType
from typing import Any

JSON = None | bool | int | float | str | list["JSON"] | dict[str, "JSON"]

_ACTION_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$")
MAX_ARGS_JSON_CHARS = 8_000
MAX_REASON_CHARS = 500
MAX_JSON_DEPTH = 6


class RiskLevel(IntEnum):
    """Ordered: a higher value needs more care."""

    READ_ONLY = 0
    REVERSIBLE = 1
    SENSITIVE = 2
    DESTRUCTIVE = 3


class OriginKind(StrEnum):
    USER = "user"  # the user asked for exactly this, in NOVA's window
    BRAIN = "brain"  # proposed by a model (untrusted)
    WORKFLOW = "workflow"  # a step of an approved workflow (M13)


@dataclass(frozen=True, slots=True)
class Origin:
    kind: OriginKind
    detail: str = ""  # model id or workflow run id; never message text

    @property
    def untrusted(self) -> bool:
        return self.kind is OriginKind.BRAIN


class ActionError(ValueError):
    """A proposal that does not match the declared action. Rejected, never repaired."""


@dataclass(frozen=True, slots=True)
class ActionDeclaration:
    """What an action is: its name, risk and argument schema. Not how to run it."""

    name: str
    risk: RiskLevel
    summary: str
    # Argument name -> allowed JSON type name ("str", "int", "bool", "float", "list").
    args: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}))
    required: frozenset[str] = frozenset()
    permission: str | None = None  # the consent-gated permission it needs, if any

    def __post_init__(self) -> None:
        if not _ACTION_NAME.match(self.name):
            raise ValueError(f"invalid action name {self.name[:40]!r}")
        unknown = self.required - set(self.args)
        if unknown:
            raise ValueError(f"required arguments not declared: {sorted(unknown)}")
        object.__setattr__(self, "args", MappingProxyType(dict(self.args)))


_TYPES: dict[str, tuple[type, ...]] = {
    "str": (str,),
    "int": (int,),
    "float": (int, float),
    "bool": (bool,),
    "list": (list,),
}


def _depth(value: Any, level: int = 0) -> int:
    if level > MAX_JSON_DEPTH:
        return level
    if isinstance(value, dict):
        items: dict[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
        return max([_depth(v, level + 1) for v in items.values()], default=level + 1)
    if isinstance(value, list):
        seq: list[Any] = value  # pyright: ignore[reportUnknownVariableType]
        return max([_depth(v, level + 1) for v in seq], default=level + 1)
    return level


def _strings(value: Any) -> list[str]:
    """Every string in a JSON value: keys and values, at any depth."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        items: dict[Any, Any] = value  # pyright: ignore[reportUnknownVariableType]
        return [s for k, v in items.items() for s in (*_strings(k), *_strings(v))]
    if isinstance(value, list):
        seq: list[Any] = value  # pyright: ignore[reportUnknownVariableType]
        return [s for v in seq for s in _strings(v)]
    return []


def _has_control(text: str) -> bool:
    return any((ord(c) < 32 and c not in "\t\n") or 0x7F <= ord(c) < 0xA0 for c in text)


@dataclass(frozen=True, slots=True)
class ActionRequest:
    """A validated proposal. Build one with :meth:`ActionRegistry.propose`."""

    action: str
    args: Mapping[str, JSON]
    risk: RiskLevel
    origin: Origin
    reason: str
    correlation_id: str
    permission: str | None = None

    @property
    def requires_approval(self) -> bool:
        """Untrusted origins and sensitive or destructive actions always need approval."""
        return self.origin.untrusted or self.risk >= RiskLevel.SENSITIVE


class ActionRegistry:
    """Declarations only. There is deliberately no ``execute``/``run`` here."""

    def __init__(self) -> None:
        self._declarations: dict[str, ActionDeclaration] = {}

    def declare(self, declaration: ActionDeclaration) -> None:
        if declaration.name in self._declarations:
            raise ValueError(f"action {declaration.name!r} is already declared")
        self._declarations[declaration.name] = declaration

    def get(self, name: str) -> ActionDeclaration | None:
        return self._declarations.get(name)

    def names(self) -> list[str]:
        return sorted(self._declarations)

    def propose(
        self,
        action: object,
        args: object,
        *,
        origin: Origin,
        reason: object,
        correlation_id: str,
    ) -> ActionRequest:
        """Validate a proposal strictly. Anything unexpected raises ActionError."""
        if not isinstance(action, str) or not _ACTION_NAME.match(action):
            raise ActionError("unknown action")
        declaration = self._declarations.get(action)
        if declaration is None:
            raise ActionError("unknown action")
        if not isinstance(args, dict):
            raise ActionError("arguments must be an object")
        given: dict[Any, Any] = args  # pyright: ignore[reportUnknownVariableType]
        if not all(isinstance(k, str) for k in given):
            raise ActionError("argument names must be text")
        extra = set(given) - set(declaration.args)
        if extra:
            raise ActionError(f"unexpected arguments: {sorted(extra)[:5]}")
        missing = declaration.required - set(given)
        if missing:
            raise ActionError(f"missing arguments: {sorted(missing)}")
        for name, value in given.items():
            expected = _TYPES[declaration.args[name]]
            if isinstance(value, bool) and bool not in expected:
                raise ActionError(f"argument {name!r} has the wrong type")
            if not isinstance(value, expected):
                raise ActionError(f"argument {name!r} has the wrong type")
        if _depth(given) > MAX_JSON_DEPTH:
            raise ActionError("arguments are nested too deeply")
        try:
            encoded = json.dumps(given, ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError):
            raise ActionError("arguments are not plain JSON") from None
        if len(encoded) > MAX_ARGS_JSON_CHARS:
            raise ActionError("arguments are too large")
        if any(_has_control(text) for text in _strings(given)):
            raise ActionError("arguments contain control characters")
        if not isinstance(reason, str) or not reason.strip():
            raise ActionError("a reason is required")
        if len(reason) > MAX_REASON_CHARS:
            raise ActionError("the reason is too long")
        return ActionRequest(
            action=action,
            args=MappingProxyType(json.loads(encoded)),
            risk=declaration.risk,
            origin=origin,
            reason=" ".join(reason.split()),
            correlation_id=correlation_id,
            permission=declaration.permission,
        )
