"""Application bootstrap.

Startup order: paths -> early logging -> config -> full logging -> storage -> secret store
-> connectivity -> kernel (M3: modules, events, tasks) -> desktop UI (M4, ``--gui``).

Every step except the data folder can fail without stopping NOVA: the service runs in a
clearly reported degraded mode instead. An unusable data folder is fatal (exit code 2).

Commands: ``nova`` (start, check, stop), ``nova --diagnose`` (report), ``nova --run``
(run headless until Ctrl+C), ``nova --gui`` (desktop window), and for the cloud AI
services (M6): ``--set-key``, ``--remove-key``, ``--test-provider`` and ``--ask``.

Forced exit (``os._exit``) is used in exactly one case, after a ``--run`` shutdown: the
kernel's shutdown deadline has passed AND a worker thread is confirmed still alive (Python
would otherwise wait for it forever at exit). Before exiting, storage is closed and the
logs are flushed and closed. See ADR-0004.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import getpass
import logging
import os
import platform
import signal
import sys
import threading
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn, TextIO

from nova import __version__
from nova.ai.chat import ChatEngine
from nova.ai.errors import AIError, ContentRejectedError, ReplyInterruptedError
from nova.ai.providers import (
    ProviderChoice,
    build_providers,
    key_name,
    known_provider_ids,
    preset,
    privacy_notes,
)
from nova.ai.providers.chat_completions import RevealableKey
from nova.ai.service import AIService, create_ai_service
from nova.core.audit import AuditLog, AuditState, ChainMode
from nova.core.config import AIProviderOptions, LoadedConfig, NovaSettings, load_config
from nova.core.connectivity import ConnectivityMonitor, Probe, tcp_probe
from nova.core.consent import PermissionBroker
from nova.core.errors import DataPathError, NovaError, StorageError
from nova.core.health import HealthReport, ServiceState
from nova.core.kernel import Kernel, ShutdownSummary
from nova.core.logs import (
    LoggingStatus,
    configure_logging,
    install_crash_hooks,
    setup_early_logging,
    shutdown_logging,
)
from nova.core.module import Module, ModuleState
from nova.core.paths import NovaPaths
from nova.core.redaction import REDACTOR
from nova.core.secret_store import SecretIndex, SecretStore, open_secret_store
from nova.core.storage import Storage
from nova.local_cli import BenchOptions, benchmark_local, benchmark_report, download_model
from nova.modules.builtin import BUILTIN_MODULES
from nova.platform.models import load_catalogue
from nova.platform.netguard import standard_status
from nova.platform.resources import PsutilSampler, ResourceGovernor, ResourceStatus
from nova.runtime.chat_runtime import ChatRuntime, ProviderPlan, ProviderSettings
from nova.runtime.kernel_thread import KernelThread
from nova.runtime.loop import LOOP_CLOSE_TIMEOUT_S as LOOP_CLOSE_TIMEOUT_S  # re-export
from nova.runtime.loop import run_event_loop as run_event_loop  # re-export (M3 API)
from nova.runtime.ui_backend import CoreUiBackend
from nova.ui.contracts import Backend, UiUnavailableError

APP_NAME = "NOVA 2.0"
EXIT_OK = 0
EXIT_DEGRADED = 1
EXIT_FATAL = 2
EXIT_GUI_UNAVAILABLE = 3
EXIT_INTERRUPTED = 130
READY_LINE = "NOVA is running. Press Ctrl+C to stop."
FORCED_EXIT_STORAGE_TIMEOUT_S = 2.0
# After a second Ctrl+C the process ends within this time no matter what (see
# _arm_exit_watchdog): orderly cleanup normally finishes far sooner.
INTERRUPT_EXIT_TIMEOUT_S = 5.0

logger = logging.getLogger("nova.app")

SecretStoreFactory = Callable[..., SecretStore]


@dataclass
class CoreServices:
    paths: NovaPaths
    config: LoadedConfig
    logging: LoggingStatus
    storage: Storage
    secrets: SecretStore
    connectivity: ConnectivityMonitor
    health: HealthReport
    ai: AIService
    audit: AuditLog
    consent: PermissionBroker
    resources: ResourceGovernor

    def close(self) -> None:
        try:
            self.storage.close()
        finally:
            shutdown_logging()


def _first(items: Sequence[str]) -> str:
    return items[0] + (f" (+{len(items) - 1} more)" if len(items) > 1 else "")


def start_core_services(
    *,
    environ: Mapping[str, str] | None = None,
    console_stream: TextIO | None = None,
    secret_store_factory: SecretStoreFactory = open_secret_store,
    probe: Probe = tcp_probe,
) -> CoreServices:
    """Start all M2 core services. Raises DataPathError only if the data folder is unusable."""
    paths = NovaPaths.resolve(environ)
    paths.ensure_home()  # fatal on failure
    setup_early_logging(console_stream)
    health = HealthReport()

    # -- configuration
    loaded = load_config(paths.config_file, environ)
    if loaded.ok:
        health.set("config", ServiceState.OK, " + ".join(loaded.sources), loaded.warnings)
    else:
        health.set(
            "config",
            ServiceState.DEGRADED,
            f"{_first(loaded.errors)}; built-in defaults used for that part",
            loaded.warnings,
        )
    settings = loaded.settings

    # -- logging
    log_status = configure_logging(settings.logging, paths.log_file, console_stream=console_stream)
    install_crash_hooks()  # every entry point (CLI now, GUI in M4) gets redacted crash logs
    if log_status.file_logging:
        health.set("logging", ServiceState.OK, f"log file {log_status.log_file}")
    else:
        health.set("logging", ServiceState.DEGRADED, f"{log_status.error}; console only")
    logger.info("%s %s starting (home: %s)", APP_NAME, __version__, paths.home)
    for warning in loaded.warnings:
        logger.warning("Config: %s", warning)
    for error in loaded.errors:
        logger.error("Config: %s", error)

    # -- storage
    try:
        storage = Storage.open(
            paths.database,
            backups_dir=paths.backups_dir,
            backup_before_migration=settings.storage.backup_before_migration,
            backups_to_keep=settings.storage.backups_to_keep,
        )
    except StorageError as exc:
        storage = Storage.in_memory()
        health.set(
            "storage",
            ServiceState.DEGRADED,
            f"{exc}; using a temporary in-memory database: settings will NOT be saved",
        )
    else:
        if storage.recovered_from is not None:
            health.set(
                "storage",
                ServiceState.DEGRADED,
                f"the database was damaged; it was kept as {storage.recovered_from.name} "
                "and a fresh database was created",
            )
        else:
            health.set(
                "storage",
                ServiceState.OK,
                f"{paths.database} (schema v{storage.schema_version})",
            )

    _tidy_chat_history(storage, settings.history.keep_days)

    # -- secret store
    index: SecretIndex = storage
    secrets = secret_store_factory(index=index)
    if secrets.available:
        health.set("secrets", ServiceState.OK, f"secure backend {secrets.backend_name}")
    else:
        health.set(
            "secrets",
            ServiceState.DEGRADED,
            f"{secrets.unavailable_reason}; API keys cannot be saved or used (nothing is "
            "stored insecurely)",
        )

    # -- activity log and permission broker (M8, ADR-0010)
    audit, consent = _start_permissions(storage, secrets, settings.audit.keep_days, health)

    # -- resource governor (M8.3): reads nothing until a local AI worker runs
    resources = ResourceGovernor(settings.resources, PsutilSampler())
    set_resource_health(health, resources.status())
    resources.add_listener(lambda status: set_resource_health(health, status))

    # -- connectivity
    try:
        monitor = ConnectivityMonitor.from_settings(settings.connectivity, probe=probe)
    except Exception as exc:  # defensive: settings are already validated
        monitor = ConnectivityMonitor()
        health.set("connectivity", ServiceState.DEGRADED, f"monitor unavailable ({exc})")
    else:
        health.set("connectivity", ServiceState.OK, monitor.describe())

    # -- AI layer: only the providers listed in [ai] providers; none by default
    ai = _start_ai(settings, storage, monitor, secrets)
    health.set("ai", *ai.health())

    for problem in health.problems:
        logger.warning("Service %s is %s: %s", problem.name, problem.state.value, problem.reason)
    return CoreServices(
        paths, loaded, log_status, storage, secrets, monitor, health, ai, audit, consent, resources
    )


def _start_permissions(
    storage: Storage, secrets: SecretStore, keep_days: int, health: HealthReport
) -> tuple[AuditLog, PermissionBroker]:
    """Open the activity log, apply retention, verify it, and start the broker.

    Start-up writes nothing to Credential Manager unless retention deletes old entries
    (which is itself recorded). With no window attached yet, every request is denied.
    """
    audit = AuditLog(storage, secrets)
    try:
        removed = audit.prune(keep_days)
        if removed:
            logger.info("Deleted %d activity log entries older than %d days", removed, keep_days)
    except NovaError as exc:
        logger.warning("Activity log retention skipped: %s", exc.message)
    consent = PermissionBroker(storage, secrets, audit)
    state = consent.check_audit_chain()
    set_permission_health(health, audit, consent, state)
    return audit, consent


def set_permission_health(
    health: HealthReport, audit: AuditLog, consent: PermissionBroker, state: AuditState
) -> None:
    summary = audit.check_chain().summary()
    if state is AuditState.TAMPERED:
        health.set("audit", ServiceState.FAILED, summary + "; saved permissions suspended")
    elif state is AuditState.UNVERIFIABLE:
        health.set("audit", ServiceState.DEGRADED, summary)
    elif audit.mode is ChainMode.UNKEYED:
        health.set(
            "audit",
            ServiceState.DEGRADED,
            f"{summary}; unkeyed: without Credential Manager, deliberate edits cannot be detected",
        )
    else:
        health.set("audit", ServiceState.OK, f"{summary} (keyed)")
    status = consent.status()
    degraded = not status.persistent_available or not status.epoch_ok or status.suspended
    health.set(
        "permissions",
        ServiceState.DEGRADED if degraded else ServiceState.OK,
        status.summary() + "; everything is denied until you approve it in NOVA's window",
    )


def set_resource_health(health: HealthReport, status: ResourceStatus) -> None:
    """The status panel's Resources row: DEGRADED (with the reason) under pressure."""
    health.set(
        "resources",
        ServiceState.DEGRADED if status.pressure else ServiceState.OK,
        status.summary(),
    )


