"""Worker network layers (M8.4, ADR-0011): L2 audit hook (N1), L3 connection monitor
(N2, N3), firewall rule checks and the Hardened flow (N5 logic; N4/N5 on real Windows
are in tests/integration/test_workers_network.py). N6: nothing here asserts AppContainer
protection.

Only the documentation address 192.0.2.1 (TEST-NET-1) is ever contacted.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import psutil
import pytest

from nova.core.audit import AuditLog, AuditWriteError
from nova.core.secret_store import UnavailableSecretStore
from nova.core.storage import Storage
from nova.core.tasks import TaskSupervisor
from nova.platform import netguard
from nova.platform.elevation import ElevationCancelledError, HardenPlan, harden_network
from nova.platform.netguard import (
    FIREWALL_GROUP,
    HARDENED_CLAIM,
    STANDARD_CLAIM,
    ConnectionMonitor,
    FirewallError,
    NetworkMode,
    SocketInfo,
    check_firewall,
    evaluate_firewall,
    firewall_removal_script,
    firewall_rule_script,
    is_violation,
    monitor_workers,
    network_guard_hook,
    network_status,
    parse_firewall_state,
    standard_status,
)
from nova.platform.processes import (
    PinnedFile,
    ProcessSupervisor,
    WorkerSpec,
    WorkerState,
    build_command,
    file_sha256,
)

WINDOWS = sys.platform == "win32"
SRC = Path(__file__).resolve().parents[2] / "src"
TEST_NET = "192.0.2.1"


def audit_log() -> AuditLog:
    return AuditLog(Storage.in_memory(), UnavailableSecretStore("tests"))


def actions(audit: AuditLog) -> list[tuple[str, str, str]]:
    return [(e.action, e.decision, e.outcome) for e in audit.entries()]


async def wait_until(condition: Callable[[], bool], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.02)


# ---------------------------------------------------------------------------- L2 (N1)


class TestAuditHookRules:
    @pytest.mark.parametrize(
        ("event", "args"),
        [
            ("socket.connect", (None, (TEST_NET, 80))),
            ("socket.connect", (None, ("::ffff:192.0.2.1", 80, 0, 0))),
            ("socket.sendto", (None, ("8.8.8.8", 53))),
            ("socket.sendmsg", (None, ("10.0.0.1", 9))),
            ("socket.bind", (None, ("0.0.0.0", 8080))),  # noqa: S104 - test data
            ("socket.connect", (None, ("localhost", 80))),  # a name needs a lookup
            ("socket.getaddrinfo", ("example.org", 443, 0, 0, 0)),
            ("socket.getaddrinfo", (b"example.org", 443, 0, 0, 0)),
            ("socket.gethostbyname", ("example.org",)),
            ("socket.gethostbyaddr", (TEST_NET,)),
            ("socket.getnameinfo", ((TEST_NET, 80), 0)),
        ],
    )
    def test_external_targets_are_refused(self, event: str, args: tuple[object, ...]) -> None:
        with pytest.raises(PermissionError, match="network guard"):
            network_guard_hook(event, args)

    @pytest.mark.parametrize(
        ("event", "args"),
        [
            ("socket.connect", (None, ("127.0.0.1", 80))),
            ("socket.connect", (None, ("::1", 80, 0, 0))),
            ("socket.connect", (None, ("::ffff:127.0.0.1", 80, 0, 0))),
            ("socket.bind", (None, ("127.0.0.1", 0))),
            ("socket.connect", (None, "/tmp/nova.sock")),  # AF_UNIX  # noqa: S108 - test data
            ("socket.getaddrinfo", ("127.0.0.1", 80, 0, 0, 0)),
            ("open", ("file.txt", "r", 0)),
            ("socket.__new__", (None, 2, 1, 0)),
        ],
    )
    def test_loopback_and_other_events_pass(self, event: str, args: tuple[object, ...]) -> None:
        network_guard_hook(event, args)


WORKER_PROBE = """
import json, socket, sys
sys.path.insert(0, {src!r})
from nova.platform.netguard import install_network_guard
install_network_guard()
result = {{}}
def attempt(name, call):
    try:
        call()
        result[name] = "allowed"
    except PermissionError as exc:
        result[name] = "refused" if "network guard" in str(exc) else "other"
    except OSError as exc:
        result[name] = "oserror"
