"""Hardened mode on real Windows (ADR-0011 L4; plan tests N4 and N5).

These tests create and delete real Windows Firewall rules with administrator rights, so
they run only when ``FIREWALL_TESTS=1`` is set: in Windows CI (an administrator account),
never by default and never on the owner's PC unless the owner chooses to. With the
variable set, anything that would make them meaningless fails instead of skipping.

Stand-in worker: a copy of Windows' own ``curl.exe`` in a temporary folder (M8 has no
worker binary yet; llama-server arrives in M8.5). The firewall rule is for that copy's
path only. It contacts only the documentation address 192.0.2.1 (TEST-NET-1).

How a block is seen: a blocked TCP connect fails at once with an OS error. A blocked UDP
send does not: the first Windows CI run showed the firewall drops the datagram silently
and curl just waits for an answer. So the UDP block is shown by the Windows Filtering
Platform's own record of the drop (Security log event 5152), with "Filtering Platform
Packet Drop" auditing turned on for the test and set back afterwards.
"""

from __future__ import annotations

import json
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


PACKET_DROP = "{0CCE9225-69AE-11D9-BED3-505054503030}"  # "Filtering Platform Packet Drop"
DROP_EVENT = 5152  # "The Windows Filtering Platform has blocked a packet"


def drop_auditing() -> str:
    """The subcategory's current setting, as auditpol reports it (English CI runner)."""
    return run_powershell(
        f'(auditpol /get "/subcategory:{PACKET_DROP}" /r | ConvertFrom-Csv)."Inclusion Setting"'
    ).strip()


def set_drop_auditing(failure: bool) -> None:
    flag = "enable" if failure else "disable"
    run_powershell(f'auditpol /set "/subcategory:{PACKET_DROP}" /failure:{flag} | Out-Null')


def last_security_record() -> int:
    out = run_powershell("(Get-WinEvent -LogName Security -MaxEvents 1).RecordId").strip()
    return int(out)


def drops_for(exe: Path, after_record: int) -> list[dict[str, str]]:
    """Packet-drop events newer than ``after_record`` for this exact program copy."""
    script = (
        "$found = @(Get-WinEvent -LogName Security -FilterXPath "
        f"'*[System[EventID={DROP_EVENT} and EventRecordID>{after_record}]]' "
        "-ErrorAction SilentlyContinue | ForEach-Object { "
        "$d = @{}; ([xml]$_.ToXml()).Event.EventData.Data | "
        "ForEach-Object { $d[$_.Name] = [string]$_.'#text' }; [pscustomobject]$d }); "
        "ConvertTo-Json -InputObject $found -Depth 3 -Compress"
    )
    out = run_powershell(script).strip()
    events: list[dict[str, str]] = json.loads(out) if out else []
    # The log names the program by device path (\device\harddiskvolumeN\...), so
    # compare without the drive letter.
    tail = str(exe)[2:].lower()
    return [e for e in events if str(e.get("Application", "")).lower().endswith(tail)]


def wait_for_drop(exe: Path, after_record: int, port: str, protocol: str) -> dict[str, str]:
    deadline = time.monotonic() + 15
    while True:
        for event in drops_for(exe, after_record):
            if (
                event.get("DestAddress") == "192.0.2.1"
                and event.get("DestPort") == port
                and event.get("Protocol") == protocol
            ):
                return event
        assert time.monotonic() < deadline, f"no packet-drop event for port {port}"
        time.sleep(1)


async def test_n4_n5_hardened_mode_blocks_tcp_and_udp_and_a_deleted_rule_is_noticed(
    tmp_path: Path,
) -> None:
    exe = curl_copy(tmp_path)
    before_setting = drop_auditing()
    set_drop_auditing(True)
    try:
        await _hardened_mode_checks(exe)
    finally:
        if "Failure" not in before_setting:
            set_drop_auditing(False)
        assert drop_auditing() == before_setting


async def _hardened_mode_checks(exe: Path) -> None:
    # Control, before any rule: the attempts must not fail at once, and nothing may drop
    # them, or this test could not tell the rule's block from anything else.
    mark = last_security_record()
    for url in (TCP_URL, UDP_URL):
        _, elapsed = attempt(exe, url)
        assert elapsed > 3, f"{url} failed at once without a rule; the test cannot tell"
    assert drops_for(exe, mark) == [], "packets were dropped before NOVA added any rule"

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

        # N4: with the rule, a TCP connect fails at once with an OS error, and the
        # firewall records dropping both the TCP connect and the UDP datagram.
        mark = last_security_record()
        code, elapsed = attempt(exe, TCP_URL)
        assert code == 7, f"curl exit code {code}"  # 7: could not connect
        assert elapsed < 2
        wait_for_drop(exe, mark, port="9", protocol="6")
        code, _ = attempt(exe, UDP_URL)
        assert code != 0
        wait_for_drop(exe, mark, port="69", protocol="17")

        # N5: a rule deleted outside NOVA is noticed at the next start: Standard again.
        run_powershell(f"Remove-NetFirewallRule -Group '{FIREWALL_GROUP}'")
        after = await network_status(True, [exe])
        assert after.mode is NetworkMode.STANDARD
        assert after.problem == "firewall rule missing or disabled for: curl.exe"
    finally:
        run_powershell(firewall_removal_script())
    # Removing again, with nothing left to remove, is success (remove_hardening's case
    # when the rules were deleted outside NOVA).
    run_powershell(firewall_removal_script())
    leftover = await check_firewall([exe])
    assert leftover.mode is NetworkMode.STANDARD