def _local_ai_lines() -> list[str]:
    """Workers, network mode and catalogue (M8.4). No worker runs before M8.5, so the
    mode is Standard; its limits are stated, never hidden."""
    try:
        entries = len(load_catalogue())
        catalogue = f"{entries} reviewed files" if entries else "empty (files arrive in M8.5)"
    except NovaError as exc:
        catalogue = f"INVALID - {exc.message}"
    status = standard_status()
    lines = [
        "",
        "Local AI workers (M8.4, ADR-0011)",
        "  workers        none running (none started by default)",
        f"  network mode   {status.summary()}",
    ]
    lines += [f"  limit          {limit}" for limit in status.limits]
    lines.append(f"  catalogue      {catalogue}; downloads only after your approval")
    return lines


def _tidy_chat_history(storage: Storage, keep_days: int) -> None:
    """Start-up housekeeping: replies cut off when NOVA last stopped are marked so, and
    with ``[history] keep_days`` set, old conversations are deleted."""
    try:
        recovered = storage.recover_unfinished_messages()
        if recovered:
            logger.info("Marked %d unfinished chat replies as interrupted", recovered)
        if keep_days > 0:
            cutoff = (datetime.now(UTC) - timedelta(days=keep_days)).isoformat(timespec="seconds")
            removed = storage.prune_conversations(cutoff)
            if removed:
                logger.info("Deleted %d conversations older than %d days", removed, keep_days)
    except StorageError as exc:
        logger.warning("Chat history housekeeping failed: %s", exc)


