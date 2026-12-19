"""The Process Supervisor (F5, ADR-0011): the only code in NOVA that starts a process.

Every worker (``llama-server`` from M8.5; speech, OCR and the skill host later):

- is a **pinned file**: the executable and its support files (DLLs) are checked against
  their SHA-256 **before every start**, restarts included. A mismatch, a missing file or a
  link in their place refuses the start and is audited. NOVA never runs a program from
  ``PATH`` or one chosen by a model;
- gets a **fixed command line** from :func:`build_command`: options from the worker's
  allow-list only, no positional arguments, and never an option or value that makes it
  fetch anything (``-hf``, ``--hf-*``, ``--model-url``, any URL or UNC path; plan item
  S20);
- runs **hidden, at below-normal priority, with a minimal environment** (no proxy
  variables, no NOVA settings) and no console, input or output (``DEVNULL``);
- on Windows is created **suspended, placed in a Job Object** (kill on close, memory
  limit, CPU cap where supported) and only then resumed;
- is **watched**: an exit NOVA did not ask for is audited and restarted within a budget
  (:attr:`WorkerSpec.restart_limit` in :attr:`WorkerSpec.restart_window_s`), then marked
  FAILED; an optional heartbeat that keeps failing counts as a crash;
- is **stopped within a deadline**: terminate, wait, then kill and close the job.

A Job Object does **not** restrict network access; ``nova.platform.netguard`` does what
can be done (ADR-0011 section 2). Outside Windows (developer machines and Linux CI) there
is no Job Object, and :attr:`WorkerStatus.job` says so.

Logs and audit entries name the worker and its option names only, never option values
(an ``--api-key`` value must not reach a log).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import logging
import os
import re
import stat
import subprocess
import sys
import time
from collections import deque
from collections.abc import Awaitable, Callable, Coroutine, Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from nova.core.audit import AuditLog
from nova.core.errors import NovaError
from nova.platform.jobobject import JobObject, JobObjectError, resume_process
from nova.platform.resources import ResourceGovernor

logger = logging.getLogger(__name__)

_NAME = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_OPTION = re.compile(r"^--?[A-Za-z][A-Za-z0-9-]{0,63}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_URL = re.compile(r"(?i)[a-z][a-z0-9+.-]*://")
# Options that make a worker download something (llama.cpp's Hugging Face and URL loaders).
_BANNED_PREFIXES = ("-hf", "--hf")
_BANNED_OPTIONS = frozenset({"--model-url", "-mu", "--url", "--docker-repo", "-dr"})
_MAX_VALUE_CHARS = 4096
_HASH_CHUNK = 1024 * 1024
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# Windows process creation flags
_CREATE_SUSPENDED = 0x00000004
_BELOW_NORMAL_PRIORITY_CLASS = 0x00004000
_CREATE_NO_WINDOW = 0x08000000
# Environment variables a worker may inherit; everything else (proxies included) is left out.
_KEEP_ENV = ("SYSTEMROOT", "SystemRoot", "WINDIR", "TEMP", "TMP", "LANG", "LC_ALL")

POLL_INTERVAL_S = 0.5
STOP_TIMEOUT_S = 5.0


class WorkerError(NovaError):
    """A worker could not be started, or its command line was refused."""


class CommandRefusedError(WorkerError):
    """A command-line option or value is not allowed (plan item S20)."""


# ---------------------------------------------------------------------------- commands


@dataclass(frozen=True, slots=True)
class Command:
    """A validated command line: options and their values, nothing else."""

    options: tuple[tuple[str, str | None], ...]

    def arguments(self) -> list[str]:
        args: list[str] = []
        for option, value in self.options:
            args.append(option)
            if value is not None:
                args.append(value)
        return args

    def describe(self) -> str:
        """The option names only: values (an API key, a path) are never shown."""
        return " ".join(option for option, _ in self.options) or "(no options)"


def _refuse_value(value: str) -> str | None:
    if len(value) > _MAX_VALUE_CHARS:
        return "a value is too long"
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        return "a value contains a control character"
    if _URL.search(value):
        return "a value is a URL; workers never fetch anything"
    if value.startswith(("\\\\", "//")):
        return "a value is a network (UNC) path"
    if value.startswith("@"):
        return "response files are not allowed"
    return None


def build_command(allowed: Iterable[str], options: Sequence[tuple[str, str | None]]) -> Command:
    """Validate a worker's command line against its allow-list. Raises
    :class:`CommandRefusedError` naming the option, never the value."""
    permitted = frozenset(allowed)
    for option, value in options:
        if not _OPTION.match(option):
            raise CommandRefusedError(
                "A worker option is malformed", detail=f"option {option[:20]!r}"
            )
        lowered = option.lower()
        if lowered.startswith(_BANNED_PREFIXES) or lowered in _BANNED_OPTIONS:
            raise CommandRefusedError(
                "Workers are never started with download options",
                detail=f"option {option}",
            )
        if option not in permitted:
            raise CommandRefusedError(
                "A worker option is not on its allow-list", detail=f"option {option}"
            )
        if value is not None:
            problem = _refuse_value(value)
            if problem is not None:
                raise CommandRefusedError(f"Worker option refused: {problem}", detail=option)
    return Command(tuple(options))


# ---------------------------------------------------------------------------- pinned files


@dataclass(frozen=True, slots=True)
class PinnedFile:
    path: Path
    sha256: str

    def __post_init__(self) -> None:
        if not self.path.is_absolute():
            raise ValueError("a pinned file needs an absolute path")
        if not _SHA256.match(self.sha256):
            raise ValueError("a pinned SHA-256 is 64 lowercase hex digits")


def is_link_or_reparse_point(path: Path) -> bool:
    """True for a symlink, a junction or any other reparse point (checked with lstat)."""
    try:
        info = path.lstat()
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode):
        return True
    attributes = getattr(info, "st_file_attributes", 0)
    return bool(attributes & _FILE_ATTRIBUTE_REPARSE_POINT)


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def verify_pinned(files: Iterable[PinnedFile]) -> None:
    """Every file must be a regular file (not a link) with the pinned SHA-256."""
    for pinned in files:
        name = pinned.path.name
        if is_link_or_reparse_point(pinned.path):
            raise WorkerError(
                "A worker file is a link; NOVA runs only the real, pinned file",
                detail=name,
            )
        try:
            if not stat.S_ISREG(pinned.path.lstat().st_mode):
                raise WorkerError("A worker file is not a regular file", detail=name)
            actual = file_sha256(pinned.path)
        except OSError as exc:
            raise WorkerError("A worker file is missing or unreadable", detail=name) from exc
        if not hmac.compare_digest(actual, pinned.sha256):
            raise WorkerError(
                "A worker file has changed (its SHA-256 does not match); it was not started",
                detail=name,
            )


# ---------------------------------------------------------------------------- workers

Heartbeat = Callable[[], Awaitable[bool]]


@dataclass(frozen=True, slots=True)
class WorkerSpec:
    name: str
    executable: PinnedFile
    command: Command
    support_files: tuple[PinnedFile, ...] = ()
    memory_limit_mb: int | None = None
    cpu_rate_percent: int | None = None
    restart_limit: int = 2
    restart_window_s: float = 300.0
    heartbeat: Heartbeat | None = None
    heartbeat_interval_s: float = 5.0
    heartbeat_failures: int = 3

    def __post_init__(self) -> None:
        if not _NAME.match(self.name):
            raise ValueError(f"invalid worker name {self.name[:40]!r}")
        if self.restart_limit < 0 or self.heartbeat_failures < 1:
            raise ValueError("invalid restart or heartbeat setting")

    @property
    def pinned(self) -> tuple[PinnedFile, ...]:
        return (self.executable, *self.support_files)


class WorkerState(StrEnum):
    STARTING = "starting"
    RUNNING = "running"
    STOPPED = "stopped"  # stopped by NOVA
    FAILED = "failed"  # crashed too often, or could not start
    BLOCKED = "blocked"  # stopped for a network violation; needs the user (ADR-0011 L3)


@dataclass(frozen=True, slots=True)
class WorkerStatus:
    name: str
    state: WorkerState
    pid: int | None
    restarts: int
    reason: str
    job: str


class Spawner(Protocol):
    def spawn(
        self, coro: Coroutine[Any, Any, None], *, owner: str, name: str
    ) -> asyncio.Task[None]: ...


class ProcessHandle(Protocol):
    """What the supervisor needs of a started process (``subprocess.Popen``)."""

    @property
    def pid(self) -> int: ...

    def poll(self) -> int | None: ...

    def terminate(self) -> None: ...

    def kill(self) -> None: ...


@dataclass(slots=True)
class _Worker:
    spec: WorkerSpec
    state: WorkerState = WorkerState.STARTING
    process: ProcessHandle | None = None
    job: JobObject | None = None
    job_text: str = ""
    reason: str = ""
    restarts: int = 0
    crashes: deque[float] = field(default_factory=lambda: deque[float]())
    watcher: asyncio.Task[None] | None = None
    stopping: bool = False


StatusListener = Callable[[WorkerStatus], None]


class ProcessSupervisor:
    """Starts, watches and stops workers. Lives on the kernel's event loop."""

    def __init__(
        self,
        spawner: Spawner,
        *,
        audit: AuditLog | None = None,
        governor: ResourceGovernor | None = None,
        poll_interval_s: float = POLL_INTERVAL_S,
        restart_backoff_s: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._spawner = spawner
        self._audit = audit
        self._governor = governor
        self._poll = poll_interval_s
        self._backoff = restart_backoff_s
        self._clock = clock
        self._workers: dict[str, _Worker] = {}
        self._listeners: list[StatusListener] = []

    # ------------------------------------------------------------------ queries

    def add_listener(self, listener: StatusListener) -> None:
        self._listeners.append(listener)

    def status(self, name: str) -> WorkerStatus | None:
        worker = self._workers.get(name)
        return None if worker is None else self._status(worker)

    def statuses(self) -> list[WorkerStatus]:
        return [self._status(w) for w in self._workers.values()]

    def running_pids(self) -> dict[str, int]:
        return {
            name: w.process.pid
            for name, w in self._workers.items()
            if w.process is not None and w.state is WorkerState.RUNNING
        }

    def _status(self, worker: _Worker) -> WorkerStatus:
        pid = worker.process.pid if worker.process is not None else None
        return WorkerStatus(
            worker.spec.name, worker.state, pid, worker.restarts, worker.reason, worker.job_text
        )

    # ------------------------------------------------------------------ start

    async def start(self, spec: WorkerSpec) -> WorkerStatus:
        """Verify the pinned files and start the worker. Raises :class:`WorkerError`."""
        current = self._workers.get(spec.name)
        if current is not None and current.state in (WorkerState.STARTING, WorkerState.RUNNING):
            raise WorkerError("This worker is already running", detail=spec.name)
        if current is not None and current.state is WorkerState.BLOCKED:
            raise WorkerError(
                "This worker was stopped for a network connection; NOVA will not start it "
                "again until you allow it",
                detail=spec.name,
            )
        worker = _Worker(spec)
        self._workers[spec.name] = worker
        try:
            await self._launch(worker)
        except WorkerError as exc:
            worker.state, worker.reason = WorkerState.FAILED, exc.message
            self._notify(worker)
            raise
        except OSError as exc:
            worker.state, worker.reason = WorkerState.FAILED, "the worker could not be started"
            self._record("worker.failed", spec.name, "start_failed")
            self._notify(worker)
            raise WorkerError(worker.reason, detail=type(exc).__name__) from exc
        worker.watcher = self._spawner.spawn(
            self._watch(worker), owner="processes", name=f"watch-{spec.name}"
        )
        return self._status(worker)

    async def _launch(self, worker: _Worker) -> None:
        spec = worker.spec
        worker.state = WorkerState.STARTING
        self._notify(worker)
        try:
            await asyncio.to_thread(verify_pinned, spec.pinned)
        except WorkerError as exc:
            self._record("worker.refused", spec.name, "hash_or_file")
            logger.error("Worker %s not started: %s", spec.name, exc)
            raise
        process, job, job_text = await asyncio.to_thread(_launch_process, spec)
        worker.process, worker.job, worker.job_text = process, job, job_text
        worker.state, worker.reason = WorkerState.RUNNING, ""
        logger.info(
            "Worker %s started (pid %d; %s; options: %s)",
            spec.name,
            process.pid,
            job_text,
            spec.command.describe(),
        )
        self._record("worker.start", spec.name, "started")
        if self._governor is not None:
            with contextlib.suppress(RuntimeError):  # a governor not bound to the kernel
                self._governor.worker_started(process.pid)
        self._notify(worker)

    # ------------------------------------------------------------------ watching

    async def _watch(self, worker: _Worker) -> None:
        spec = worker.spec
        next_beat = self._clock() + spec.heartbeat_interval_s
        missed = 0
        while not worker.stopping:
            await asyncio.sleep(self._poll)
            process = worker.process
            if process is None or worker.stopping:
                return
            code = process.poll()
            failure: str | None = None
            if code is not None:
                failure = f"exited unexpectedly (code {code})"
            elif spec.heartbeat is not None and self._clock() >= next_beat:
                next_beat = self._clock() + spec.heartbeat_interval_s
                try:
                    alive = await spec.heartbeat()
                except Exception:
                    alive = False
                missed = 0 if alive else missed + 1
                if missed >= spec.heartbeat_failures:
                    failure = f"stopped answering ({missed} missed heartbeats)"
            if failure is None or worker.stopping:
                continue
            missed = 0
            self._end_process(worker)
            self._record("worker.exit", spec.name, "crashed")
            logger.warning("Worker %s %s", spec.name, failure)
            if not await self._maybe_restart(worker, failure):
                return

    async def _maybe_restart(self, worker: _Worker, failure: str) -> bool:
        spec = worker.spec
        now = self._clock()
        worker.crashes.append(now)
        while worker.crashes and now - worker.crashes[0] > spec.restart_window_s:
            worker.crashes.popleft()
        if len(worker.crashes) > spec.restart_limit:
            worker.state = WorkerState.FAILED
            worker.reason = f"{failure}; stopped after {len(worker.crashes)} crashes"
            self._record("worker.failed", spec.name, "restart_budget_spent")
            logger.error("Worker %s failed: %s", spec.name, worker.reason)
            self._notify(worker)
            return False
        delay = self._backoff * (2 ** (len(worker.crashes) - 1))
        worker.state, worker.reason = WorkerState.STARTING, f"{failure}; restarting"
        self._notify(worker)
        await asyncio.sleep(delay)
        if worker.stopping:
            return False
        try:
            await self._launch(worker)
        except (WorkerError, OSError, JobObjectError) as exc:
            worker.state = WorkerState.FAILED
            worker.reason = f"{failure}; restart failed: {_message(exc)}"
            self._record("worker.failed", spec.name, "restart_failed")
            self._notify(worker)
            return False
        worker.restarts += 1
        self._record("worker.restart", spec.name, "restarted")
        return True

    # ------------------------------------------------------------------ stopping

    async def stop(self, name: str, *, timeout_s: float = STOP_TIMEOUT_S) -> None:
        """Stop one worker: ask it to end, wait up to ``timeout_s``, then kill it."""
        worker = self._workers.get(name)
        if worker is None:
            return
        worker.stopping = True
        watcher, worker.watcher = worker.watcher, None
        if watcher is not None:
            watcher.cancel()
        process = worker.process
        if process is not None and process.poll() is None:
            with contextlib.suppress(OSError):
                process.terminate()
            deadline = self._clock() + max(0.0, timeout_s)
            while process.poll() is None and self._clock() < deadline:
                await asyncio.sleep(0.05)
        killed = self._end_process(worker)
        if worker.state is not WorkerState.BLOCKED:
            worker.state, worker.reason = WorkerState.STOPPED, ""
        self._record("worker.stop", name, "killed" if killed else "stopped")
        self._notify(worker)

    async def stop_all(self, *, timeout_s: float = STOP_TIMEOUT_S) -> None:
        """Stop every worker in parallel, all within one deadline (NOVA's shutdown)."""
        await asyncio.gather(*(self.stop(n, timeout_s=timeout_s) for n in list(self._workers)))

    def kill(self, name: str, reason: str, *, block: bool) -> None:
        """End a worker at once (the network monitor, ADR-0011 L3). With ``block``, it is
        not restarted until the user allows it (:meth:`unblock`)."""
        worker = self._workers.get(name)
        if worker is None:
            return
        worker.stopping = True
        watcher, worker.watcher = worker.watcher, None
        if watcher is not None:
            watcher.cancel()
        self._end_process(worker)
        worker.state = WorkerState.BLOCKED if block else WorkerState.FAILED
        worker.reason = reason
        self._notify(worker)

    def unblock(self, name: str) -> None:
        """The user allowed a blocked worker to be started again."""
        worker = self._workers.get(name)
        if worker is not None and worker.state is WorkerState.BLOCKED:
            worker.state, worker.reason = WorkerState.STOPPED, ""
            self._record("worker.unblock", name, "allowed")
            self._notify(worker)

    def _end_process(self, worker: _Worker) -> bool:
        """Kill what is left and close the job. True if the process had to be killed."""
        process, job = worker.process, worker.job
        worker.process, worker.job = None, None
        killed = False
        if process is not None:
            if process.poll() is None:
                killed = True
                with contextlib.suppress(OSError):
                    process.kill()
            if self._governor is not None:
                self._governor.worker_stopped(process.pid)
        if job is not None:
            job.close()  # KILL_ON_JOB_CLOSE ends anything still in the job
        return killed

    # ------------------------------------------------------------------ helpers

    def _record(self, action: str, name: str, outcome: str) -> None:
        if self._audit is None:
            return
        try:
            self._audit.record(
                actor="system", action=action, target=name, decision="n-a", outcome=outcome
            )
        except NovaError as exc:
            logger.error("Audit entry for %s %s was not written: %s", action, name, exc.message)

    def _notify(self, worker: _Worker) -> None:
        status = self._status(worker)
        for listener in list(self._listeners):
            try:
                listener(status)
            except Exception:
                logger.exception("A worker status listener failed")


def _message(exc: BaseException) -> str:
    return exc.message if isinstance(exc, NovaError) else type(exc).__name__


def worker_environment(environ: dict[str, str] | None = None) -> dict[str, str]:
    """The few variables a worker inherits. Proxies, NOVA settings and anything else
    are left out."""
    source = os.environ if environ is None else environ
    return {name: source[name] for name in _KEEP_ENV if name in source}


def _launch_process(spec: WorkerSpec) -> tuple[ProcessHandle, JobObject | None, str]:
    """Start the worker (blocking; runs in a thread). Windows: suspended, into a Job
    Object, then resumed. Elsewhere: no Job Object (developer machines and Linux CI)."""
    executable = str(spec.executable.path)
    argv = [executable, *spec.command.arguments()]
    env = worker_environment()
    cwd = str(spec.executable.path.parent)
    if sys.platform == "win32":
        startup = subprocess.STARTUPINFO()
        startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startup.wShowWindow = 0  # SW_HIDE
        process = subprocess.Popen(  # noqa: S603 - pinned executable, validated arguments
            argv,
            executable=executable,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            shell=False,
            startupinfo=startup,
            creationflags=_CREATE_SUSPENDED | _CREATE_NO_WINDOW | _BELOW_NORMAL_PRIORITY_CLASS,
        )
        job: JobObject | None = None
        try:
            job = JobObject(
                memory_limit_mb=spec.memory_limit_mb, cpu_rate_percent=spec.cpu_rate_percent
            )
            job.assign(process.pid)
            resume_process(process.pid)
        except (JobObjectError, OSError) as exc:
            process.kill()
            if job is not None:
                job.close()
            raise WorkerError(
                "The worker could not be placed in a Job Object; it was not started",
                detail=_message(exc),
            ) from exc
        parts = ["Job Object: kill on close"]
        if spec.memory_limit_mb is not None:
            parts.append(f"memory limit {spec.memory_limit_mb} MB")
        if spec.cpu_rate_percent is not None:
            parts.append(
                f"CPU cap {spec.cpu_rate_percent} %"
                if job.cpu_rate_applied
                else "CPU cap not supported here"
            )
        return process, job, ", ".join(parts)
    process = subprocess.Popen(  # noqa: S603 - pinned executable, validated arguments
        argv,
        executable=executable,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        shell=False,
        start_new_session=True,
    )
    with contextlib.suppress(OSError, AttributeError):
        os.setpriority(os.PRIO_PROCESS, process.pid, 10)
    return process, None, "no Job Object (Windows only): limits not enforced"


# ---------------------------------------------------------------------------- system tools


def powershell_path() -> Path:
    """Windows PowerShell 5.1, from the Windows folder (never from PATH)."""
    root = os.environ.get("SYSTEMROOT") or r"C:\Windows"  # Windows: case-insensitive
    return Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def encoded_powershell_arguments(script: str) -> list[str]:
    """Arguments that run ``script`` without a profile, without prompts and without a
    script file (``-EncodedCommand``: UTF-16LE, base64)."""
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return [
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-EncodedCommand",
        encoded,
    ]


# Without this, Windows PowerShell writes redirected output in the console's code page, and
# a path with non-ASCII letters (a user name, for example) would be garbled.
_UTF8_OUTPUT = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "


def run_powershell(script: str, *, timeout_s: float = 60.0) -> str:
    """Run a NOVA-written PowerShell script (not elevated) and return what it printed.

    Used to read the Windows Firewall state (ADR-0011 L4). The tool is Windows' own
    PowerShell, found by absolute path; it is not hash-pinned because Windows updates it.
    """
    if sys.platform != "win32":
        raise WorkerError("PowerShell is used only on Windows")
    tool = powershell_path()
    startup = subprocess.STARTUPINFO()
    startup.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    startup.wShowWindow = 0  # SW_HIDE
    try:
        process = subprocess.Popen(  # noqa: S603 - Windows' PowerShell, NOVA's own script
            [str(tool), *encoded_powershell_arguments(_UTF8_OUTPUT + script)],
            executable=str(tool),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            close_fds=True,
            shell=False,
            startupinfo=startup,
            creationflags=_CREATE_NO_WINDOW,
        )
    except OSError as exc:
        raise WorkerError("PowerShell could not be started", detail=type(exc).__name__) from exc
    try:
        out, err = process.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        process.kill()
        process.communicate()
        raise WorkerError("PowerShell did not finish in time") from exc
    if process.returncode != 0:
        raise WorkerError("A PowerShell command failed", detail=powershell_error_text(err)[:200])
    return out.decode("utf-8", "replace")


_CLIXML_ERROR = re.compile(r'<S S="Error">(.*?)</S>', re.DOTALL)
_CLIXML_ESCAPE = re.compile(r"_x([0-9A-Fa-f]{4})_")


def powershell_error_text(stderr: bytes) -> str:
    """The first error line PowerShell wrote. A non-interactive PowerShell writes its
    error stream as CLIXML (a first line ``#< CLIXML``), so the error text is taken from
    its ``Error`` strings."""
    text = stderr.decode("utf-8", "replace").strip()
    if text.startswith("#< CLIXML"):
        parts = _CLIXML_ERROR.findall(text)
        text = "".join(parts)
        text = _CLIXML_ESCAPE.sub(lambda m: chr(int(m.group(1), 16)), text)
        for entity, char in (("&lt;", "<"), ("&gt;", ">"), ("&quot;", '"'), ("&amp;", "&")):
            text = text.replace(entity, char)
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[0] if lines else ""
