"""The Settings page's words, without Qt (M4.8)."""

from __future__ import annotations

import pytest

from nova.ui.contracts import REDUCE_MOTION_CHOICES
from nova.ui.viewmodels import settings as vm
from nova.ui.viewmodels.settings import Availability, InfoRow


def every_row() -> list[InfoRow]:
    return [*vm.APPEARANCE, *vm.KEYBOARD, *vm.WINDOW, *vm.PRIVACY_FIXED, *vm.LATER]


def test_the_motion_options_are_exactly_the_approved_choices() -> None:
    assert tuple(value for value, _ in vm.REDUCE_MOTION_OPTIONS) == REDUCE_MOTION_CHOICES
    assert [label for _, label in vm.REDUCE_MOTION_OPTIONS] == ["System", "On", "Off"]


@pytest.mark.parametrize(
    ("choice", "system", "words"),
    [
        ("system", True, "orb is still"),
        ("system", False, "orb animates"),
        ("on", False, "Reduced"),
        ("on", True, "Reduced"),
        ("off", True, "Full motion"),
        ("off", False, "Full motion"),
    ],
)
def test_motion_summary_says_what_happens(choice: str, system: bool, words: str) -> None:
    assert words in vm.motion_summary(choice, system)  # type: ignore[arg-type]


def test_tray_summary_covers_every_case() -> None:
    assert "notification area" in vm.tray_summary(True, True)
    assert "No tray icon" in vm.tray_summary(False, True)
    assert "no notification area" in vm.tray_summary(True, False)
    assert vm.tray_summary(True, False) == vm.tray_summary(False, False)


def test_every_source_has_words() -> None:
    assert vm.source_text("saved") == "Saved in NOVA"
    assert vm.source_text("config") == "From config.toml"
    assert vm.source_text("default") == "Default"


def test_future_features_are_marked_as_later_and_promise_nothing() -> None:
    assert {row.availability for row in vm.LATER} == {Availability.LATER}
    labels = [row.label for row in vm.LATER]
    assert labels == ["Voice input", "Memory"]  # AI services moved to their own card (M7)
    assert all(row.value.startswith("Not ") for row in vm.LATER)
    assert "never opens a microphone" in vm.LATER[0].detail


def test_chat_history_says_where_it_is_kept() -> None:
    row = next(r for r in vm.PRIVACY_FIXED if r.label == "Chat history")
    assert row.value == "Saved on this PC"
    assert "delete" in row.detail


def test_only_later_rows_are_marked_later() -> None:
    present = [*vm.APPEARANCE, *vm.KEYBOARD, *vm.WINDOW, *vm.PRIVACY_FIXED]
    assert all(row.availability is Availability.ACTIVE for row in present)


def test_rows_are_short_enough_to_read() -> None:
    for row in every_row():
        assert row.label
        assert row.value
        assert len(row.label) <= 40
        assert len(row.value) <= 60
        assert len(row.detail) <= 100


def test_the_page_mentions_no_secret_shaped_text() -> None:
    text = " ".join(f"{r.label} {r.value} {r.detail}" for r in every_row()).lower()
    for word in ("sk-", "password", "token=", "api_key="):
        assert word not in text