def _on_off(value: bool) -> str:
    return "on" if value else "off"


def provider_choices(settings: NovaSettings, storage: Storage) -> ProviderPlan:
    """The AI services in effect: the order saved on the Providers page, else
    ``[ai] providers`` in config.toml."""
    return ProviderSettings(settings, storage).load()


def api_key_lookup(secrets: SecretStore) -> Callable[[str], RevealableKey | None]:
    """Reads API keys from Windows Credential Manager only, at the moment of use."""

    def lookup(name: str) -> RevealableKey | None:
        if not secrets.available:
            return None
        try:
            return secrets.get(name)
        except NovaError as exc:
            logger.warning("Could not read the saved key '%s' (%s)", name, type(exc).__name__)
            return None

    return lookup


def _start_ai(
    settings: NovaSettings, storage: Storage, monitor: ConnectivityMonitor, secrets: SecretStore
) -> AIService:
    def status() -> list[tuple[str, str]]:
        return [
            ("Connectivity", monitor.describe()),
            ("Database", "in memory (not saved)" if storage.is_in_memory else "saved on this PC"),
        ]

    def shown_settings() -> list[tuple[str, str]]:
        return [
            ("Local only (no cloud AI)", _on_off(settings.privacy.local_only)),
            (
                "AI providers",
                ", ".join(c.provider_id for c in provider_choices(settings, storage).choices)
                or "none",
            ),
            ("Connectivity checks", monitor.describe()),
            ("Reduce motion", settings.ui.reduce_motion),
            ("Tray icon", _on_off(settings.ui.tray_icon)),
        ]

    plan = provider_choices(settings, storage)
    built = build_providers(
        plan.choices,
        api_key_lookup(secrets),
        connect_timeout_s=settings.ai.connect_timeout_s,
        read_timeout_s=settings.ai.read_timeout_s,
    )
    problems = (*plan.problems, *built.problems)
    for problem in problems:
        logger.warning("AI settings: %s", problem)
    ai = create_ai_service(
        providers=built.providers,
        allowances=built.allowances,
        local_only=settings.privacy.local_only,
        connectivity=monitor,
        store=storage,
        status=status,
        settings=shown_settings,
        problems=problems,
    )
    removed = ai.prune_usage()
    if removed:
        logger.info("Deleted %d old AI request counts", removed)
    return ai


def refresh_ai_health(services: CoreServices) -> None:
    """Update the "ai" health entry (provider states change while NOVA runs)."""
    services.health.set("ai", *services.ai.health())


def check_connectivity_once(services: CoreServices) -> None:
    """One probe for CLI use. Without targets this does nothing and sends nothing."""
    monitor = services.connectivity
    if monitor.active:
        run_event_loop(monitor.check_now)
    services.health.set(
        "connectivity",
        services.health.services["connectivity"].state,
        monitor.describe(),
    )
    refresh_ai_health(services)


def create_kernel(services: CoreServices, modules: Sequence[type[Module]]) -> Kernel:
    kernel = Kernel(
        settings=services.config.settings,
        storage=services.storage,
        connectivity=services.connectivity,
        health=services.health,
        modules=modules,
    )
    services.resources.bind(kernel.supervisor)  # runs its sampling task, if a worker starts
    return kernel


def boot_check(services: CoreServices, modules: Sequence[type[Module]] = BUILTIN_MODULES) -> Kernel:
    """Start the kernel with every module, then stop it again (``nova``, ``--diagnose``)."""
    kernel = create_kernel(services, modules)

    async def cycle() -> ShutdownSummary:
        await kernel.start()
        return await kernel.stop("start-up check")

    run_event_loop(cycle)
    return kernel


# ---------------------------------------------------------------------- output


def render_summary(services: CoreServices) -> str:
    lines = [f"{APP_NAME} {__version__} - core services and kernel (M3).", "Core services:"]
    for svc in services.health.services.values():
        lines.append(f"  [{svc.state.value:<8}] {svc.name}: {svc.reason}")
    overall = services.health.overall
    if overall is ServiceState.OK:
        lines.append("All core services OK.")
    else:
        lines.append(f"Running in {overall.value} mode; see the items above.")
    lines.append("Use 'nova --gui' to open the desktop window, or 'nova --run' to run headless.")
    return REDACTOR.redact("\n".join(lines))


def render_kernel(kernel: Kernel) -> list[str]:
    diag = kernel.diagnostics()
    summary = kernel.summary
    sup = diag.supervisor
    lines = ["", "Kernel"]
    if summary is None:
        lines.append(f"  state          {'running' if diag.running else 'not started'}")
    else:
        lines.append(
            f"  start-up check {'OK' if summary.clean else 'PROBLEMS'} "
            f"(started and stopped in {summary.duration_s:.2f}s)"
        )
        lines += [f"    {line.strip()}" for line in summary.lines()[1:]]
    lines += [
        f"  worker threads {sup.max_workers}",
        f"  loop lag       max {sup.max_loop_lag_ms:.0f} ms, warnings {sup.loop_lag_warnings}",
        f"  task failures  {sup.task_failures}",
        "",
        "Modules",
    ]
    if not diag.modules:
        lines.append("  (none installed; built-in modules arrive in later milestones)")
    for m in diag.modules:
        state = m.state.value
        lines.append(f"  [{state:<8}] {m.name} {m.version}{': ' + m.reason if m.reason else ''}")
        lines.append(
            f"             enabled: {'yes' if m.enabled else 'no'} ({m.enabled_source}); "
            f"permissions: {m.permissions}"
            + (f"; requires: {', '.join(m.requires)}" if m.requires else "")
            + (f"; restarts: {m.restarts}" if m.restarts else "")
        )
    lines += [f"  warning        {w}" for w in diag.warnings]
    bus = diag.bus
    lines += [
        "",
        "Event bus",
        f"  published      {bus.published}",
        f"  delivered      {bus.delivered}",
        f"  dropped        {bus.dropped}",
        f"  handler errors {bus.handler_errors}",
    ]
    for sub in bus.subscriptions:
        if sub.dropped or sub.handler_errors:
            lines.append(
                f"  subscriber     {sub.owner} ({sub.pattern}): dropped {sub.dropped}, "
                f"errors {sub.handler_errors}, high-water {sub.high_water_mark}/{sub.queue_size}"
            )
    return lines