attempt("tcp", lambda: socket.create_connection(({net!r}, 9), timeout=5))
attempt("udp", lambda: socket.socket(socket.AF_INET, socket.SOCK_DGRAM).sendto(b"x", ({net!r}, 9)))
attempt("dns", lambda: socket.getaddrinfo("example.org", 443))
server = socket.socket()
server.bind(("127.0.0.1", 0))
server.listen(1)
attempt("loopback", lambda: socket.create_connection(server.getsockname(), timeout=5).close())
print(json.dumps(result))
"""


def test_n1_the_audit_hook_blocks_a_python_workers_external_connect() -> None:
    """N1: in a separate Python worker process, with the guard installed first."""
    source = WORKER_PROBE.format(src=str(SRC), net=TEST_NET)
    began = time.monotonic()
    done = subprocess.run(  # noqa: S603 - this test's own interpreter and code
        [sys.executable, "-c", source],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result == {"tcp": "refused", "udp": "refused", "dns": "refused", "loopback": "allowed"}
    assert time.monotonic() - began < 30  # refused at once, not timed out


def test_the_guard_is_never_installed_in_novas_own_process() -> None:
    assert netguard._installed is False  # pyright: ignore[reportPrivateUsage]


# ---------------------------------------------------------------------------- L3 rules


def sock(
    kind: str = "tcp",
    local: tuple[str, int] | None = ("127.0.0.1", 5000),
    remote: tuple[str, int] | None = None,
    status: str = "ESTABLISHED",
) -> SocketInfo:
    return SocketInfo(1, kind, local, remote, status)


class TestViolationRules:
    @pytest.mark.parametrize(
        "info",
        [
            sock(local=("10.0.0.5", 50000), remote=(TEST_NET, 9), status="SYN_SENT"),
            sock(local=("0.0.0.0", 8080), status="LISTEN"),  # noqa: S104 - test data: reachable from the LAN
            sock(local=("::", 8080), status="LISTEN"),
            sock("udp", local=("0.0.0.0", 5353), status="NONE"),  # noqa: S104 - test data
            sock("udp", local=("192.0.2.2", 50000), remote=(TEST_NET, 9), status="NONE"),
            sock(local=("127.0.0.1", 50000), remote=("8.8.8.8", 443)),
        ],
    )
    def test_external_sockets_are_violations(self, info: SocketInfo) -> None:
        assert is_violation(info)

    @pytest.mark.parametrize(
        "info",
        [
            sock(local=("127.0.0.1", 8080), status="LISTEN"),
            sock(local=("127.0.0.1", 8080), remote=("127.0.0.1", 50000)),
            sock(local=("::1", 8080), status="LISTEN"),
            sock(local=("::ffff:127.0.0.1", 8080), status="LISTEN"),
            sock("udp", local=("127.0.0.1", 5000), status="NONE"),
            sock(local=("0.0.0.0", 0), status="NONE"),  # created, not bound yet  # noqa: S104 - test data
            sock(local=None, status="NONE"),
        ],
    )
    def test_loopback_sockets_are_not(self, info: SocketInfo) -> None:
        assert not is_violation(info)


class FakeWorkers:
    def __init__(self) -> None:
        self.pids = {"llm": 111}
        self.killed: list[tuple[str, str, bool]] = []

    def running_pids(self) -> dict[str, int]:
        return dict(self.pids)

    def kill(self, name: str, reason: str, *, block: bool) -> None:
        self.killed.append((name, reason, block))


class TestMonitorResponse:
    def test_first_violation_kills_and_audits_a_repeat_blocks(self) -> None:
        workers = FakeWorkers()
        audit = audit_log()
        bad = sock(local=("10.0.0.5", 5), remote=(TEST_NET, 9), status="SYN_SENT")
        monitor = ConnectionMonitor(workers, TaskSupervisor(), audit=audit, lister=lambda _: [bad])
        assert len(monitor.check_once()) == 1
        assert workers.killed[0][2] is False
        assert "TCP 192.0.2.1:9 (SYN_SENT)" in workers.killed[0][1]
        monitor.check_once()
        assert workers.killed[1][2] is True
        assert "blocked until you allow it" in workers.killed[1][1]
        assert actions(audit) == [
            ("network.violation", "denied", "killed"),
            ("network.violation", "denied", "blocked"),
        ]

    def test_clean_workers_are_left_alone(self) -> None:
        workers = FakeWorkers()
        monitor = ConnectionMonitor(
            workers, TaskSupervisor(), lister=lambda _: [sock(status="LISTEN")]
        )
        assert monitor.check_once() == []
        assert workers.killed == []

    def test_a_worker_that_cannot_be_inspected_is_reported_not_ignored(self) -> None:
        def denied(pid: int) -> list[SocketInfo]:
            raise psutil.AccessDenied(pid)

        monitor = ConnectionMonitor(FakeWorkers(), TaskSupervisor(), lister=denied)
        monitor.check_once()
        assert "did not allow" in monitor.unchecked["llm"]

    async def test_the_monitor_runs_only_while_workers_run(self) -> None:
        workers = FakeWorkers()
        tasks = TaskSupervisor()
        monitor = ConnectionMonitor(workers, tasks, interval_s=0.01, lister=lambda _: [])
        monitor.wake()
        await wait_until(lambda: monitor.checks >= 3)
        workers.pids.clear()
        await wait_until(lambda: not monitor.running)
        checks = monitor.checks
        await asyncio.sleep(0.05)
        assert monitor.checks == checks
        assert tasks.tasks(owner="netguard") == []

    async def test_an_audit_failure_does_not_stop_the_kill(self) -> None:
        class BrokenAudit:
            def record(self, **_: object) -> None:
                raise AuditWriteError("disk full")

        workers = FakeWorkers()
        bad = sock("udp", local=("0.0.0.0", 9), status="NONE")  # noqa: S104 - test data
        monitor = ConnectionMonitor(
            workers,
            TaskSupervisor(),
            audit=BrokenAudit(),  # type: ignore[arg-type]
            lister=lambda _: [bad],
        )
        monitor.check_once()
        assert workers.killed


# ---------------------------------------------------------------------------- L3 (N2, N3)


def _real_python() -> Path:
    base = Path(sys.base_prefix) / "python.exe"
    return base if WINDOWS and base.is_file() else Path(sys.executable).resolve()


PYTHON = _real_python()
PY_SHA = file_sha256(PYTHON)


def oneliner(program: str) -> str:
    """Multi-line worker code as one command-line value (values may hold no newlines)."""
    return f"exec(bytes.fromhex({program.encode().hex()!r}).decode())"


def py_worker(source: str, name: str = "test-worker") -> WorkerSpec:
    command = build_command({"-I", "-c"}, [("-I", None), ("-c", source)])
    return WorkerSpec(name, PinnedFile(PYTHON, PY_SHA), command, restart_limit=0)


LISTING_PROBE = """
import os, socket, sys, time
sys.path.insert(0, {src!r})
from nova.platform.netguard import psutil_sockets
probe = socket.socket()
probe.setblocking(False)
probe.connect_ex(({net!r}, 9))
time.sleep(0.2)
print(any(s.remote is not None and s.remote[0] == {net!r} for s in psutil_sockets(os.getpid())))
"""


def connecting_tcp_sockets_are_listed() -> bool:
    """Some sandboxes (not Windows) do not report a TCP socket that is still connecting.
    Checked in a child process: this test process never contacts any address."""
    done = subprocess.run(  # noqa: S603 - this test's own interpreter and code
        [sys.executable, "-c", LISTING_PROBE.format(src=str(SRC), net=TEST_NET)],
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    return done.stdout.strip().endswith("True")


class TestMonitorWithRealWorkers:
    async def _run(self, source: str) -> tuple[ProcessSupervisor, ConnectionMonitor, AuditLog]:
        tasks = TaskSupervisor()
        audit = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.05)
        monitor = monitor_workers(sup, tasks, audit=audit, interval_s=0.25)
        await sup.start(py_worker(source))  # wakes the monitor: no manual start
        assert monitor.running
        return sup, monitor, audit

    async def test_n2_a_tcp_attempt_is_detected_killed_and_audited(self) -> None:
        if not connecting_tcp_sockets_are_listed():
            assert not WINDOWS, "Windows must list connecting TCP sockets"
            pytest.skip("this system does not report TCP sockets that are still connecting")
        source = oneliner(
            "import socket, time\n"
            "while True:\n"
            "    try:\n"
            "        socket.create_connection(('192.0.2.1', 9), timeout=20)\n"
            "    except OSError:\n"
            "        time.sleep(0.05)\n"
        )
        began = time.monotonic()
        sup, monitor, audit = await self._run(source)
        await wait_until(lambda: sup.status("test-worker").state is WorkerState.FAILED)  # type: ignore[union-attr]
        elapsed = time.monotonic() - began
        assert elapsed < 0.25 + 5.0  # one interval plus a tolerance (start-up included)
        assert "opened a network connection" in sup.status("test-worker").reason  # type: ignore[union-attr]
        assert ("network.violation", "denied", "killed") in actions(audit)
        await sup.stop_all()
        assert monitor.checks >= 1

    async def test_n2_a_udp_endpoint_is_detected_killed_and_audited(self) -> None:
        # connect() on UDP only sets the destination: nothing is sent.
        source = (
            "import socket, time; s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); "
            "s.connect(('192.0.2.1', 9)); time.sleep(60)"
        )
        sup, _, audit = await self._run(source)
        await wait_until(lambda: sup.status("test-worker").state is WorkerState.FAILED)  # type: ignore[union-attr]
        reason = sup.status("test-worker").reason  # type: ignore[union-attr]
        # Windows' UDP table holds no destination: the socket is seen by its non-loopback
        # local endpoint instead (for example "UDP 0.0.0.0:55787").
        assert "opened a network connection (UDP " in reason
        if not WINDOWS:
            assert "UDP 192.0.2.1:9" in reason
        assert ("network.violation", "denied", "killed") in actions(audit)
        await sup.stop_all()

    async def test_n3_the_sampling_gap_is_real(self, tmp_path: Path) -> None:
        """A datagram sent and closed between two looks is NOT detected. This checks that
        the documented limit exists; it does not claim the gap is closed."""
        go, sent = tmp_path / "go", tmp_path / "sent"
        source = oneliner(
            "import os, socket, time\n"
            f"while not os.path.exists({str(go)!r}):\n"
            "    time.sleep(0.01)\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
            "try:\n"
            "    s.sendto(b'gap', ('192.0.2.1', 9))\n"
            "    result = 'sent'\n"
            "except OSError as exc:\n"
            "    result = type(exc).__name__\n"
            "s.close()\n"
            f"open({str(sent)!r}, 'w').write(result)\n"
            "time.sleep(60)\n"
        )
        tasks = TaskSupervisor()
        audit = audit_log()
        sup = ProcessSupervisor(tasks, audit=audit, poll_interval_s=0.05)
        monitor = ConnectionMonitor(sup, tasks, audit=audit)  # looks only when asked here
        await sup.start(py_worker(source))
        await asyncio.sleep(0.3)
        assert monitor.check_once() == []  # look 1: nothing yet
        go.touch()
        await wait_until(lambda: sent.exists() and sent.stat().st_size > 0)
        outcome = sent.read_text(encoding="utf-8")
        if outcome != "sent":
            await sup.stop_all()
            assert not WINDOWS, f"Windows must let the datagram leave ({outcome})"
            pytest.skip(f"this system refused the datagram ({outcome}); no gap to show")
        # The datagram was sent and the socket closed between the two looks.
        assert monitor.check_once() == []  # look 2: the datagram left unseen
        assert sup.status("test-worker").state is WorkerState.RUNNING  # type: ignore[union-attr]
        assert actions(audit) == [("worker.start", "n-a", "started")]
        await sup.stop_all()


# ---------------------------------------------------------------------------- L4 logic


STATE_JSON = {
    "profiles": [
        {"name": "Domain", "enabled": True},
        {"name": "Private", "enabled": True},
        {"name": "Public", "enabled": True},
    ],
    "rules": [
        {
            "name": "NOVA 2.0 worker block: llm",
            "program": "C:\\Users\\Me\\AppData\\Local\\NOVA\\bin\\llama-server.exe",
            "enabled": "True",
            "direction": "Outbound",
            "action": "Block",
        }
    ],
}
LLM = Path("C:/Users/me/AppData/Local/NOVA/bin/llama-server.exe")


class TestFirewallEvaluation:
    def test_all_profiles_on_and_every_program_blocked_is_hardened(self) -> None:
        status = evaluate_firewall(parse_firewall_state(json.dumps(STATE_JSON)), [LLM])
        assert status.mode is NetworkMode.HARDENED
        assert status.claim == HARDENED_CLAIM
        assert any("DNS Client" in limit for limit in status.limits)

    def test_a_single_object_instead_of_a_list_is_read(self) -> None:
        data = {"profiles": STATE_JSON["profiles"], "rules": STATE_JSON["rules"][0]}  # type: ignore[index]
        assert evaluate_firewall(parse_firewall_state(json.dumps(data)), [LLM]).mode is (
            NetworkMode.HARDENED
        )

    def test_a_firewall_profile_off_falls_back_to_standard(self) -> None:
        data = json.loads(json.dumps(STATE_JSON))
        data["profiles"][2]["enabled"] = False
        status = evaluate_firewall(parse_firewall_state(json.dumps(data)), [LLM])
        assert status.mode is NetworkMode.STANDARD
        assert status.problem == "Windows Firewall is off for: Public"

    @pytest.mark.parametrize(
        ("field", "value"),
        [("enabled", "False"), ("direction", "Inbound"), ("action", "Allow"), ("program", "")],
    )
    def test_a_rule_that_does_not_block_outbound_does_not_count(
        self, field: str, value: str
    ) -> None:
        data = json.loads(json.dumps(STATE_JSON))
        data["rules"][0][field] = value
        status = evaluate_firewall(parse_firewall_state(json.dumps(data)), [LLM])
        assert status.mode is NetworkMode.STANDARD
        assert "llama-server.exe" in status.problem

    def test_a_missing_rule_names_the_program(self) -> None:
        status = evaluate_firewall(
            parse_firewall_state(json.dumps(STATE_JSON)), [LLM, Path("C:/x/whisper.exe")]
        )
        assert status.problem == "firewall rule missing or disabled for: whisper.exe"

    def test_unreadable_output_is_an_error(self) -> None:
        with pytest.raises(FirewallError):
            parse_firewall_state("not json")
        status = evaluate_firewall(parse_firewall_state("{}"), [LLM])
        assert status.problem == "the firewall state could not be read"

    async def test_standard_unless_requested_and_verified(self) -> None:
        def query(_: str) -> str:
            return json.dumps(STATE_JSON)

        assert (await network_status(False, [LLM], query=query)).mode is NetworkMode.STANDARD
        assert (await network_status(True, [LLM], query=query)).mode is NetworkMode.HARDENED

        def broken(_: str) -> str:
            raise FirewallError("PowerShell failed")

        status = await check_firewall([LLM], query=broken)
        assert status.mode is NetworkMode.STANDARD
        assert "could not be read" in status.problem

    def test_standard_mode_never_claims_a_guarantee(self) -> None:
        status = standard_status()
        assert status.claim == STANDARD_CLAIM
        assert "not a guarantee" in status.claim
        text = " ".join((status.claim, *status.limits)).lower()
        assert "sampling gap" in text
        assert "dns" in text
        assert "zero network" not in text
        assert "guaranteed" not in text


class TestRuleScript:
    def test_paths_are_quoted_and_old_rules_replaced(self) -> None:
        program = Path(os.path.abspath(os.sep)) / "Users" / "O'Brien" / "llama-server.exe"
        script = firewall_rule_script({"llm": program})
        assert "Remove-NetFirewallRule -Group 'NOVA 2.0 workers'" in script
        assert f"-Program '{str(program).replace(chr(39), chr(39) * 2)}'" in script
        assert "O''Brien" in script
        assert "-Direction Outbound -Action Block" in script

    @pytest.mark.parametrize(
        "path",
        [
            Path("relative/x.exe"),
            Path(os.path.abspath(os.sep)) / "x\n.exe",
            Path(os.path.abspath(os.sep)) / "a\u2019b" / "x.exe",
            Path(os.path.abspath(os.sep)) / ("a" * 500),
        ],
    )
    def test_unusable_paths_are_refused(self, path: Path) -> None:
        with pytest.raises(FirewallError):
            firewall_rule_script({"llm": path})


class TestHardenFlow:
    async def _harden(
        self,
        *,
        agree: bool = True,
        elevate: Callable[[str], int] | None = None,
        audit: AuditLog | None = None,
    ) -> tuple[list[str], list[HardenPlan], AuditLog]:
        scripts: list[str] = []
        plans: list[HardenPlan] = []
        audit = audit or audit_log()

        async def confirm(plan: HardenPlan) -> bool:
            plans.append(plan)
            return agree

        def default_elevate(script: str) -> int:
            scripts.append(script)
            return 0

        async def check() -> netguard.NetworkStatus:
            return netguard.hardened_status()

        await harden_network(
            {"llm": LLM if WINDOWS else Path("/opt/nova/llama-server")},
            confirm=confirm,
            audit=audit,
            check=check,
            elevate=elevate or default_elevate,
        )
        return scripts, plans, audit

    async def test_the_user_sees_the_plan_and_the_decision_is_audited_first(self) -> None:
        scripts, plans, audit = await self._harden()
        assert plans[0].rules[0][0] == "NOVA 2.0 worker block: llm"
        assert "DNS" in " ".join(plans[0].limits)
        assert len(scripts) == 1
        assert actions(audit) == [
            ("network.harden", "approved", "requested"),
            ("network.harden", "n-a", "verified"),
        ]

    async def test_declining_in_nova_changes_nothing(self) -> None:
        audit = audit_log()
        with pytest.raises(ElevationCancelledError):
            await self._harden(agree=False, audit=audit)
        assert actions(audit) == [("network.harden", "denied", "not_changed")]

    async def test_declining_the_uac_prompt_is_audited(self) -> None:
        def cancelled(_: str) -> int:
            raise ElevationCancelledError("declined")

        audit = audit_log()
        with pytest.raises(ElevationCancelledError):
            await self._harden(elevate=cancelled, audit=audit)
        assert actions(audit)[-1] == ("network.harden", "denied", "uac_declined")

    async def test_a_failed_helper_is_an_error(self) -> None:
        with pytest.raises(FirewallError, match="could not be created"):
            await self._harden(elevate=lambda _: 1)

    async def test_without_an_audit_entry_nothing_is_elevated(self) -> None:
        class BrokenAudit:
            def record(self, **_: object) -> None:
                raise AuditWriteError("disk full")

        ran: list[str] = []
        with pytest.raises(AuditWriteError):
            await self._harden(
                elevate=lambda s: ran.append(s) or 0,
                audit=BrokenAudit(),  # type: ignore[arg-type]
            )
        assert ran == []

    async def test_no_programs_no_rules(self) -> None:
        async def confirm(_: HardenPlan) -> bool:
            raise AssertionError("must not ask")

        async def check() -> netguard.NetworkStatus:
            raise AssertionError("must not check")

        with pytest.raises(FirewallError, match="no worker programs"):
            await harden_network({}, confirm=confirm, audit=audit_log(), check=check)


def test_firewall_removal_succeeds_with_nothing_to_remove() -> None:
    # PowerShell's exit code follows the last command's error state, even a silenced
    # one; the script removes only rules it found and ends with an explicit exit 0.
    script = firewall_removal_script()
    assert f"Get-NetFirewallRule -Group '{FIREWALL_GROUP}'" in script
    assert "if ($rules.Count -gt 0) { $rules | Remove-NetFirewallRule }" in script
    assert script.endswith("exit 0")
