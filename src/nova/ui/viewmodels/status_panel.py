"""What the system status panel shows, built only from a real ``StatusSnapshot`` (no Qt).

* Every value comes from the snapshot; nothing is assumed. Before the first snapshot
  every row says it is waiting; a service the backend has not reported yet says "Not
  reported yet" (never "OK").
* The seven core services are always listed in a fixed order, so a missing one is
  visible; any further service the backend reports is listed after them.
* Status is never shown by colour alone: every row has a text value, and a problem's
  reason is shown under it.
* Values change only when something real changes: uptime is shown to the minute and
  loop lag to the millisecond, so a new snapshot every second does not change the text
  (and the widgets then repaint nothing).
* Text comes from the snapshot, which the backend has already passed through NOVA's
  redactor; snapshots never carry secret values or secret names.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from nova.ui.contracts import Health, KernelStatus, NetworkState, Phase, StatusSnapshot
from nova.ui.viewmodels.core_state import CoreHeadline, CoreState, core_headline, problem_modules

CORE_SERVICES = (
    ("config", "Configuration"),
    ("logging", "Logging"),
    ("storage", "Storage"),
    ("secrets", "Secrets"),
    ("connectivity", "Connectivity"),
    ("kernel", "Kernel"),
    ("modules", "Modules"),
    ("ai", "AI"),
    ("resources", "Resources"),
)
WAITING = "Waiting…"
NOT_REPORTED = "Not reported yet"


class Tone(StrEnum):
    OK = "ok"
    WARNING = "warning"
    ERROR = "error"
    PENDING = "pending"  # not known yet
    NEUTRAL = "neutral"  # information, neither good nor bad


@dataclass(frozen=True, slots=True)
class StatusRow:
    key: str
    label: str
    value: str
    tone: Tone
    detail: str = ""  # the reason or explanation; shown under a problem, else a tooltip

    @property
    def accessible_text(self) -> str:
        text = f"{self.label}: {self.value}"
        return f"{text}. {self.detail}" if self.detail else text


@dataclass(frozen=True, slots=True)
class StatusSection:
    key: str
    title: str
    rows: tuple[StatusRow, ...]


@dataclass(frozen=True, slots=True)
class StatusPanelModel:
    headline: CoreHeadline
    tone: Tone
    sections: tuple[StatusSection, ...]

    def row(self, key: str) -> StatusRow:
        for section in self.sections:
            for row in section.rows:
                if row.key == key:
                    return row
        raise KeyError(key)


HEALTH_TEXT = {
    Health.OK: ("OK", Tone.OK),
    Health.DEGRADED: ("Degraded", Tone.WARNING),
    Health.FAILED: ("Failed", Tone.ERROR),
    Health.UNKNOWN: (NOT_REPORTED, Tone.PENDING),
}
PHASE_TEXT = {
    Phase.STARTING: ("Starting", Tone.PENDING),
    Phase.RUNNING: ("Running", Tone.OK),
    Phase.STOPPING: ("Stopping", Tone.NEUTRAL),
    Phase.STOPPED: ("Stopped", Tone.NEUTRAL),
    Phase.FAILED: ("Failed to start", Tone.ERROR),
}
HEADLINE_TONE = {
    CoreState.BOOTING: Tone.PENDING,
    CoreState.IDLE: Tone.OK,
    CoreState.DEGRADED: Tone.WARNING,
    CoreState.ERROR: Tone.ERROR,
    CoreState.SHUTTING_DOWN: Tone.NEUTRAL,
}


def _plural(count: int, word: str) -> str:
    return f"{count:,} {word}" if count == 1 else f"{count:,} {word}s"


def format_uptime(seconds: float) -> str:
    """To the minute: a snapshot every second does not change the text."""
    minutes = int(max(seconds, 0.0) // 60)
    if minutes < 1:
        return "Less than a minute"
    days, rest = divmod(minutes, 24 * 60)
    hours, minutes = divmod(rest, 60)
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min"


# ---------------------------------------------------------------------- sections


def _overview(snapshot: StatusSnapshot) -> StatusSection:
    overall, overall_tone = HEALTH_TEXT[snapshot.overall]
    phase, phase_tone = PHASE_TEXT[snapshot.phase]
    rows = (
        StatusRow("overall", "Overall health", overall, overall_tone),
        StatusRow("phase", "NOVA", phase, phase_tone),
    )
    return StatusSection("overview", "Overview", rows)


def _services(snapshot: StatusSnapshot) -> StatusSection:
    reported = {service.name: service for service in snapshot.services}
    rows: list[StatusRow] = []
    for name, label in CORE_SERVICES:
        service = reported.pop(name, None)
        if service is None:
            rows.append(StatusRow(f"service:{name}", label, NOT_REPORTED, Tone.PENDING))
            continue
        value, tone = HEALTH_TEXT[service.health]
        rows.append(StatusRow(f"service:{name}", label, value, tone, service.reason))
    for name, service in reported.items():  # anything beyond these, in report order
        value, tone = HEALTH_TEXT[service.health]
        rows.append(StatusRow(f"service:{name}", name, value, tone, service.reason))
    return StatusSection("services", "Services", tuple(rows))


def _kernel_state(snapshot: StatusSnapshot, kernel: KernelStatus | None) -> StatusRow:
    if snapshot.phase is Phase.FAILED:
        return StatusRow("kernel", "Kernel", "Failed to start", Tone.ERROR, "See the log")
    if kernel is None:
        return StatusRow("kernel", "Kernel", "Not started yet", Tone.PENDING)
    if kernel.running:
        return StatusRow("kernel", "Kernel", "Running", Tone.OK)
    if snapshot.phase in (Phase.STOPPING, Phase.STOPPED):
        return StatusRow("kernel", "Kernel", "Stopped", Tone.NEUTRAL)
    if snapshot.phase is Phase.STARTING:
        return StatusRow("kernel", "Kernel", "Starting", Tone.PENDING)
    return StatusRow("kernel", "Kernel", "Not running", Tone.ERROR)


def _modules_row(snapshot: StatusSnapshot, kernel: KernelStatus) -> StatusRow:
    total = len(kernel.modules)
    if total == 0:
        return StatusRow(
            "modules",
            "Active modules",
            "None installed",
            Tone.NEUTRAL,
            "Built-in modules arrive in later milestones",
        )
    value = f"{kernel.modules_running} of {total} running"
    problems = problem_modules(snapshot)
    if problems:
        states = {m.name: m for m in kernel.modules}
        detail = "; ".join(
            f"{name}: {states[name].state.lower()}"
            + (f" ({states[name].reason})" if states[name].reason else "")
            for name in problems
        )
        return StatusRow("modules", "Active modules", value, Tone.WARNING, detail)
    others = [f"{m.name}: {m.state.lower()}" for m in kernel.modules if m.state != "RUNNING"]
    return StatusRow("modules", "Active modules", value, Tone.OK, "; ".join(others))


def _kernel(snapshot: StatusSnapshot) -> StatusSection:
    kernel = snapshot.kernel
    rows = [_kernel_state(snapshot, kernel)]
    if kernel is None:
        waiting = "Available once the kernel runs"
        rows += [
            StatusRow("modules", "Active modules", NOT_REPORTED, Tone.PENDING, waiting),
            StatusRow("events", "Event bus", NOT_REPORTED, Tone.PENDING, waiting),
            StatusRow("dropped", "Dropped events", NOT_REPORTED, Tone.PENDING, waiting),
            StatusRow("workers", "Tasks and workers", NOT_REPORTED, Tone.PENDING, waiting),
        ]
        return StatusSection("kernel", "Kernel", tuple(rows))
    rows.append(_modules_row(snapshot, kernel))
    rows.append(
        StatusRow(
            "events",
            "Event bus",
            f"{kernel.events_published:,} published",
            Tone.OK if kernel.running else Tone.NEUTRAL,
        )
    )
    dropped = kernel.events_dropped
    rows.append(
        StatusRow(
            "dropped",
            "Dropped events",
            f"{dropped:,}",
            Tone.WARNING if dropped else Tone.OK,
            "A subscriber could not keep up; some events were not delivered" if dropped else "",
        )
    )
    rows.append(
        StatusRow(
            "workers",
            "Tasks and workers",
            f"{_plural(kernel.active_tasks, 'task')} · "
            f"{kernel.busy_threads}/{kernel.max_workers} busy",
            Tone.NEUTRAL,
            f"{kernel.busy_threads} of {kernel.max_workers} worker threads busy; "
            f"event-loop lag up to {round(kernel.max_loop_lag_ms):,} ms",
        )
    )
    if kernel.warnings:
        rows.append(
            StatusRow(
                "warnings",
                "Kernel warnings",
                f"{len(kernel.warnings):,}",
                Tone.WARNING,
                "; ".join(kernel.warnings),
            )
        )
    return StatusSection("kernel", "Kernel", tuple(rows))


def _network_row(snapshot: StatusSnapshot) -> StatusRow:
    network = snapshot.network
    targets = network.detail or _plural(network.targets, "target")
    if network.state is NetworkState.NOT_CHECKED:
        return StatusRow(
            "network",
            "Network",
            "No network traffic",
            Tone.OK,
            "No connectivity targets are configured, so NOVA sends nothing",
        )
    if network.state is NetworkState.ONLINE:
        return StatusRow("network", "Network", "Online", Tone.OK, targets)
    if network.state is NetworkState.OFFLINE:
        return StatusRow("network", "Network", "Offline", Tone.WARNING, targets)
    return StatusRow("network", "Network", "Not checked yet", Tone.PENDING, targets)


def _privacy(snapshot: StatusSnapshot) -> StatusSection:
    if snapshot.local_only:
        privacy = StatusRow(
            "privacy", "Privacy", "Local only", Tone.OK, "Cloud services are turned off"
        )
    else:
        privacy = StatusRow(
            "privacy",
            "Privacy",
            "Cloud allowed by settings",
            Tone.NEUTRAL,
            "[privacy] local_only is off. No cloud or AI provider is connected in this "
            "version, so nothing is sent.",
        )
    return StatusSection("network", "Network and privacy", (_network_row(snapshot), privacy))


def _about(snapshot: StatusSnapshot) -> StatusSection:
    rows = (
        StatusRow("version", "Version", f"{snapshot.app_name} {snapshot.version}", Tone.NEUTRAL),
        StatusRow("uptime", "Uptime", format_uptime(snapshot.uptime_s), Tone.NEUTRAL),
    )
    return StatusSection("about", "About", rows)


def _waiting() -> tuple[StatusSection, ...]:
    """Before the first snapshot: the same rows, all honestly waiting."""

    def rows(*items: tuple[str, str]) -> tuple[StatusRow, ...]:
        return tuple(StatusRow(key, label, WAITING, Tone.PENDING) for key, label in items)

    services = tuple((f"service:{name}", label) for name, label in CORE_SERVICES)
    return (
        StatusSection(
            "overview", "Overview", rows(("overall", "Overall health"), ("phase", "NOVA"))
        ),
        StatusSection("services", "Services", rows(*services)),
        StatusSection(
            "kernel",
            "Kernel",
            rows(
                ("kernel", "Kernel"),
                ("modules", "Active modules"),
                ("events", "Event bus"),
                ("dropped", "Dropped events"),
                ("workers", "Tasks and workers"),
            ),
        ),
        StatusSection(
            "network", "Network and privacy", rows(("network", "Network"), ("privacy", "Privacy"))
        ),
        StatusSection("about", "About", rows(("version", "Version"), ("uptime", "Uptime"))),
    )


def status_panel_model(snapshot: StatusSnapshot | None) -> StatusPanelModel:
    headline = core_headline(snapshot)
    tone = HEADLINE_TONE[headline.state]
    if snapshot is None:
        return StatusPanelModel(headline, tone, _waiting())
    sections = (
        _overview(snapshot),
        _services(snapshot),
        _kernel(snapshot),
        _privacy(snapshot),
        _about(snapshot),
    )
    return StatusPanelModel(headline, tone, sections)