def render_diagnostics(services: CoreServices, kernel: Kernel | None = None) -> str:
    p = services.paths
    st = services.storage
    sec = services.secrets
    lines = [
        f"{APP_NAME} diagnostics",
        f"  version        {__version__}",
        f"  python         {platform.python_version()} ({sys.executable})",
        f"  os             {platform.platform()}",
        "",
        "Paths",
        f"  home           {p.home}",
        f"  config file    {p.config_file} ({'present' if p.config_file.is_file() else 'absent'})",
        f"  database       {p.database}",
        f"  log file       {p.log_file}",
        "",
        "Config",
        f"  sources        {' + '.join(services.config.sources)}",
    ]
    lines += [f"  warning        {w}" for w in services.config.warnings]
    lines += [f"  ERROR          {e}" for e in services.config.errors]
    lines += [
        "",
        "Storage",
        f"  location       {'IN MEMORY (not saved)' if st.is_in_memory else st.path}",
        f"  schema         v{st.schema_version}",
        f"  integrity      {st.integrity_check()}",
        "",
        "Secrets",
        f"  backend        {sec.backend_name}",
        f"  available      {'yes' if sec.available else 'NO - ' + sec.unavailable_reason}",
    ]
    try:
        names = st.list_secrets()
    except StorageError:
        names = []
    lines.append(
        f"  stored names   {', '.join(names) if names else '(none)'}  [values never shown]"
    )
    verification = services.audit.check_chain()
    consent_status = services.consent.status()
    lines += [
        "",
        "Permissions (ADR-0010)",
        f"  activity log   {verification.summary()}",
        f"  chain          {services.audit.mode.value}"
        + ("" if services.audit.mode.value == "keyed" else " (no Credential Manager)"),
        f"  grants         {consent_status.summary()}",
        "  limits         in-process checks stop mistakes, AI output and data from granting;",
        "                 they cannot stop malicious code running as your Windows user",
    ]
    res = services.resources
    res_settings = res.settings
    lines += [
        "",
        "Resources (M8.3)",
        f"  state          {res.status().summary()}",
        f"  limits         {res.llm_threads()} model threads; pressure below "
        f"{res_settings.min_free_ram_mb} MB free or at {res_settings.pressure_cpu_percent} % CPU",
        f"  queue          up to {res_settings.max_queued} waiting requests per slot",
    ]
    lines += _local_ai_lines()
    lines += [
        "",
        "Connectivity",
        f"  state          {services.connectivity.describe()}",
        "",
        "AI",
        f"  local only     {_on_off(services.config.settings.privacy.local_only)}",
    ]
    providers = services.ai.status()
    if not providers:
        lines.append("  providers      (none set up: built-in commands only)")
    for p in providers:
        state = p.state.value + (f" - {p.reason}" if p.reason else "")
        lines.append(f"  provider       {p.display_name} ({p.kind.value}): {state}")
    lines += [f"  PROBLEM        {problem}" for problem in services.ai.problems]
    notes = privacy_notes([p.provider_id for p in providers])
    lines += [f"  privacy        {pid}: {note}" for pid, note in notes.items()]
    lines.append(
        f"  commands       {', '.join('/' + c for c in services.ai.responder.command_names)}"
    )
    if kernel is not None:
        lines += render_kernel(kernel)
    lines += [
        "",
        "Service health",
    ]
    for svc in services.health.services.values():
        lines.append(f"  [{svc.state.value:<8}] {svc.name}: {svc.reason}")
        lines += [f"             note: {n}" for n in svc.notes]
    lines.append(f"Overall: {services.health.overall.value}")
    return REDACTOR.redact("\n".join(lines))


# ---------------------------------------------------------------------- CLI


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nova",
        description=f"{APP_NAME}: personal AI desktop assistant.",
    )
    parser.add_argument("--version", action="version", version=f"{APP_NAME} {__version__}")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--diagnose",
        action="store_true",
        help="check every core service and the kernel, print a report (secrets masked) and "
        "exit (exit code 0 = all OK, 1 = degraded)",
    )
    mode.add_argument(
        "--run",
        action="store_true",
        help="run NOVA headless until Ctrl+C (exit code 0 = clean shutdown, 1 = problems "
        "while stopping, 2 = data folder unusable, 130 = second Ctrl+C during shutdown)",
    )
    mode.add_argument(
        "--gui",
        action="store_true",
        help="open the desktop window; closing it stops NOVA (exit code 0 = clean shutdown, "
        "1 = problems while stopping, 2 = data folder unusable, 3 = the window could not "
        "be shown, 130 = second Ctrl+C during shutdown)",
    )
    ids = ", ".join(known_provider_ids())
    mode.add_argument(
        "--set-key",
        metavar="ID",
        help=f"save the API key of a cloud AI service ({ids}) in Windows Credential "
        "Manager; the key is typed hidden and never stored anywhere else",
    )
    mode.add_argument("--remove-key", metavar="ID", help="delete a saved API key")
    mode.add_argument(
        "--test-provider",
        metavar="ID",
        help="send one request to check that a saved key works (exit code 0 = it works)",
    )
    mode.add_argument(
        "--ask",
        metavar="TEXT",
        help="send one message and print the reply (exit code 0 = answered); "
        "commands such as /help are answered without AI",
    )
    mode.add_argument(
        "--download-model",
        metavar="ID",
        help="download one file from NOVA's reviewed catalogue for local AI, after you "
        "approve it by typing yes (never unattended)",
    )
    mode.add_argument(
        "--benchmark-local",
        metavar="MODEL_ID",
        help="one local AI benchmark run (only with NOVA_HOME set to a folder named "
        "bench-m8; see scripts/bench-m8.ps1)",
    )
    mode.add_argument(
        "--benchmark-report",
        metavar="FOLDER",
        help="write bench-m8-report.md from the benchmark records in FOLDER",
    )
    bench = parser.add_argument_group("benchmark options")
    bench.add_argument("--bench-phase", choices=("cold", "warm"), default="warm")
    bench.add_argument("--bench-threads", type=int, default=4)
    bench.add_argument("--bench-ctx", type=int, default=4096)
    bench.add_argument("--bench-reps", type=int, default=5)
    bench.add_argument("--bench-prompts", type=Path, default=Path("tests/fixtures/bench"))
    bench.add_argument("--bench-out", type=Path, help="JSON file the records are added to")
    return parser


