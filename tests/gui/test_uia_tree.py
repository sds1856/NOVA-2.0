"""What Narrator really gets: NOVA's window read through Windows UI Automation.

The other screen-reader tests read Qt's accessibility layer, which is not proof of what
Windows receives (a role or state set only on the Python side never reached UI
Automation). Here a real window on Qt's Windows platform is read with .NET's UI
Automation client, the API screen readers use, and then driven through it: the
controls are selected the way Narrator selects them. Windows only.
"""

from __future__ import annotations

import json
import subprocess
import sys
from typing import cast

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="UI Automation exists only on Windows"
)

NAV = ["Chat", "Memory", "Skills", "Settings"]
MOTION = ["Reduce motion: System", "Reduce motion: On", "Reduce motion: Off"]
Element = dict[str, object]


@pytest.fixture(scope="module")
def report() -> dict[str, object]:
    result = subprocess.run(
        [sys.executable, "-m", "tests.gui.uia_probe"],
        capture_output=True,
        text=True,
        timeout=420,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data: dict[str, object] = json.loads(result.stdout.strip().splitlines()[-1])
    print(json.dumps({k: v for k, v in data.items() if k != "uia"}))  # in the CI log
    assert data["reader_exit"] == 0, data["reader_stderr"]
    return data


def elements(report: dict[str, object]) -> list[Element]:
    found = cast("list[Element]", report["uia"])
    assert isinstance(found, list)
    return [e for e in found if e.get("window") == "NOVA"]  # not the probe's other windows


def named(report: dict[str, object], name: str) -> Element:
    matches = [e for e in elements(report) if e.get("name") == name]
    assert len(matches) == 1, (name, matches)
    return matches[0]


@pytest.mark.parametrize("name", MOTION)
def test_reduce_motion_choices_are_radio_buttons_for_windows(
    report: dict[str, object], name: str
) -> None:
    element = named(report, name)
    assert element["controlType"] == "RadioButton", element
    assert element["localizedControlType"] == "radio button", element
    assert "SelectionItem" in str(element["patterns"]), element
    assert element["isSelected"] == ("True" if name.endswith("System") else "False"), element


@pytest.mark.parametrize("name", NAV)
def test_page_buttons_are_radio_buttons_with_the_shown_page_selected(
    report: dict[str, object], name: str
) -> None:
    candidates = [
        e for e in elements(report) if e.get("name") == name and e.get("className") == "NavButton"
    ]
    assert len(candidates) == 1, candidates
    element = candidates[0]
    assert element["controlType"] == "RadioButton", element
    assert element["localizedControlType"] == "radio button", element
    # The probe opens on Settings: only that page is selected.
    assert element["isSelected"] == ("True" if name == "Settings" else "False"), element


def test_only_the_switches_are_check_boxes(report: dict[str, object]) -> None:
    # The tray switch and one "Use <service>" switch per AI service (the probe's
    # backend lists two scripted services); nothing else may read as a check box.
    boxes = [e for e in elements(report) if e.get("controlType") == "CheckBox"]
    assert [(e["className"], e["name"]) for e in boxes] == [
        ("ToggleSwitch", "Tray icon"),
        ("ToggleSwitch", "Use Alpha AI"),
        ("ToggleSwitch", "Use Beta AI"),
    ]


def test_selecting_through_ui_automation_changes_nova_like_a_click(
    report: dict[str, object],
) -> None:
    assert report["selected"] == [
        {"name": "Reduce motion: On", "result": "selected"},
        {"name": "Memory", "result": "selected"},
    ]
    after = report["after"]
    assert isinstance(after, dict)
    assert after["reduce_motion"] == "on"
    assert after["saved"] == ["on"]  # saved once, as a user change
    assert after["page"] == "memory"
