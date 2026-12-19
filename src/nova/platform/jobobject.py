"""Windows Job Objects for worker processes (F5, ADR-0011): lifetime and resource limits.

A Job Object gives three things here:

- **KILL_ON_JOB_CLOSE:** when NOVA closes the job (or NOVA itself ends, even by a crash),
  Windows ends every process in it. No worker outlives NOVA.
- **A memory limit** for each process (``JOB_OBJECT_LIMIT_PROCESS_MEMORY``).
- **A CPU rate cap** where Windows supports it (Windows 8 and later); if the cap is
  refused, the job still works and :attr:`JobObject.cpu_rate_applied` says so.

**A Job Object does not restrict network access** (ADR-0011): that is the network
layers' job (``nova.platform.netguard``).

Workers are created suspended, assigned to the job, and only then resumed
(:func:`resume_process`), so a worker cannot start anything before its limits apply.

This module and ``elevation.py`` are the only ``nova.platform`` files that may use
``ctypes`` (architecture rule). Everything here is Windows-only; elsewhere every entry
point raises :class:`JobObjectError`.
"""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes
from typing import Any

from nova.core.errors import NovaError

# Job object information classes and limit flags (winnt.h)
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION = 15
_JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
_JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION = 0x00000400
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JOB_OBJECT_CPU_RATE_CONTROL_ENABLE = 0x1
_JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP = 0x4
# Access rights and snapshot flags
_PROCESS_TERMINATE = 0x0001
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_THREAD_SUSPEND_RESUME = 0x0002
_TH32CS_SNAPTHREAD = 0x00000004
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class JobObjectError(NovaError):
    """A Job Object could not be created, configured or used."""


class _BasicLimits(ctypes.Structure):
    _fields_ = (
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", wintypes.DWORD),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", wintypes.DWORD),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", wintypes.DWORD),
        ("SchedulingClass", wintypes.DWORD),
    )


class _IoCounters(ctypes.Structure):
    _fields_ = tuple((name, ctypes.c_uint64) for name in ("r", "w", "o", "rb", "wb", "ob"))


class _ExtendedLimits(ctypes.Structure):
    _fields_ = (
        ("BasicLimitInformation", _BasicLimits),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    )


class _CpuRate(ctypes.Structure):
    _fields_ = (("ControlFlags", wintypes.DWORD), ("CpuRate", wintypes.DWORD))


class _ThreadEntry(ctypes.Structure):
    _fields_ = (
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ThreadID", wintypes.DWORD),
        ("th32OwnerProcessID", wintypes.DWORD),
        ("tpBasePri", wintypes.LONG),
        ("tpDeltaPri", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
    )


def _kernel32() -> Any:  # a ctypes.WinDLL; typed loosely so Linux type checks pass
    if sys.platform != "win32":
        raise JobObjectError("Job Objects exist only on Windows")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.SetInformationJobObject.argtypes = (
        wintypes.HANDLE,
        ctypes.c_int,
        wintypes.LPVOID,
        wintypes.DWORD,
    )
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    kernel32.IsProcessInJob.restype = wintypes.BOOL
    kernel32.IsProcessInJob.argtypes = (
        wintypes.HANDLE,
        wintypes.HANDLE,
        ctypes.POINTER(wintypes.BOOL),
    )
    kernel32.TerminateJobObject.restype = wintypes.BOOL
    kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    kernel32.Thread32Next.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ThreadEntry))
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.OpenThread.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.ResumeThread.restype = wintypes.DWORD
    kernel32.ResumeThread.argtypes = (wintypes.HANDLE,)
    return kernel32


def _fail(what: str) -> JobObjectError:
    code = ctypes.get_last_error() if sys.platform == "win32" else 0
    return JobObjectError(f"{what} failed", detail=f"Windows error {code}")