def _harden_console() -> None:
    """Never crash on characters a legacy Windows console code page cannot show."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(ValueError, OSError):
                reconfigure(errors="backslashreplace")


def run(
    *,
    diagnose: bool = False,
    environ: Mapping[str, str] | None = None,
    modules: Sequence[type[Module]] = BUILTIN_MODULES,
) -> int:
    try:
        services = start_core_services(environ=environ)
    except DataPathError as exc:
        print(f"{APP_NAME} cannot start: {exc}", file=sys.stderr)
        return EXIT_FATAL
    try:
        check_connectivity_once(services)
        kernel = boot_check(services, modules)
        if diagnose:
            print(render_diagnostics(services, kernel))
            return EXIT_OK if services.health.overall is ServiceState.OK else EXIT_DEGRADED
        print(render_summary(services))
        return EXIT_OK
    finally:
        services.close()


# ---------------------------------------------------------------------- AI commands (M6)

SecretReader = Callable[[str], str]


def _unknown_provider(provider_id: str) -> str | None:
    if provider_id in known_provider_ids():
        return None
    return f"Unknown AI provider '{provider_id}'. Known: {', '.join(known_provider_ids())}."


def _ai_command(
    environ: Mapping[str, str] | None,
    secret_store_factory: SecretStoreFactory,
    action: Callable[[CoreServices], int],
) -> int:
    try:
        services = start_core_services(environ=environ, secret_store_factory=secret_store_factory)
    except DataPathError as exc:
        print(f"{APP_NAME} cannot start: {exc}", file=sys.stderr)
        return EXIT_FATAL
    try:
        return action(services)
    finally:
        services.close()


def set_key(
    provider_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    secret_store_factory: SecretStoreFactory = open_secret_store,
    read_secret: SecretReader = getpass.getpass,
    out: TextIO | None = None,
) -> int:
    """``nova --set-key <id>``: save a provider's API key in Windows Credential Manager.
    The key is typed without being shown, and is never written anywhere else."""
    stream = out or sys.stdout
    unknown = _unknown_provider(provider_id)
    if unknown:
        print(unknown, file=stream)
        return EXIT_DEGRADED

    def action(services: CoreServices) -> int:
        found = preset(provider_id)
        name = found.display_name if found else provider_id
        if not services.secrets.available:
            print(
                f"Cannot save the key: {services.secrets.unavailable_reason}. Nothing was saved.",
                file=stream,
            )
            return EXIT_DEGRADED
        if found:
            print(f"Get a free key at {found.key_page}", file=stream)
        try:
            value = read_secret(f"API key for {name} (typing is hidden, Enter to finish): ")
        except (EOFError, KeyboardInterrupt):
            print("\nNothing saved.", file=stream)
            return EXIT_DEGRADED
        value = value.strip()
        if not value:
            print("Nothing saved (the key was empty).", file=stream)
            return EXIT_DEGRADED
        try:
            services.secrets.set(key_name(provider_id), value)
        except NovaError as exc:
            message = REDACTOR.redact(f"The key was not saved: {exc}")
            print(message.replace(value, "[REDACTED]"), file=stream)
            return EXIT_DEGRADED
        finally:
            del value
        print(f"The key for {name} is saved in Windows Credential Manager.", file=stream)
        if provider_id not in services.config.settings.ai.providers:
            print(
                f"NOVA will use {name} once '{provider_id}' is listed in [ai] providers in "
                f"{services.paths.config_file}",
                file=stream,
            )
        return EXIT_OK

    return _ai_command(environ, secret_store_factory, action)


def remove_key(
    provider_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    secret_store_factory: SecretStoreFactory = open_secret_store,
    out: TextIO | None = None,
) -> int:
    """``nova --remove-key <id>``: delete a provider's API key from Credential Manager."""
    stream = out or sys.stdout
    unknown = _unknown_provider(provider_id)
    if unknown:
        print(unknown, file=stream)
        return EXIT_DEGRADED

    def action(services: CoreServices) -> int:
        if not services.secrets.available:
            print(f"Cannot remove the key: {services.secrets.unavailable_reason}.", file=stream)
            return EXIT_DEGRADED
        try:
            removed = services.secrets.delete(key_name(provider_id))
        except NovaError as exc:
            print(REDACTOR.redact(f"The key was not removed: {exc}"), file=stream)
            return EXIT_DEGRADED
        print("The key was removed." if removed else "No key was saved.", file=stream)
        return EXIT_OK

    return _ai_command(environ, secret_store_factory, action)


