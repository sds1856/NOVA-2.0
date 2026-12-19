"""The cloud AI services NOVA can use, all through their free access (see ADR-0008).

A preset is data only: the service's address, a default model that the user can change
in ``config.toml``, how to get a free API key, and what the service does with messages.
Free tiers, their limits and their models change without notice: NOVA never promises
unlimited free use. It handles the service's own "too many requests" and "allowance used
up" answers, and it can also stop itself earlier with a local daily count.
"""

from __future__ import annotations

from dataclasses import dataclass

from nova.ai.providers.chat_completions import Endpoint


def _free_models_only(model: str) -> str | None:
    """OpenRouter also sells paid models; NOVA uses only the ones marked ``:free``."""
    if model.endswith(":free"):
        return None
    return (
        f"NOVA uses only free OpenRouter models (ids ending in ':free'); '{model}' could cost money"
    )


@dataclass(frozen=True, slots=True)
class Preset:
    display_name: str
    endpoint: Endpoint
    key_page: str  # where a free key is created (no credit card needed)
    privacy_note: str  # shown in diagnostics and the docs
    daily_requests: int | None = None  # documented free daily allowance, if stable
    reset_timezone: str = "UTC"


PRESETS: dict[str, Preset] = {
    "groq": Preset(
        display_name="Groq",
        endpoint=Endpoint(
            base_url="https://api.groq.com/openai/v1",
            default_model="llama-3.3-70b-versatile",
            key_hint="Create a free key at https://console.groq.com/keys, then run: "
            "nova --set-key groq",
            max_context_tokens=131_072,
        ),
        key_page="https://console.groq.com/keys",
        privacy_note="Messages are sent to Groq in the USA. Groq's free plan has per-model "
        "limits per minute and per day; adding a payment method upgrades the account.",
    ),
    "gemini": Preset(
        display_name="Google Gemini",
        endpoint=Endpoint(
            base_url="https://generativelanguage.googleapis.com/v1beta/openai",
            default_model="gemini-flash-latest",
            key_hint="Create a free key at https://aistudio.google.com/apikey, then run: "
            "nova --set-key gemini",
            max_context_tokens=1_000_000,
        ),
        key_page="https://aistudio.google.com/apikey",
        privacy_note="Messages are sent to Google. On the free tier Google may use them to "
        "improve its products, and people may review them: do not send private data. "
        "A key from a project with billing turned on is charged; use a project without "
        "billing.",
    ),
    "openrouter": Preset(
        display_name="OpenRouter",
        endpoint=Endpoint(
            base_url="https://openrouter.ai/api/v1",
            default_model="meta-llama/llama-3.3-70b-instruct:free",
            model_rule=_free_models_only,
            key_hint="Create a free key at https://openrouter.ai/keys, then run: "
            "nova --set-key openrouter",
            max_context_tokens=65_536,
        ),
        key_page="https://openrouter.ai/keys",
        privacy_note="Messages are sent to OpenRouter and passed on to the company hosting "
        "the chosen free model, which may keep or use them. Only ':free' models are allowed.",
        daily_requests=50,  # documented free-model allowance without purchased credits
        reset_timezone="UTC",
    ),
}
