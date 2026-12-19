"""M5.3: local counting of free AI allowances."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta

import pytest

from nova.ai.quota import KEEP_DAYS, DailyAllowance, QuotaTracker
from nova.ai.router import AIRouter, ProviderState
from nova.ai.types import ChatMessage, Role
from nova.core.storage import Storage
from tests.ai_fakes import Reply, ScriptedProvider

PACIFIC = "America/Los_Angeles"


def at(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


class Clock:
    def __init__(self, text: str) -> None:
        self.now = at(text)

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def db() -> Iterator[Storage]:
    storage = Storage.in_memory()
    yield storage
    storage.close()


def tracker(db: Storage, clock: Clock, **allowances: DailyAllowance) -> QuotaTracker:
    return QuotaTracker(db, allowances, clock=clock, display_tz=UTC)


def test_a_provider_without_an_allowance_is_never_limited(db: Storage) -> None:
    quota = tracker(db, Clock("2026-12-16T12:00:00+00:00"))
    for _ in range(50):
        quota.record_request("free")
    assert quota.remaining("free") is None
    assert quota.remaining_reason("free") is None
    assert quota.resets_at("free") is None


def test_the_allowance_is_used_up_after_its_requests(db: Storage) -> None:
    quota = tracker(db, Clock("2026-12-16T12:00:00+00:00"), a=DailyAllowance(3))
    for left in (3, 2, 1):
        assert quota.remaining("a") == left
        assert quota.remaining_reason("a") is None
        quota.record_request("a")
    assert quota.remaining("a") == 0
    assert quota.remaining_reason("a") == (
        "Today's free allowance (3 requests) is used up; it resets at 00:00"
    )


def test_a_pacific_day_starts_at_midnight_pacific_in_winter(db: Storage) -> None:
    clock = Clock("2026-12-16T07:59:00+00:00")  # 23:59 on 15 Dec in Los Angeles (PST)
    quota = tracker(db, clock, a=DailyAllowance(1, PACIFIC))
    assert quota.period("a") == "2026-12-15"
    quota.record_request("a")
    assert quota.remaining_reason("a") is not None
    assert quota.resets_at("a") == datetime.fromisoformat("2026-12-16T08:00:00+00:00")
    assert "resets at 08:00" in str(quota.remaining_reason("a"))  # shown in UTC here
    clock.now = at("2026-12-16T08:00:00+00:00")  # midnight Pacific: a new day
    assert quota.period("a") == "2026-12-16"
    assert quota.remaining("a") == 1


def test_a_pacific_day_follows_daylight_saving_time(db: Storage) -> None:
    clock = Clock("2026-07-01T06:59:00+00:00")  # 23:59 on 30 Jun (PDT, UTC-7)
    quota = tracker(db, clock, a=DailyAllowance(1, PACIFIC))
    assert quota.period("a") == "2026-06-30"
    assert quota.resets_at("a") == datetime.fromisoformat("2026-07-01T07:00:00+00:00")
    clock.now = at("2026-07-01T07:00:00+00:00")
    assert quota.period("a") == "2026-07-01"


def test_a_utc_day_starts_at_midnight_utc(db: Storage) -> None:
    clock = Clock("2026-12-16T23:59:59+00:00")
    quota = tracker(db, clock, a=DailyAllowance(1))
    quota.record_request("a")
    assert quota.remaining("a") == 0
    clock.now = at("2026-12-17T00:00:00+00:00")
    assert quota.remaining("a") == 1


def test_counts_survive_a_restart(db: Storage) -> None:
    clock = Clock("2026-12-16T12:00:00+00:00")
    tracker(db, clock, a=DailyAllowance(5)).record_request("a")
    assert tracker(db, clock, a=DailyAllowance(5)).remaining("a") == 4


@pytest.mark.parametrize(
    ("requests", "zone", "match"),
    [(0, "UTC", "at least 1"), (5, "Mars/Olympus", "Unknown time zone"), (5, "", "Unknown")],
)
def test_allowances_are_validated(requests: int, zone: str, match: str) -> None:
    with pytest.raises(ValueError, match=match):
        DailyAllowance(requests, zone)


def test_provider_ids_are_validated(db: Storage) -> None:
    with pytest.raises(ValueError, match="Invalid provider id"):
        QuotaTracker(db, {"Bad Id": DailyAllowance(1)})


def test_a_broken_database_never_blocks_a_request(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="nova.ai")
    db = Storage.in_memory()
    quota = tracker(db, Clock("2026-12-16T12:00:00+00:00"), a=DailyAllowance(1))
    db.close()
    quota.record_request("a")  # no exception
    assert quota.remaining("a") == 1
    assert quota.remaining_reason("a") is None
    assert quota.prune() == 0
    assert "Could not count" in caplog.text


def test_old_counts_are_deleted(db: Storage) -> None:
    clock = Clock("2026-12-16T12:00:00+00:00")
    quota = tracker(db, clock, a=DailyAllowance(5))
    quota.record_request("a")
    assert quota.prune() == 0  # written just now
    assert quota.prune(keep_days=0) == 0  # updated this very second: kept
    clock.now += timedelta(days=KEEP_DAYS).total_seconds()
    assert quota.prune() == 0  # exactly KEEP_DAYS old: kept
    clock.now += 1
    assert quota.prune() == 1  # older than KEEP_DAYS: deleted
    assert quota.used("a") == 0


@pytest.mark.parametrize(
    "start",
    [
        "2000-01-01T00:00:00+00:00",  # long before the real date
        "2099-06-01T00:00:00+00:00",  # long after it
    ],
)
def test_pruning_follows_the_trackers_clock_not_the_wall_clock(db: Storage, start: str) -> None:
    # Regression: counters were stamped with the wall clock but pruned with the
    # tracker's clock, so whether an old count was deleted depended on the real date
    # (test_old_counts_are_deleted failed on a PC after 2026-12-17 12:00 UTC).
    clock = Clock(start)
    quota = tracker(db, clock, a=DailyAllowance(5))
    quota.record_request("a")
    assert quota.prune() == 0  # just written, whatever the real date is
    assert quota.used("a") == 1
    clock.now += timedelta(days=KEEP_DAYS + 1).total_seconds()
    assert quota.prune() == 1


@pytest.mark.parametrize("keep_days", [-1, -35])
def test_a_negative_keep_days_is_refused_and_nothing_is_deleted(
    db: Storage, keep_days: int
) -> None:
    quota = tracker(db, Clock("2026-12-16T12:00:00+00:00"), a=DailyAllowance(5))
    quota.record_request("a")
    with pytest.raises(ValueError, match="0 or more"):
        quota.prune(keep_days=keep_days)
    assert quota.used("a") == 1


async def test_the_router_switches_provider_before_the_allowance_runs_out(db: Storage) -> None:
    quota = tracker(db, Clock("2026-12-16T12:00:00+00:00"), a=DailyAllowance(2))
    first = ScriptedProvider("a", Reply(("1",)), Reply(("2",)), Reply(("never",)))
    second = ScriptedProvider("b", Reply(("from b",)))
    router = AIRouter([first, second], quota=quota)
    ask = [ChatMessage(Role.USER, "hi")]
    replies = [[c.provider_id async for c in router.chat(ask)] for _ in range(3)]
    assert replies == [["a"], ["a"], ["b"]]
    assert len(first.calls) == 2
    assert router.status()[0].state is ProviderState.QUOTA_USED_UP
