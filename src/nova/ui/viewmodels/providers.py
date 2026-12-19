"""The AI services card in Settings, independent of Qt (ADR-0009).

NOVA works with no AI service at all. A service sends anything only once it is in the
list AND its key is saved; keys go to Windows Credential Manager and are never shown.
These helpers turn a :class:`~nova.ui.contracts.ProvidersView` into words and compute
order changes; they never see a key.
"""

from __future__ import annotations

from nova.ui.contracts import ProvidersView, ProviderView

INTRO = (
    "NOVA works without any AI service: it then answers built-in commands only. To get "
    "AI replies, create a free key on a service's website (no payment needed), save it "
    "here and switch the service on. Your messages are then sent to that service."
)
KEYS_NOTE = (
    "Keys are kept only in Windows Credential Manager. NOVA never shows them again, "
    "logs them or writes them anywhere else."
)
LOCAL_ONLY_NOTE = (
    "Local only is on ([privacy] local_only in config.toml): NOVA sends nothing to "
    "cloud AI services, even when they are switched on here."
)
SOURCE_TEXT = {
    "saved": "The list below is saved in NOVA.",
    "config": "The list below comes from [ai] providers in config.toml.",
    "default": "No service is switched on (the default).",
}
STATE_TEXT = {
    "ready": "Ready",
    "cooling_down": "Paused after errors",
    "key_refused": "Key refused",
    "quota_used_up": "Daily limit reached",
    "not_set_up": "No key saved",
    "local_only": "Off: local only",
    "offline": "Offline",
    "not_in_use": "Off",
    "applying": "Applying the change...",
}


def in_use_order(view: ProvidersView) -> tuple[str, ...]:
    used = sorted((p for p in view.providers if p.in_use), key=lambda p: p.position or 0)
    return tuple(p.provider_id for p in used)


def with_enabled(view: ProvidersView, provider_id: str, enabled: bool) -> tuple[str, ...]:
    order = [p for p in in_use_order(view) if p != provider_id]
    if enabled:
        order.append(provider_id)
    return tuple(order)


def moved(view: ProvidersView, provider_id: str, step: int) -> tuple[str, ...] | None:
    """The order with ``provider_id`` moved up (-1) or down (+1); None if it cannot."""
    order = list(in_use_order(view))
    if provider_id not in order:
        return None
    index = order.index(provider_id)
    target = index + step
    if not 0 <= target < len(order):
        return None
    order[index], order[target] = order[target], order[index]
    return tuple(order)


def status_text(provider: ProviderView) -> str:
    """One line: whether it is on, its place in the order and its state."""
    state = STATE_TEXT.get(provider.state, provider.state.replace("_", " ").capitalize())
    if not provider.in_use:
        key = "key saved" if provider.key_saved else "no key saved"
        return f"Off ({key})"
    text = f"On, asked {_ordinal(provider.position or 0)}: {state}"
    if provider.reason and provider.state != "ready":
        text += f" ({provider.reason})"
    return text


def key_text(provider: ProviderView, keys_available: bool) -> str:
    if not keys_available:
        return "Keys cannot be saved on this PC."
    if provider.key_saved:
        return "A key is saved in Windows Credential Manager."
    return f"No key saved. Create a free one at {provider.key_page}"


def model_text(provider: ProviderView) -> str:
    return f"Model: {provider.model or provider.default_model}" + (
        "" if provider.model else " (the default)"
    )


def _ordinal(number: int) -> str:
    return {1: "first", 2: "second", 3: "third"}.get(number, f"{number}th")
