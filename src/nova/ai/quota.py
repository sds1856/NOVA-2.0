"""Local request counting for free AI allowances (see ADR-0007).

Free tiers allow a number of requests per day, and each provider starts its day at its
own midnight (for example midnight Pacific time, or midnight UTC). NOVA counts its own
requests in the local database, so it can switch to the next provider *before* a hard
limit instead of hitting it.

The count is advisory: the provider itself still enforces its limit. If the database
cannot be read or written, NOVA logs it and allows the request rather than blocking chat.
Only counts are stored (a counter name, a date and a number), never message text.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from nova.ai.types import validate_provider_id
from nova.core.errors import StorageError

log = logging.getLogger("nova.ai")

KEEP_DAYS = 35  # counters older than this are deleted


class CounterStore(Protocol):
    def increment_counter(
        self, counter: str, period: str, by: int = 1, *, updated_at: str | None = None
    ) -> int: ...

    def get_counter(self, counter: str, period: str) -> int: ...

    def prune_counters(self, older_than: str) -> int: ...


@dataclass(frozen=True, slots=True)
class DailyAllowance:
    """``requests`` per day; the day starts at midnight in ``reset_timezone`` (IANA)."""

    requests: int
    reset_timezone: str = "UTC"

    def __post_init__(self) -> None:
        if self.requests < 1:
            raise ValueError("A daily allowance needs at least 1 request")
        try:
            ZoneInfo(self.reset_timezone)
        except (ZoneInfoNotFoundError, ValueError):
            raise ValueError(f"Unknown time zone {self.reset_timezone[:64]!r}") from None

    @property
    def zone(self) -> ZoneInfo:
        return ZoneInfo(self.reset_timezone)


class QuotaTracker:
    def __init__(
        self,
        store: CounterStore,
        allowances: Mapping[str, DailyAllowance],
        *,
        clock: Callable[[], float] = time.time,
        display_tz: tzinfo | None = None,
    ) -> None:
        for provider_id in allowances:
            validate_provider_id(provider_id)
        self._store = store
        self._allowances = dict(allowances)
        self._clock = clock
        self._display_tz = display_tz  # None: this PC's time zone

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=UTC)

    @staticmethod
    def _counter(provider_id: str) -> str:
        return f"ai.requests.{provider_id}"

    def allowance(self, provider_id: str) -> DailyAllowance | None:
        return self._allowances.get(provider_id)

    def period(self, provider_id: str) -> str:
        """The provider's current day, as a date in its reset time zone."""
        allowance = self._allowances.get(provider_id)
        zone = allowance.zone if allowance else ZoneInfo("UTC")
        return self._now().astimezone(zone).date().isoformat()

    def resets_at(self, provider_id: str) -> datetime | None:
        allowance = self._allowances.get(provider_id)
        return None if allowance is None else self._next_reset(allowance)

    def _next_reset(self, allowance: DailyAllowance) -> datetime:
        local = self._now().astimezone(allowance.zone)
        next_day = local.date() + timedelta(days=1)
        return datetime(next_day.year, next_day.month, next_day.day, tzinfo=allowance.zone)

    def used(self, provider_id: str) -> int:
        try:
            return self._store.get_counter(self._counter(provider_id), self.period(provider_id))
        except StorageError as error:
            log.warning("Could not read the AI request count for %s: %s", provider_id, error)
            return 0

    def remaining(self, provider_id: str) -> int | None:
        """Requests left today; ``None`` when no allowance is configured."""
        allowance = self._allowances.get(provider_id)
        if allowance is None:
            return None
        return max(allowance.requests - self.used(provider_id), 0)

    def remaining_reason(self, provider_id: str) -> str | None:
        allowance = self._allowances.get(provider_id)
        if allowance is None or self.used(provider_id) < allowance.requests:
            return None
        shown = self._next_reset(allowance).astimezone(self._display_tz).strftime("%H:%M")
        return (
            f"Today's free allowance ({allowance.requests} requests) is used up; "
            f"it resets at {shown}"
        )

    def record_request(self, provider_id: str) -> None:
        try:
            self._store.increment_counter(
                self._counter(provider_id),
                self.period(provider_id),
                updated_at=self._stamp(self._now()),  # the same clock prune() uses
            )
        except StorageError as error:
            log.warning("Could not count an AI request for %s: %s", provider_id, error)

    @staticmethod
    def _stamp(moment: datetime) -> str:
        return moment.isoformat(timespec="seconds")

    def prune(self, keep_days: int = KEEP_DAYS) -> int:
        """Delete counts not updated in the last ``keep_days`` days (0: all but the ones
        updated this second). A negative number is an error, never a cutoff in the future."""
        if keep_days < 0:
            raise ValueError("keep_days must be 0 or more")
        cutoff = self._stamp(self._now() - timedelta(days=keep_days))
        try:
            return self._store.prune_counters(cutoff)
        except StorageError as error:
            log.warning("Could not delete old AI request counts: %s", error)
            return 0