def check_provider(
    provider_id: str,
    *,
    environ: Mapping[str, str] | None = None,
    secret_store_factory: SecretStoreFactory = open_secret_store,
    out: TextIO | None = None,
) -> int:
    """``nova --test-provider <id>``: one explicit request to check the key works."""
    stream = out or sys.stdout
    unknown = _unknown_provider(provider_id)
    if unknown:
        print(unknown, file=stream)
        return EXIT_DEGRADED

    def action(services: CoreServices) -> int:
        settings = services.config.settings
        if settings.privacy.local_only:
            print(
                "Local only is on: NOVA contacts no cloud AI service. Nothing was sent.",
                file=stream,
            )
            return EXIT_DEGRADED
        options = settings.ai.provider.get(provider_id, AIProviderOptions())
        built = build_providers(
            [ProviderChoice(provider_id, options.model, options.daily_requests)],
            api_key_lookup(services.secrets),
            connect_timeout_s=settings.ai.connect_timeout_s,
            read_timeout_s=settings.ai.read_timeout_s,
        )
        if not built.providers:
            print("; ".join(built.problems), file=stream)
            return EXIT_DEGRADED
        provider = built.providers[0]
        problem = provider.setup_problem()
        if problem:
            print(f"{problem}\nNothing was sent.", file=stream)
            return EXIT_DEGRADED
        print(f"Asking {provider.display_name} whether the key works...", file=stream)
        health = run_event_loop(provider.health_check)
        verdicts = {
            "available": "OK: the key works.",
            "unauthenticated": "The key was refused. Save a new one with nova --set-key.",
        }
        print(verdicts.get(health.value, "The service could not be reached."), file=stream)
        return EXIT_OK if health.value == "available" else EXIT_DEGRADED

    return _ai_command(environ, secret_store_factory, action)


def ask(
    text: str,
    *,
    environ: Mapping[str, str] | None = None,
    secret_store_factory: SecretStoreFactory = open_secret_store,
    out: TextIO | None = None,
) -> int:
    """``nova --ask "..."``: one message, the reply streamed to the console. Each reply
    is labelled with who wrote it: an AI service, or NOVA itself (never AI)."""
    stream = out or sys.stdout

    def action(services: CoreServices) -> int:
        check_connectivity_once(services)

        async def converse() -> int:
            writer: str | None = "?"  # nothing printed yet
            by_ai = False
            try:
                async for part in services.ai.reply(text):
                    if part.provider_id != writer:
                        writer = part.provider_id
                        found = preset(writer) if writer else None
                        label = found.display_name if found else (writer or "NOVA, not AI")
                        print(f"[{label}]", file=stream)
                    by_ai = by_ai or part.by_ai
                    print(part.text, end="", file=stream, flush=True)
            except ReplyInterruptedError as exc:
                print(f"\n[The reply was cut off: {exc.cause}]", file=stream)
                return EXIT_DEGRADED
            except ContentRejectedError as exc:
                print(f"[{exc}]", file=stream)
                return EXIT_DEGRADED
            except AIError as exc:
                print(f"[{exc}]", file=stream)
                return EXIT_DEGRADED
            except ValueError as exc:
                print(str(exc), file=stream)
                return EXIT_DEGRADED
            print(file=stream)
            is_command = services.ai.responder.is_command(text)
            return EXIT_OK if by_ai or is_command else EXIT_DEGRADED

        return run_event_loop(converse)

    return _ai_command(environ, secret_store_factory, action)


# ---------------------------------------------------------------------- headless run


async def _serve(kernel: Kernel, out: TextIO) -> ShutdownSummary:
    restore = kernel.install_signal_handlers()
    try:
        try:
            await kernel.start()
        except BaseException:
            await kernel.stop("start-up error")
            raise
        print(READY_LINE, file=out, flush=True)
        return await kernel.run_until_shutdown()
    finally:
        restore()


def _forced_exit(
    services: CoreServices,
    stuck: Sequence[str],
    why: str,
    hard_exit: Callable[[int], NoReturn] = os._exit,
    code: int = EXIT_DEGRADED,
) -> NoReturn:
    """Exit although worker threads are still alive. ONLY called by ``run_headless``.

    Preconditions (checked by the caller): at least one non-daemon worker thread is
    confirmed alive, so a normal exit would wait forever, AND either the shutdown deadline
    has passed (exit code 1) or the user pressed Ctrl+C a second time (exit code 130).
    Every write is already a committed SQLite transaction; storage is closed and the logs
    are flushed and closed before the process ends.
    """
    logger.critical(
        "FORCED EXIT: %d worker thread(s) still running %s would keep NOVA from exiting: %s",
        len(stuck),
        why,
        "; ".join(stuck),
    )
    closed = services.storage.close(timeout=FORCED_EXIT_STORAGE_TIMEOUT_S)
    logger.critical(
        "FORCED EXIT: storage %s; exiting with code %d",
        "closed" if closed else "NOT closed (committed data is safe)",
        code,
    )
    shutdown_logging()  # flushes and closes the log file
    with contextlib.suppress(Exception):
        print(
            f"{APP_NAME}: forced exit - a worker thread did not stop (details in the log)",
            file=sys.stderr,
        )
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(Exception):
            stream.flush()
    hard_exit(code)


_exit_watchdog: threading.Timer | None = None


def _arm_exit_watchdog(timeout_s: float, hard_exit: Callable[[int], NoReturn]) -> None:
    """Last resort after a second Ctrl+C: end the process after ``timeout_s`` regardless.

    The orderly path (close storage, close the log, return or forced exit) normally ends
    the process long before this fires. The watchdog covers what that path cannot: cleanup
    itself blocking, or a thread the kernel does not know about keeping the interpreter
    alive at exit. It is a daemon thread, so it never delays a normal exit. It takes no
    locks (``os.write``, not logging): whatever is blocked may hold them. Every write is a
    committed SQLite transaction, so committed data is safe even then.
    """
    global _exit_watchdog

    def fire() -> None:
        with contextlib.suppress(OSError, ValueError):
            os.write(2, f"{APP_NAME}: exit did not finish in time; forcing it now\n".encode())
        hard_exit(EXIT_INTERRUPTED)

    timer = threading.Timer(timeout_s, fire)
    timer.name = "nova-exit-watchdog"
    timer.daemon = True
    timer.start()
    _exit_watchdog = timer


def disarm_exit_watchdog() -> None:
    """For in-process tests only: a real process keeps the watchdog until it exits."""
    global _exit_watchdog
    if _exit_watchdog is not None:
        _exit_watchdog.cancel()
        _exit_watchdog = None


