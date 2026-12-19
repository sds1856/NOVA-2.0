"""Idle CPU of the whole window on the Chat page (M4.6, M4.7): the animated orb, a
blinking text cursor, the status panel receiving a snapshot every second and a
conversation on screen must stay under NOVA's 2 % idle target, at
100 % and 200 % scale. Each measurement runs in its own process (``window_cpu_probe``);
the median of five 5-second runs is compared, so one noisy sample on a shared CI machine does
not decide the result."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys

import pytest

from tests.gui.test_orb import CPU_RUNS, CPU_SECONDS, IDLE_CPU_TARGET_PERCENT, REPO


def _probe(scale: str, mode: str) -> dict[str, float]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NOVA_", "QT_"))}
    env["QT_SCALE_FACTOR"] = scale
    result = subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, "-m", "tests.gui.window_cpu_probe", CPU_SECONDS, mode],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    data: dict[str, float] = json.loads(result.stdout.strip().splitlines()[-1])
    return data


@pytest.mark.cpu
@pytest.mark.parametrize("mode", ["empty", "conversation"])
@pytest.mark.parametrize("scale", ["1", "2"])
def test_window_idle_cpu_is_below_the_target(scale: str, mode: str) -> None:
    runs = [_probe(scale, mode) for _ in range(CPU_RUNS)]
    for data in runs:
        assert data["dpr"] == float(scale)
        assert data["messages"] == (20 if mode == "conversation" else 0)
        assert data["orb_paints"] > 0  # the orb really animated while measuring
        assert data["status_shown"]  # the docked status panel is on screen
        assert data["snapshots"] >= 3  # and received live snapshots
    cpu = statistics.median(r["cpu"] for r in runs)
    samples = [round(r["cpu"], 2) for r in runs]
    print(f"window idle CPU ({mode}) at scale {scale}: median {cpu:.2f} % of {samples}")
    assert cpu < IDLE_CPU_TARGET_PERCENT, runs
