"""M5.4: the Offline Responder (built-in commands, honest "AI unavailable" answers)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from nova.ai.errors import NoProviderAvailableError, RateLimitedError
from nova.ai.offline import OfflineResponder
from nova.ai.router import AIRouter, ProviderStatus
from nova.ai.types import ChatMessage, ProviderKind, Role
from tests.ai_fakes import Reply, ScriptedProvider

NOON_UTC = datetime(2026, 12, 16, 12, 5, tzinfo=UTC).timestamp()


def responder(
    router: AIRouter | None = None,
    *,
    status: Sequence[tuple[str, str]] = (),
    settings: Sequence[tuple[str, str]] = (),
    tz: ZoneInfo | None = None,
) -> OfflineResponder:
    def providers() -> Sequence[ProviderStatus]:
        return router.status() if router is not None else ()

    return OfflineResponder(
        providers=providers,
        status=lambda: status,
        settings=lambda: settings,
        clock=lambda: NOON_UTC,
        tz=tz or ZoneInfo("UTC"),
        version="9.9.9",
    )


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/help", True),
        ("  /time  ", True),
        ("/TIME", True),
        ("/time now", True),
        ("/nosuch", True),
        ("hello", False),
        ("what is /time?", False),
        ("/etc/hosts is broken", False),
        ("/", False),
        ("/ time", False),
        ("", False),
    ],
)
def test_only_a_leading_command_word_is_a_command(text: str, expected: bool) -> None:
    assert OfflineResponder.is_command(text) is expected


def test_help_lists_every_command() -> None:
    r = responder()
    reply = r.respond("/help")
    assert reply.command == "help"
    for name in r.command_names:
        assert f"/{name}" in reply.text
    assert set(r.command_names) == {"help", "status", "time", "providers", "settings"}


def test_time_uses_the_given_time_zone() -> None:
    assert responder().respond("/time").text == (
        "It is 12:05 on Wednesday, 16 December 2026 (UTC)."
    )
    kolkata = responder(tz=ZoneInfo("Asia/Kolkata")).respond("/Time").text
    assert kolkata == "It is 17:35 on Wednesday, 16 December 2026 (IST)."


def test_time_defaults_to_the_pcs_local_zone() -> None:
    r = OfflineResponder(clock=lambda: NOON_UTC)
    local = datetime.fromtimestamp(NOON_UTC).astimezone()
    assert f"{local:%H:%M}" in r.respond("/time").text


def test_unknown_commands_and_arguments_are_explained_not_sent_to_ai() -> None:
    r = responder()
    unknown = r.respond("/weather")
    assert unknown.command == "weather"
    assert "There is no command /weather" in unknown.text
    assert "/help" in unknown.text
    assert r.respond("/time please").text == "/time does not take anything after it."


def test_respond_refuses_ordinary_messages() -> None:
    with pytest.raises(ValueError, match="Not a command"):
        responder().respond("hello")


def test_status_shows_version_given_lines_and_ai_summary() -> None:
    text = responder(status=[("Connectivity", "Unknown")]).respond("/status").text
    assert text.splitlines() == ["NOVA 9.9.9", "Connectivity: Unknown", "AI: no provider is set up"]


async def test_status_and_providers_reflect_the_router() -> None:
    cloud = ScriptedProvider("cloud", RateLimitedError("Too many requests", retry_after_s=60))
    local = ScriptedProvider("local", Reply(("hello",)), kind=ProviderKind.LOCAL)
    router = AIRouter([cloud, local], clock=lambda: NOON_UTC)
    reply = [c.provider_id async for c in router.chat([ChatMessage(Role.USER, "hi")])]
    assert reply == ["local"]  # the cloud provider was rate limited, the local one answered
    r = responder(router)
    assert "AI: 1 of 2 providers ready" in r.respond("/status").text
    lines = r.respond("/providers").text.splitlines()
    assert lines[1] == "- Scripted cloud (cloud): paused until 12:06. Last error: Too many requests"
    assert lines[2] == "- Scripted local (local): ready"


def test_providers_with_none_set_up() -> None:
    assert "No AI provider is set up" in responder().respond("/providers").text


def test_local_only_is_shown_with_its_reason() -> None:
    router = AIRouter([ScriptedProvider("cloud")], local_only=True)
    text = responder(router).respond("/providers").text
    assert "- Scripted cloud (cloud): off (local only). Cloud AI is turned off (local only)" in text


def test_settings_lines_are_shown() -> None:
    assert responder().respond("/settings").text == "No settings to show."
    text = responder(settings=[("Local only", "Off")]).respond("/settings").text
    assert text.endswith("Local only: Off")


def test_unavailable_explains_every_provider_and_never_pretends_to_answer() -> None:
    router = AIRouter([ScriptedProvider("cloud")], local_only=True)
    error = NoProviderAvailableError(
        "Cloud AI is turned off and no local AI is set up",
        reasons={"cloud": "Cloud AI is turned off (local only)"},
    )
    reply = responder(router).unavailable(error)
    assert reply.command is None
    assert reply.text.splitlines() == [
        "AI is unavailable, so I can't answer that: "
        "Cloud AI is turned off and no local AI is set up.",
        "",
        "- Scripted cloud: Cloud AI is turned off (local only)",
        "",
        "Commands that work without AI: /help, /status, /time, /providers, /settings",
    ]


def test_reply_repr_hides_the_text() -> None:
    reply = responder(settings=[("Name", "private")]).respond("/settings")
    assert "private" not in repr(reply)
    assert repr(reply).startswith("OfflineReply(command='settings',")