def _after_second_interrupt(
    kernel: Kernel,
    services: CoreServices,
    stream: TextIO,
    hard_exit: Callable[[int], NoReturn],
) -> int:
    """A second Ctrl+C during shutdown: end the process now, in bounded time (code 130).

    The event loop is already closed (leftover tasks got a bounded 1 s). Then:

    * the exit watchdog is armed (``INTERRUPT_EXIT_TIMEOUT_S``) as a hard upper bound;
    * further Ctrl+C presses are ignored so they cannot interrupt the cleanup below;
    * if a worker thread is still running, Python would wait for it forever at exit, so
      storage and the log are closed and the process is forced to exit with 130;
    * otherwise this returns 130 and the caller closes storage and the log as usual.
    """
    _arm_exit_watchdog(INTERRUPT_EXIT_TIMEOUT_S, hard_exit)
    previous = _ignore_sigint()
    try:
        logger.warning("Interrupted again during shutdown (second Ctrl+C); stopping now")
        print(f"{APP_NAME} interrupted.", file=stream, flush=True)
        stuck = kernel.busy_threads_blocking_exit()
        if stuck:
            _forced_exit(services, stuck, "after a second Ctrl+C", hard_exit, EXIT_INTERRUPTED)
        return EXIT_INTERRUPTED
    finally:
        _restore_sigint(previous)


def _ignore_sigint() -> Any:
    with contextlib.suppress(ValueError, OSError):  # ValueError: not the main thread
        return signal.signal(signal.SIGINT, signal.SIG_IGN)
    return None


def _restore_sigint(previous: Any) -> None:
    if previous is not None:
        with contextlib.suppress(ValueError, OSError, TypeError):
            signal.signal(signal.SIGINT, previous)


def run_headless(
    *,
    modules: Sequence[type[Module]] = BUILTIN_MODULES,
    environ: Mapping[str, str] | None = None,
    out: TextIO | None = None,
    hard_exit: Callable[[int], NoReturn] = os._exit,
) -> int:
    """``nova --run``: start everything, run until Ctrl+C / SIGTERM / Ctrl+Break, then stop.

    Exit codes (the single definition; README and ADR-0004 repeat it):

    * 0 (``EXIT_OK``): clean shutdown.
    * 1 (``EXIT_DEGRADED``): stopped with problems (a module failed, a hook timed out, a
      task refused to stop, or the bounded forced exit after the shutdown deadline).
    * 2 (``EXIT_FATAL``): the data folder is unusable; nothing was started.
    * 130 (``EXIT_INTERRUPTED``, 128 + SIGINT): a second Ctrl+C arrived while shutting
      down. The process ends within a bounded time even if a worker thread is stuck
      (forced exit, still code 130); storage and the log are flushed and closed first.
      See ``_after_second_interrupt``. Repeated SIGTERM / Ctrl+Break are ignored:
      shutdown is bounded anyway.
    """
    stream = sys.stdout if out is None else out
    try:
        services = start_core_services(environ=environ)
    except DataPathError as exc:
        print(f"{APP_NAME} cannot start: {exc}", file=sys.stderr)
        return EXIT_FATAL
    kernel = create_kernel(services, modules)
    try:
        try:
            summary = run_event_loop(lambda: _serve(kernel, stream))
        except KeyboardInterrupt:
            return _after_second_interrupt(kernel, services, stream, hard_exit)
        return _finish_shutdown(kernel, services, summary, stream, hard_exit)
    finally:
        services.close()


def _finish_shutdown(
    kernel: Kernel,
    services: CoreServices,
    summary: ShutdownSummary,
    stream: TextIO | None,
    hard_exit: Callable[[int], NoReturn],
) -> int:
    """After the kernel stopped: forced exit if a thread is stuck, else report (0 or 1)."""
    # Re-check after the loop has closed: are threads still alive *now*?
    stuck = kernel.busy_threads_blocking_exit()
    if summary.deadline_exceeded and stuck:
        deadline_s = services.config.settings.kernel.shutdown_timeout_s
        _forced_exit(services, stuck, f"after the {deadline_s:g}s shutdown deadline", hard_exit)
    failed = [s.name for s in kernel.modules.statuses() if s.state is ModuleState.FAILED]
    if summary.clean and not failed:
        print(f"{APP_NAME} stopped cleanly.", file=stream, flush=True)
        return EXIT_OK
    print(f"{APP_NAME} stopped with problems:", file=stream)
    for line in summary.lines()[1:]:
        print(REDACTOR.redact(line), file=stream)
    for name in failed:
        print(f"  module failed: {name}", file=stream)
    if stream is not None:
        stream.flush()
    return EXIT_DEGRADED


# ---------------------------------------------------------------------- desktop UI

UiMain = Callable[[Backend], int]
GUI_STATUS_INTERVAL_S = 1.0
GUI_KERNEL_START_WAIT_S = 0.0  # the window shows at once; it displays "starting" meanwhile
# The kernel thread finishes within the shutdown deadline plus loop close (bounded) and
# this margin; if it does not, the process still ends (daemon thread, forced exit rules).
GUI_KERNEL_JOIN_MARGIN_S = 2 * LOOP_CLOSE_TIMEOUT_S + 3.0


class _GuiSignals:
    """Ctrl+C / SIGTERM / Ctrl+Break while the window is open (main thread only).

    The handlers do no logging and take no locks: they only ask the kernel to stop
    (thread-safe). The window closes itself when it sees the STOPPING phase. A second
    Ctrl+C ends the wait for the kernel and takes the exit-130 path of ADR-0004.
    Python runs these handlers between bytecodes, so the UI keeps a short wake-up timer
    while Qt's event loop runs.
    """

    def __init__(self, host: KernelThread) -> None:
        self._host = host
        self.ctrl_c_presses = 0
        self._previous: dict[int, object] = {}

    @property
    def interrupted_twice(self) -> bool:
        return self.ctrl_c_presses >= 2

    def _handler(self, signum: int, frame: object) -> None:
        if signum == signal.SIGINT:
            self.ctrl_c_presses += 1
        self._host.request_stop(f"signal {signal.Signals(signum).name}")

    def install(self) -> None:
        wanted = [signal.SIGINT, signal.SIGTERM]
        sigbreak = getattr(signal, "SIGBREAK", None)  # Windows only
        if sigbreak is not None:
            wanted.append(sigbreak)
        for sig in wanted:
            with contextlib.suppress(ValueError, OSError):  # ValueError: not the main thread
                self._previous[sig] = signal.signal(sig, self._handler)

    def restore(self) -> None:
        for sig, old in self._previous.items():
            with contextlib.suppress(ValueError, OSError, TypeError):
                signal.signal(sig, old)  # pyright: ignore[reportArgumentType]


