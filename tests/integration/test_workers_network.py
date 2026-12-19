"""Hardened mode on real Windows (ADR-0011 L4; plan tests N4 and N5).

These tests create and delete real Windows Firewall rules with administrator rights, so
they run only when ``FIREWALL_TESTS=1`` is set: in Windows CI (an administrator account),
never by default and never on the owner's PC unless the owner chooses to. With the
variable set, anything that would make them meaningless fails instead of skipping.

Stand-in worker: a copy of Windows' own ``curl.exe`` in a temporary folder (M8 has no
worker binary yet; llama-server arrives in M8.5). The firewall rule is for that copy's
path only. It contacts only the documentation address 192.0.2.1 (TEST-NET-1).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from nova.core.audit import AuditLog
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.platform.elevation import HardenPlan, harden_network
from nova.platform.netguard import (
    FIREWALL_GROUP,
    NetworkMode,
    check_firewall,
    firewall_removal_script,
    network_status,
)
from nova.platform.processes import run_powershell

FIREWALL_TESTS_ENV = "FIREWALL_TESTS"  # not NOVA_*: those are cleared for every test
ENABLED = os.environ.get(FIREWALL_TESTS_ENV) == "1"

pytestmark = pytest.mark.skipif(
    not ENABLED, reason=f"changes Windows Firewall rules: set {FIREWALL_TESTS_ENV}=1 to run"
)


def curl_copy(tmp_path: Path) -> Path:
    assert sys.platform == "win32", "the firewall tests need Windows"
    source = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "curl.exe"
    assert source.is_file(), "Windows' curl.exe is missing"
    folder = tmp_path / "nova-fw-worker"
    folder.mkdir()
    target = folder / "curl.exe"
    shutil.copy2(source, target)
    return target


def attempt(exe: Path, url: str) -> tuple[int, float]:
    began = time.monotonic()
    done = subprocess.run(  # noqa: S603 - a test copy of Windows' curl, a TEST-NET address
        [str(exe), "-s", "-o", "NUL", "--connect-timeout", "4", "--max-time", "6", url],
        capture_output=True,
        timeout=30,
        check=False,
    )
    return done.returncode, time.monotonic() - began


TCP_URL = "http://192.0.2.1:9/"
UDP_URL = "tftp://192.0.2.1:69/nova-test"  # TFTP runs over UDP


async def test_n4_n5_hardened_mode_blocks_at_once_and_a_deleted_rule_is_noticed(
    tmp_path: Path,
) -> None:
    exe = curl_copy(tmp_path)
    # Control, before any rule: the attempts must not fail at once, or this test could
    # not tell a firewall block from the network's own answer.
    for url in (TCP_URL, UDP_URL):
        _, elapsed = attempt(exe, url)
        assert elapsed > 3, f"{url} failed at once without a rule; the test cannot tell"

    audit = AuditLog(Storage.in_memory(), UnavailableSecretStore("tests"))

    async def agree(plan: HardenPlan) -> bool:
        assert plan.rules == (("NOVA 2.0 worker block: fwtest", exe),)
        return True

    async def check() -> object:
        return await check_firewall([exe])

    try:
        status = await harden_network(
            {"fwtest": exe},
            confirm=agree,
            audit=audit,
            check=check,  # type: ignore[arg-type]
        )
        assert status.mode is NetworkMode.HARDENED, status.problem

        # N4: with the rule, TCP connect and UDP send fail at once with an OS error.
        code, elapsed = attempt(exe, TCP_URL)
        assert code == 7, f"curl exit code {code}"  # 7: could not connect
        assert elapsed < 2
        code, elapsed = attempt(exe, UDP_URL)
        assert code != 0
        assert elapsed < 2

        # N5: a rule deleted outside NOVA is noticed at the next start: Standard again.
        run_powershell(f"Remove-NetFirewallRule -Group '{FIREWALL_GROUP}'")
        after = await network_status(True, [exe])
        assert after.mode is NetworkMode.STANDARD
        assert after.problem == "firewall rule missing or disabled for: curl.exe"
    finally:
        run_powershell(firewall_removal_script())
    leftover = await check_firewall([exe])
    assert leftover.mode is NetworkMode.STANDARD
