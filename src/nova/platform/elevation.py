"""Optional "Hardened" network mode (ADR-0011 L4): Windows Firewall rules, created with
administrator rights only after the user agrees in NOVA **and** in one UAC prompt.

Flow of :func:`harden_network`:

1. The plan is shown in NOVA's window first (:class:`HardenPlan`: each rule, what it
   blocks, and what it does not). The user must agree; nothing else can (``confirm``).
2. The decision is written to the audit log **before** anything changes; if it cannot be
   written, nothing changes.
3. One elevated, hidden Windows PowerShell runs NOVA's own script (``-EncodedCommand``, no
   script file) through the Windows "run as administrator" verb, which shows the UAC
   prompt. Cancelling it changes nothing.
4. The rules are read back and verified (``check``, normally
   :func:`nova.platform.netguard.check_firewall`); only verified rules make the mode
   Hardened.

This module and ``jobobject.py`` are the only ``nova.platform`` files that use ``ctypes``.
The elevated helper started here is the only process NOVA starts outside the Process
Supervisor (an architecture rule names it). Windows only.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import sys
from collections.abc import Awaitable, Callable, Mapping
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from nova.core.audit import AuditLog
from nova.core.errors import NovaError
from nova.platform.netguard import (
    FIREWALL_RULE_PREFIX,
    HARDENED_CLAIM,
    HARDENED_LIMITS,
    FirewallError,
    NetworkStatus,
    firewall_removal_script,
    firewall_rule_script,
)
from nova.platform.processes import encoded_powershell_arguments, powershell_path

logger = logging.getLogger(__name__)

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_FLAG_NO_UI = 0x00000400
_SW_HIDE = 0
_WAIT_OBJECT_0 = 0
_ERROR_CANCELLED = 1223
_COINIT_APARTMENTTHREADED = 0x2
_COINIT_DISABLE_OLE1DDE = 0x4
ELEVATED_TIMEOUT_S = 120.0


class ElevationCancelledError(NovaError):
    """The user declined the Windows UAC prompt."""


class _ShellExecuteInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", wintypes.LPVOID),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIconOrMonitor", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    )


def _quote_argument(arg: str) -> str:
    # The arguments are NOVA's own flags and a base64 string: no spaces or quotes to escape.
    if any(ch in arg for ch in ' "\t\n'):
        raise FirewallError("An elevated helper argument is malformed")
    return arg


def run_elevated_powershell(script: str, *, timeout_s: float = ELEVATED_TIMEOUT_S) -> int:
    """Run ``script`` in an elevated, hidden Windows PowerShell; shows one UAC prompt.
    Blocking (call it in a thread). Returns the exit code."""
    if sys.platform != "win32":
        raise FirewallError("Firewall rules exist only on Windows")
    shell32: Any = ctypes.WinDLL("shell32", use_last_error=True)
    kernel32: Any = ctypes.WinDLL("kernel32", use_last_error=True)
    ole32: Any = ctypes.WinDLL("ole32")
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    shell32.ShellExecuteExW.argtypes = (ctypes.POINTER(_ShellExecuteInfo),)
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel32.TerminateProcess.restype = wintypes.BOOL
    kernel32.TerminateProcess.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED | _COINIT_DISABLE_OLE1DDE)

    tool = str(powershell_path())
    parameters = " ".join(_quote_argument(a) for a in encoded_powershell_arguments(script))
    info = _ShellExecuteInfo()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_FLAG_NO_UI
    info.lpVerb = "runas"  # "Run as administrator": Windows shows the UAC prompt
    info.lpFile = tool
    info.lpParameters = parameters
    info.nShow = _SW_HIDE
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == _ERROR_CANCELLED:
            raise ElevationCancelledError("You declined the Windows administrator prompt")
        raise FirewallError("The administrator helper could not start", detail=f"error {error}")
    handle = info.hProcess
    if not handle:
        raise FirewallError("The administrator helper gave no process to wait for")
    try:
        if kernel32.WaitForSingleObject(handle, int(timeout_s * 1000)) != _WAIT_OBJECT_0:
            kernel32.TerminateProcess(handle, 1)
            raise FirewallError("The administrator helper did not finish in time")
        code = wintypes.DWORD(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise FirewallError("The administrator helper's result could not be read")
        return int(code.value)
    finally:
        kernel32.CloseHandle(handle)


@dataclass(frozen=True, slots=True)
class HardenPlan:
    """What the user is shown before agreeing: one outbound block rule per program."""

    rules: tuple[tuple[str, Path], ...]  # (rule name, program)
    claim: str = HARDENED_CLAIM
    limits: tuple[str, ...] = HARDENED_LIMITS
    note: str = (
        "Windows will ask for administrator permission once. The rules can be removed "
        "again from the same place."
    )


Confirm = Callable[[HardenPlan], Awaitable[bool]]
Elevate = Callable[[str], int]
Check = Callable[[], Awaitable[NetworkStatus]]


async def harden_network(
    programs: Mapping[str, Path],
    *,
    confirm: Confirm,
    audit: AuditLog,
    check: Check,
    elevate: Elevate = run_elevated_powershell,
) -> NetworkStatus:
    """Create the firewall rules after consent in NOVA and in UAC, then verify them.
    Raises :class:`ElevationCancelledError` or :class:`FirewallError`; returns the
    verified status (Standard, with the reason, if verification fails)."""
    if not programs:
        raise FirewallError("There are no worker programs to protect yet")
    script = firewall_rule_script(programs)  # validates every path before asking
    plan = HardenPlan(
        tuple((FIREWALL_RULE_PREFIX + name, path) for name, path in sorted(programs.items()))
    )
    agreed = await confirm(plan)
    target = f"{len(plan.rules)} firewall rules"
    audit.record(  # audit first: if this fails, nothing changes
        actor="user",
        action="network.harden",
        target=target,
        decision="approved" if agreed else "denied",
        outcome="requested" if agreed else "not_changed",
    )
    if not agreed:
        raise ElevationCancelledError("Hardened mode was not turned on")
    try:
        code = await asyncio.to_thread(elevate, script)
    except ElevationCancelledError:
        audit.record(
            actor="user",
            action="network.harden",
            target=target,
            decision="denied",
            outcome="uac_declined",
        )
        raise
    if code != 0:
        audit.record(
            actor="system", action="network.harden", target=target, decision="n-a", outcome="failed"
        )
        raise FirewallError("The firewall rules could not be created", detail=f"exit code {code}")
    status = await check()
    audit.record(
        actor="system",
        action="network.harden",
        target=target,
        decision="n-a",
        outcome="verified" if status.problem == "" else "not_verified",
    )
    return status


async def remove_hardening(
    *, audit: AuditLog, check: Check, elevate: Elevate = run_elevated_powershell
) -> NetworkStatus:
    """Remove NOVA's firewall rules (one UAC prompt); the mode becomes Standard."""
    audit.record(
        actor="user",
        action="network.unharden",
        target="firewall rules",
        decision="approved",
        outcome="requested",
    )
    code = await asyncio.to_thread(elevate, firewall_removal_script())
    if code != 0:
        raise FirewallError("The firewall rules could not be removed", detail=f"exit code {code}")
    return await check()