class JobObject:
    """One Job Object holding one worker. Close it to end the worker."""

    def __init__(self, *, memory_limit_mb: int | None, cpu_rate_percent: int | None) -> None:
        self._k: Any = _kernel32()
        handle = self._k.CreateJobObjectW(None, None)
        if not handle:
            raise _fail("CreateJobObject")
        self._handle: int | None = handle
        limits = _ExtendedLimits()
        flags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | _JOB_OBJECT_LIMIT_DIE_ON_UNHANDLED_EXCEPTION
        if memory_limit_mb is not None:
            flags |= _JOB_OBJECT_LIMIT_PROCESS_MEMORY
            limits.ProcessMemoryLimit = memory_limit_mb * 1024 * 1024
        limits.BasicLimitInformation.LimitFlags = flags
        if not self._k.SetInformationJobObject(
            handle,
            _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
            ctypes.byref(limits),
            ctypes.sizeof(limits),
        ):
            error = _fail("SetInformationJobObject (limits)")
            self.close()
            raise error
        self.memory_limit_mb = memory_limit_mb
        self.cpu_rate_applied = False
        if cpu_rate_percent is not None:
            rate = _CpuRate()
            rate.ControlFlags = (
                _JOB_OBJECT_CPU_RATE_CONTROL_ENABLE | _JOB_OBJECT_CPU_RATE_CONTROL_HARD_CAP
            )
            rate.CpuRate = max(1, min(100, cpu_rate_percent)) * 100  # in 1/100 of a percent
            self.cpu_rate_applied = bool(
                self._k.SetInformationJobObject(
                    handle,
                    _JOB_OBJECT_CPU_RATE_CONTROL_INFORMATION,
                    ctypes.byref(rate),
                    ctypes.sizeof(rate),
                )
            )

    @property
    def closed(self) -> bool:
        return self._handle is None

    def assign(self, pid: int) -> None:
        """Put a (suspended) process into this job."""
        if self._handle is None:
            raise JobObjectError("the job is closed")
        process = self._k.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            raise _fail("OpenProcess")
        try:
            if not self._k.AssignProcessToJobObject(self._handle, process):
                raise _fail("AssignProcessToJobObject")
        finally:
            self._k.CloseHandle(process)

    def contains(self, pid: int) -> bool:
        if self._handle is None:
            return False
        process = self._k.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not process:
            return False
        try:
            result = wintypes.BOOL(False)
            if not self._k.IsProcessInJob(process, self._handle, ctypes.byref(result)):
                return False
            return bool(result.value)
        finally:
            self._k.CloseHandle(process)

    def terminate(self, exit_code: int = 1) -> None:
        if self._handle is not None:
            self._k.TerminateJobObject(self._handle, exit_code)

    def close(self) -> None:
        """Close the job: Windows ends every process still in it (KILL_ON_JOB_CLOSE)."""
        handle, self._handle = self._handle, None
        if handle is not None:
            self._k.CloseHandle(handle)


def resume_process(pid: int) -> int:
    """Resume the threads of a process created suspended. Returns how many were resumed."""
    k = _kernel32()
    snapshot = k.CreateToolhelp32Snapshot(_TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == _INVALID_HANDLE_VALUE:
        raise _fail("CreateToolhelp32Snapshot")
    resumed = 0
    try:
        entry = _ThreadEntry()
        entry.dwSize = ctypes.sizeof(entry)
        more = k.Thread32First(snapshot, ctypes.byref(entry))
        while more:
            if entry.th32OwnerProcessID == pid:
                thread = k.OpenThread(_THREAD_SUSPEND_RESUME, False, entry.th32ThreadID)
                if not thread:
                    raise _fail("OpenThread")
                try:
                    if k.ResumeThread(thread) == 0xFFFFFFFF:
                        raise _fail("ResumeThread")
                    resumed += 1
                finally:
                    k.CloseHandle(thread)
            more = k.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        k.CloseHandle(snapshot)
    if not resumed:
        raise JobObjectError("the worker had no thread to resume")
    return resumed
