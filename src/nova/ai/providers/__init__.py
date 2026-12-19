"""Cloud AI adapters (ADR-0008). The only place in NOVA that names AI services.

``build_providers`` turns the ``[ai]`` settings into providers. A provider sends a
request only if the user listed it in ``[ai] providers`` AND saved its API key in
Windows Credential Manager (``nova --set-key <id>``); otherwise it never touches the
network.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field

from nova.ai.provider import AIProvider
from nova.ai.providers.chat_completions import ChatCompletionsProvider, RevealableKey
from nova.ai.providers.presets import PRESETS, Preset
from nova.ai.quota import DailyAllowance

KEY_PREFIX = "ai/"


def key_name(provider_id: str) -> str:
    """The Credential Manager entry that holds this provider's API key."""
    return KEY_PREFIX + provider_id


def known_provider_ids() -> tuple[str, ...]:
    return tuple(PRESETS)


def preset(provider_id: str) -> Preset | None:
    return PRESETS.get(provider_id)


@dataclass(frozen=True, slots=True)
class ProviderChoice:
    """One entry of ``[ai] providers`` with its options (from ``[ai.provider.<id>]``)."""

    provider_id: str
    model: str = ""
    daily_requests: int | None = None


@dataclass(frozen=True, slots=True)
class BuiltProviders:
    providers: tuple[AIProvider, ...] = ()
    allowances: dict[str, DailyAllowance] = field(default_factory=dict[str, DailyAllowance])
    problems: tuple[str, ...] = ()  # safe to show


def build_providers(
    choices: Sequence[ProviderChoice],
    key_lookup: Callable[[str], RevealableKey | None],
    *,
    connect_timeout_s: float,
    read_timeout_s: float,
) -> BuiltProviders:
    providers: list[AIProvider] = []
    allowances: dict[str, DailyAllowance] = {}
    problems: list[str] = []
    for choice in choices:
        pid = choice.provider_id
        if any(p.id == pid for p in providers):
            problems.append(f"AI provider '{pid}' is listed twice; the first entry is used")
            continue
        found = PRESETS.get(pid)
        if found is None:
            known = ", ".join(PRESETS)
            problems.append(f"unknown AI provider '{pid}' (known: {known})")
            continue
        name = key_name(pid)
        try:
            provider = ChatCompletionsProvider(
                pid,
                display_name=found.display_name,
                endpoint=found.endpoint,
                key=lambda name=name: key_lookup(name),
                model=choice.model or None,
                connect_timeout_s=connect_timeout_s,
                read_timeout_s=read_timeout_s,
            )
        except ValueError as exc:
            problems.append(f"{found.display_name}: {exc}")
            continue
        providers.append(provider)
        daily = choice.daily_requests or found.daily_requests
        if daily:
            allowances[pid] = DailyAllowance(daily, found.reset_timezone)
    return BuiltProviders(tuple(providers), allowances, tuple(problems))


def privacy_notes(provider_ids: Sequence[str]) -> Mapping[str, str]:
    return {pid: PRESETS[pid].privacy_note for pid in provider_ids if pid in PRESETS}
