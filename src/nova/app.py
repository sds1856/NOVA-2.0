"""Application bootstrap.

Startup order (M2): paths -> early logging -> config -> full logging -> storage ->
secret store -> connectivity. Later milestones add kernel (M3) -> UI (M4).

Every step except the data folder can fail without stopping NOVA: the service runs in a
clearly reported degraded mode instead. An unusable data folder is fatal (exit code 2).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import platform
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TextIO

from nova import __version__
from nova.core.config import LoadedConfig, load_config
from nova.core.connectivity import ConnectivityMonitor, Probe, tcp_probe
from nova.core.errors import DataPathError, StorageError
from nova.core.health import HealthReport, ServiceState
from nova.core.logs import (
    LoggingStatus,
    configure_logging,
    install_crash_hooks,
    setup_early_logging,
    shutdown_logging,
)
from nova.core.paths import NovaPaths
from nova.core.redaction import REDACTOR
from nova.core.secret_store import SecretIndex, SecretStore, open_secret_store
from nova.core.storage import Storage

APP_NAME = "NOVA 2.0"
EXIT_OK = 0
EXIT_DEGRADED = 1
EXIT_FATAL = 2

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

    # -- connectivity
    try:
        monitor = ConnectivityMonitor.from_settings(settings.connectivity, probe=probe)
    except Exception as exc:  # defensive: settings are already validated
        monitor = ConnectivityMonitor()
        health.set("connectivity", ServiceState.DEGRADED, f"monitor unavailable ({exc})")
    else:
        health.set("connectivity", ServiceState.OK, monitor.describe())

    for problem in health.problems:
        logger.warning("Service %s is %s: %s", problem.name, problem.state.value, problem.reason)
    return CoreServices(paths, loaded, log_status, storage, secrets, monitor, health)


def check_connectivity_once(services: CoreServices) -> None:
    """One probe for CLI use. Without targets this does nothing and sends nothing."""
    monitor = services.connectivity
    if monitor.active:
        asyncio.run(monitor.check_now())
    services.health.set(
        "connectivity",
        services.health.services["connectivity"].state,
        monitor.describe(),
    )


# ---------------------------------------------------------------------- output


def render_summary(services: CoreServices) -> str:
    lines = [f"{APP_NAME} {__version__} - core services (M2).", "Core services:"]
    for svc in services.health.services.values():
        lines.append(f"  [{svc.state.value:<8}] {svc.name}: {svc.reason}")
    overall = services.health.overall
    if overall is ServiceState.OK:
        lines.append("All core services OK.")
    else:
        lines.append(f"Running in {overall.value} mode; see the items above.")
    lines.append("Desktop UI, AI providers and modules arrive in later milestones.")
    return REDACTOR.redact("\n".join(lines))


def render_diagnostics(services: CoreServices) -> str:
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
    lines += [
        "",
        "Connectivity",
        f"  state          {services.connectivity.describe()}",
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
    parser.add_argument(
        "--diagnose",
        action="store_true",
        help="check every core service, print a report (secrets masked) and exit "
        "(exit code 0 = all OK, 1 = degraded)",
    )
    return parser


def _harden_console() -> None:
    """Never crash on characters a legacy Windows console code page cannot show."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            with contextlib.suppress(ValueError, OSError):
                reconfigure(errors="backslashreplace")


def run(*, diagnose: bool = False, environ: Mapping[str, str] | None = None) -> int:
    try:
        services = start_core_services(environ=environ)
    except DataPathError as exc:
        print(f"{APP_NAME} cannot start: {exc}", file=sys.stderr)
        return EXIT_FATAL
    try:
        check_connectivity_once(services)
        if diagnose:
            print(render_diagnostics(services))
            return EXIT_OK if services.health.overall is ServiceState.OK else EXIT_DEGRADED
        print(render_summary(services))
        return EXIT_OK
    finally:
        services.close()


def main(argv: Sequence[str] | None = None) -> int:
    """Console entry point: ``nova`` or ``python -m nova``."""
    args = build_parser().parse_args(argv)
    _harden_console()
    return run(diagnose=args.diagnose)
