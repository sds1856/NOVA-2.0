"""The Offline Responder: built-in commands that work without any AI (see ADR-0007).

It is rule-based and always available. A message that starts with a command word
(``/help``, ``/status``, ``/time``, ``/providers``, ``/settings``) is answered here and is
never sent to an AI provider. Any other message goes to the AI router; when no provider
can answer, :meth:`OfflineResponder.unavailable` explains why, honestly: the Offline
Responder never pretends to be an AI and never makes up an answer.

Everything it shows comes from callables the application passes in, so the answers
reflect the real state and this module stays independent of the UI and the runtime.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo

from nova import __version__
from nova.ai.errors import NoProviderAvailableError
from nova.ai.router import ProviderState, ProviderStatus

# "/word" alone or followed by a space. "/etc/hosts is broken" is not a command.
_COMMAND = re.compile(r"^/([A-Za-z]+)(?:\s+(.*))?$", re.DOTALL)

_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_MONTHS = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)

_STATE_LABELS = {
    ProviderState.READY: "ready",
    ProviderState.COOLING_DOWN: "paused",
    ProviderState.KEY_REFUSED: "API key missing or refused",
    ProviderState.NOT_SET_UP: "not set up",
    ProviderState.QUOTA_USED_UP: "free allowance used up",
    ProviderState.LOCAL_ONLY: "off (local only)",
    ProviderState.OFFLINE: "offline",
}

Lines = Sequence[tuple[str, str]]


@dataclass(frozen=True, slots=True)
class OfflineReply:
    """An answer written by NOVA itself, not by an AI.

    ``command`` is the command word typed (e.g. ``"time"``, lower case, also for an
    unknown command), or ``None`` for the "AI is unavailable" answer to a message.
    """

    text: str
    command: str | None

    def __repr__(self) -> str:  # the text may quote the user's settings
        return f"OfflineReply(command={self.command!r}, {len(self.text)} chars)"


def _no_lines() -> Lines:
    return ()


def _no_providers() -> Sequence[ProviderStatus]:
    return ()


class OfflineResponder:
    """Answers built-in commands and explains why AI is unavailable.

    ``providers`` returns the router's provider status, ``status`` and ``settings``
    return ``(label, value)`` lines that are safe to show (never a secret).
    """

    def __init__(
        self,
        *,
        providers: Callable[[], Sequence[ProviderStatus]] = _no_providers,
        status: Callable[[], Lines] = _no_lines,
        settings: Callable[[], Lines] = _no_lines,
        clock: Callable[[], float] = time.time,
        tz: tzinfo | None = None,
        version: str = __version__,
    ) -> None:
        self._providers = providers
        self._status = status
        self._settings = settings
        self._clock = clock
        self._tz = tz  # None: the PC's local time zone
        self._version = version
        self._commands: dict[str, tuple[str, Callable[[], str]]] = {
            "help": ("List the commands that work without AI", self._help),
            "status": ("Show what NOVA is doing right now", self._status_text),
            "time": ("Show the date and time on this PC", self._time),
            "providers": ("Show each AI provider and whether it can answer", self._providers_text),
            "settings": ("Show the main settings", self._settings_text),
        }

    # ------------------------------------------------------------ commands

    @staticmethod
    def is_command(text: str) -> bool:
        """``True`` if ``text`` is a command for NOVA, not a message for an AI."""
        return _COMMAND.match(text.strip()) is not None

    @property
    def command_names(self) -> tuple[str, ...]:
        return tuple(self._commands)

    def respond(self, text: str) -> OfflineReply:
        """Answer a command. Raises ``ValueError`` if ``text`` is not a command."""
        match = _COMMAND.match(text.strip())
        if match is None:
            raise ValueError("Not a command; send it to the AI router instead")
        name = match.group(1).lower()
        argument = (match.group(2) or "").strip()
        entry = self._commands.get(name)
        if entry is None:
            return OfflineReply(
                f"There is no command /{name}. Type /help to see the commands.", name
            )
        if argument:
            return OfflineReply(f"/{name} does not take anything after it.", name)
        return OfflineReply(entry[1](), name)

    def unavailable(self, error: NoProviderAvailableError) -> OfflineReply:
        """The answer to an ordinary message when no AI provider could answer it."""
        names = {p.provider_id: p.display_name for p in self._providers()}
        lines = [f"AI is unavailable, so I can't answer that: {error}."]
        if error.reasons:
            lines.append("")
            lines.extend(
                f"- {names.get(pid, pid)}: {reason}" for pid, reason in error.reasons.items()
            )
        lines += ["", self._command_list_line()]
        return OfflineReply("\n".join(lines), None)

    # ------------------------------------------------------------ answers

    def _command_list_line(self) -> str:
        return "Commands that work without AI: " + ", ".join(f"/{n}" for n in self._commands)

    def _help(self) -> str:
        lines = ["These commands work without AI and never leave this PC:"]
        lines += [f"/{name} - {summary}" for name, (summary, _) in self._commands.items()]
        lines += ["", "Anything else you type is sent to the AI providers you set up."]
        return "\n".join(lines)

    def _status_text(self) -> str:
        lines = [f"NOVA {self._version}"]
        lines += [f"{label}: {value}" for label, value in self._status()]
        lines.append(f"AI: {self._ai_summary()}")
        return "\n".join(lines)

    def _ai_summary(self) -> str:
        providers = self._providers()
        if not providers:
            return "no provider is set up"
        ready = sum(p.state is ProviderState.READY for p in providers)
        return f"{ready} of {len(providers)} providers ready"

    def _now(self) -> datetime:
        moment = datetime.fromtimestamp(self._clock(), self._tz)
        return moment if self._tz is not None else moment.astimezone()

    def _time(self) -> str:
        now = self._now()
        zone = now.tzname() or "local time"
        return (
            f"It is {now:%H:%M} on {_DAYS[now.weekday()]}, {now.day} "
            f"{_MONTHS[now.month - 1]} {now.year} ({zone})."
        )

    def _clock_time(self, timestamp: float) -> str:
        moment = datetime.fromtimestamp(timestamp, self._tz)
        if self._tz is None:
            moment = moment.astimezone()
        return f"{moment:%H:%M}"

    def _providers_text(self) -> str:
        providers = self._providers()
        if not providers:
            return (
                "No AI provider is set up, so only the built-in commands work. "
                "Type /help to see them."
            )
        lines = ["AI providers, in the order NOVA asks them:"]
        for p in providers:
            label = _STATE_LABELS[p.state]
            if p.state is ProviderState.COOLING_DOWN and p.available_at is not None:
                label += f" until {self._clock_time(p.available_at)}"
            entry = f"- {p.display_name} ({p.kind.value}): {label}"
            if p.reason and p.state is not ProviderState.COOLING_DOWN:
                entry += f". {p.reason}"
            elif p.last_error and p.state is ProviderState.COOLING_DOWN:
                entry += f". Last error: {p.last_error}"
            lines.append(entry)
        return "\n".join(lines)

    def _settings_text(self) -> str:
        settings = self._settings()
        if not settings:
            return "No settings to show."
        lines = ["Main settings (change them on the Settings page):"]
        lines += [f"{label}: {value}" for label, value in settings]
        return "\n".join(lines)