def desktop_ui(backend: Backend) -> int:
    """The real window. Qt is imported only here, only for ``--gui``: ``nova``,
    ``--diagnose`` and ``--run`` never load it."""
    try:
        from nova.ui.application import run as run_window  # lazy on purpose
    except ImportError as exc:  # e.g. Qt's system libraries are missing on Linux
        raise UiUnavailableError(f"the Qt libraries could not be loaded: {exc}") from exc
    return run_window(backend)


def create_chat_runtime(services: CoreServices, kernel: Kernel, host: KernelThread) -> ChatRuntime:
    """The chat window's link to the AI layer. All AI work runs on the kernel thread."""

    def spawn(coro: Coroutine[Any, Any, None], name: str) -> asyncio.Task[None]:
        return kernel.supervisor.spawn(coro, owner="chat", name=name)

    return ChatRuntime(
        engine=ChatEngine(lambda: services.ai, services.storage),
        service=lambda: services.ai,
        storage=services.storage,
        settings=services.config.settings,
        vault=services.secrets,
        key_lookup=api_key_lookup(services.secrets),
        submit=host.call_soon,
        spawn=spawn,
    )


def run_gui(
    *,
    ui_main: UiMain,
    environ: Mapping[str, str] | None = None,
    modules: Sequence[type[Module]] = BUILTIN_MODULES,
    hard_exit: Callable[[int], NoReturn] = os._exit,
    status_interval_s: float = GUI_STATUS_INTERVAL_S,
) -> int:
    """``nova --gui``: the kernel on its own thread, the window on the main thread.

    Exit codes: 0 clean shutdown; 1 stopped with problems (including the bounded forced
    exit when a worker thread is stuck at the deadline); 2 data folder unusable; 3 the
    GUI could not start (``UiUnavailableError``); 130 a second Ctrl+C in the console.
    """
    stream = sys.stdout
    try:
        services = start_core_services(environ=environ)
    except DataPathError as exc:
        print(f"{APP_NAME} cannot start: {exc}", file=sys.stderr)
        return EXIT_FATAL
    kernel = create_kernel(services, modules)
    host = KernelThread(kernel, tick_interval_s=status_interval_s)
    chat = create_chat_runtime(services, kernel, host)
    backend = CoreUiBackend(
        health=services.health,
        kernel=kernel,
        connectivity=services.connectivity,
        settings=services.config.settings,
        storage=services.storage,
        data_folder=services.paths.home,
        app_name=APP_NAME,
        version=__version__,
        phase=lambda: host.phase,
        config_file=services.paths.config_file,
        config_sources=services.config.sources,
        config_problems=(*services.config.errors, *services.config.warnings),
        chat=chat,
    )

    def tick() -> None:
        refresh_ai_health(services)
        chat.refresh_providers()
        backend.refresh()

    host.on_tick = tick
    signals = _GuiSignals(host)
    signals.install()
    try:
        backend.refresh()  # the first snapshot ("starting"), before the kernel thread runs
        host.start(GUI_KERNEL_START_WAIT_S)
        gui_failed = False
        try:
            ui_main(backend)
        except UiUnavailableError as exc:
            gui_failed = True
            logger.error("The desktop UI could not start: %s", exc)
            reason = REDACTOR.redact(str(exc))
            print(f"{APP_NAME}: the window could not be shown: {reason}", file=sys.stderr)
        host.request_stop("GUI could not start" if gui_failed else "window closed")
        deadline_s = services.config.settings.kernel.shutdown_timeout_s
        summary = host.join(
            deadline_s + GUI_KERNEL_JOIN_MARGIN_S, lambda: signals.interrupted_twice
        )
        if signals.interrupted_twice:
            return _after_second_interrupt(kernel, services, stream, hard_exit)
        if summary is None:
            logger.error("The kernel thread did not finish within %gs", deadline_s)
            stuck = kernel.busy_threads_blocking_exit()
            if stuck:
                _forced_exit(services, stuck, "after the kernel thread did not finish", hard_exit)
            return EXIT_DEGRADED
        code = _finish_shutdown(kernel, services, summary, stream, hard_exit)
        return EXIT_GUI_UNAVAILABLE if gui_failed else code
    finally:
        signals.restore()
        services.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point: ``nova`` or ``python -m nova``."""
    args = build_parser().parse_args(argv)
    _harden_console()
    if args.run:
        return run_headless()
    if args.gui:
        return run_gui(ui_main=desktop_ui)
    if args.set_key:
        return set_key(args.set_key)
    if args.remove_key:
        return remove_key(args.remove_key)
    if args.test_provider:
        return check_provider(args.test_provider)
    if args.ask is not None:
        return ask(args.ask)
    if args.download_model:
        return _local_ai_command(lambda s: download_model(s, args.download_model, out=sys.stdout))
    if args.benchmark_local:
        if args.bench_out is None:
            print("--bench-out is needed: the JSON file the records are added to")
            return EXIT_DEGRADED
        options = BenchOptions(
            args.benchmark_local,
            args.bench_phase,
            args.bench_threads,
            args.bench_ctx,
            args.bench_reps,
            args.bench_prompts,
            args.bench_out,
        )
        return _local_ai_command(
            lambda s: benchmark_local(s, options, environ=os.environ, out=sys.stdout)
        )
    if args.benchmark_report:
        return benchmark_report(Path(args.benchmark_report), out=sys.stdout)
    return run(diagnose=args.diagnose)


def _local_ai_command(action: Callable[[CoreServices], int]) -> int:
    return _ai_command(None, open_secret_store, action)
