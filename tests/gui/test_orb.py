"""The orb widget: animation only when it is useful, pause/resume, reduced motion,
repaint behaviour and idle CPU (target below 2 %)."""

from __future__ import annotations

import json
import os
import statistics
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtCore import QEventLoop, QTimer
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget

from nova.ui import platform
from nova.ui.contracts import Phase, UiPreferences
from nova.ui.main_window import MainWindow
from nova.ui.platform import windows
from nova.ui.viewmodels.core_state import CoreState
from nova.ui.viewmodels.orb import STATIC_RING_ANGLES, STYLES
from nova.ui.widgets.orb import STATE_DESCRIPTIONS, OrbWidget
from tests.gui.fakes import FakeBackend
from tests.ui.snapshots import snapshot

REPO = Path(__file__).resolve().parents[2]
IDLE_CPU_TARGET_PERCENT = 2.0
# Windows counts CPU time in 15.6 ms ticks: a 5 s window resolves about 0.3 %, and the
# median of five runs keeps one disturbed run on a shared CI machine from deciding.
CPU_SECONDS = "5"
CPU_RUNS = 5


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def spin(ms: int) -> None:
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


@pytest.fixture
def host(qapp: QApplication) -> Iterator[tuple[QWidget, OrbWidget]]:
    window = QWidget()
    layout = QVBoxLayout(window)
    orb = OrbWidget(window)
    layout.addWidget(orb)
    window.resize(400, 400)
    window.show()
    QApplication.processEvents()
    yield window, orb
    window.close()
    window.deleteLater()
    QApplication.processEvents()


def test_animates_only_while_shown(host: tuple[QWidget, OrbWidget]) -> None:
    _, orb = host
    orb.set_core_state(CoreState.IDLE)
    assert orb.animating
    before = orb.paint_count
    spin(400)
    assert orb.paint_count > before  # the timer drives frames


def test_every_state_is_described_for_screen_readers(host: tuple[QWidget, OrbWidget]) -> None:
    _, orb = host
    for state in CoreState:
        orb.set_core_state(state)
        assert orb.state is state
        assert orb.accessibleDescription() == STATE_DESCRIPTIONS[state]
        assert orb.toolTip() == STATE_DESCRIPTIONS[state]
    assert orb.accessibleName() == "NOVA core"


def test_reduced_motion_never_runs_a_timer_and_repaints_only_on_change(
    host: tuple[QWidget, OrbWidget],
) -> None:
    _, orb = host
    orb.set_reduced_motion(True)
    assert not orb.animating
    spin(50)
    before = orb.paint_count
    spin(500)
    assert orb.paint_count == before  # nothing moves, nothing repaints
    orb.set_core_state(CoreState.ERROR)
    spin(50)
    assert orb.paint_count == before + 1  # one repaint shows the new state
    assert orb.machine.frame.ring_angles == STATIC_RING_ANGLES
    assert orb.machine.frame.style == STYLES[CoreState.ERROR]
    orb.set_reduced_motion(False)
    assert orb.animating


def test_hiding_pauses_and_showing_resumes_without_a_jump(
    host: tuple[QWidget, OrbWidget],
) -> None:
    window, orb = host
    orb.set_core_state(CoreState.IDLE)
    spin(200)
    window.hide()
    QApplication.processEvents()
    assert not orb.animating
    assert orb.machine.paused
    frozen = orb.machine.frame.ring_angles
    painted = orb.paint_count
    spin(300)
    assert orb.paint_count == painted
    window.show()
    QApplication.processEvents()
    assert orb.animating
    assert not orb.machine.paused
    assert orb.machine.advance().ring_angles == frozen  # continues from where it was


def test_minimising_pauses_and_restoring_resumes(host: tuple[QWidget, OrbWidget]) -> None:
    window, orb = host
    orb.set_core_state(CoreState.IDLE)
    window.showMinimized()
    QApplication.processEvents()
    assert window.isMinimized()
    assert not orb.animating
    assert orb.machine.paused
    window.showNormal()
    QApplication.processEvents()
    assert orb.animating


def test_idle_repaints_are_bounded_by_the_frame_rate(host: tuple[QWidget, OrbWidget]) -> None:
    _, orb = host
    orb.set_core_state(CoreState.IDLE)
    spin(800)  # past the cross-fade
    interval = orb.machine.frame_interval_ms
    assert orb.animating
    assert interval >= 100  # 10 fps when idle
    before = orb.paint_count
    spin(1000)
    paints = orb.paint_count - before
    assert 3 <= paints <= 1000 / interval + 3


def test_paint_cost_is_small(host: tuple[QWidget, OrbWidget]) -> None:
    import time

    _, orb = host
    orb.set_core_state(CoreState.IDLE)
    orb.repaint()  # build the caches
    start = time.perf_counter()
    for _ in range(50):
        orb.repaint()
    per_paint_ms = (time.perf_counter() - start) / 50 * 1000
    print(f"orb paint: {per_paint_ms:.2f} ms")
    assert per_paint_ms < 8.0


def test_a_degenerate_size_does_not_break_painting(host: tuple[QWidget, OrbWidget]) -> None:
    _, orb = host
    image = orb.grab()  # normal size
    assert not image.isNull()
    orb.setMinimumSize(0, 0)
    orb.resize(1, 1)
    orb.repaint()


def _probe(scale: str) -> dict[str, float]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("NOVA_", "QT_"))}
    env["QT_SCALE_FACTOR"] = scale
    result = subprocess.run(  # noqa: S603 - fixed arguments, our own interpreter
        [sys.executable, "-m", "tests.gui.orb_cpu_probe", CPU_SECONDS],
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
@pytest.mark.parametrize("scale", ["1", "2"])
def test_idle_cpu_is_below_the_target(scale: str) -> None:
    """Measured in its own process (Qt offscreen platform), at 100 % and 200 % scale.
    The median of five runs is compared, so one noisy sample on a shared CI machine
    does not decide the result."""
    runs = [_probe(scale) for _ in range(CPU_RUNS)]
    for data in runs:
        assert data["dpr"] == float(scale)
        assert data["still_paints"] == 0, data  # reduced motion: no repaint at all
        assert data["still_cpu"] < 0.5, data
    cpu = statistics.median(r["animating_cpu"] for r in runs)
    samples = [round(r["animating_cpu"], 2) for r in runs]
    print(f"orb idle CPU at scale {scale}: median {cpu:.2f} % of {samples}")
    assert cpu < IDLE_CPU_TARGET_PERCENT, runs


# ---------------------------------------------------------------- in the main window


def test_the_chat_page_orb_follows_real_status(qapp: QApplication) -> None:
    window = MainWindow(FakeBackend())
    try:
        orb = window.chat_page.orb
        assert orb.state is CoreState.BOOTING
        window.apply_status(snapshot())
        assert orb.state is CoreState.IDLE
        window.apply_status(snapshot(phase=Phase.STOPPING))
        assert orb.state is CoreState.SHUTTING_DOWN
    finally:
        window.deleteLater()


def test_switching_page_pauses_the_orb(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    # Pinned: GitHub's Windows runner has Windows animations turned off, and NOVA then
    # (correctly) shows the static orb.
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: False)
    window = MainWindow(FakeBackend())
    window.show()
    QApplication.processEvents()
    try:
        orb = window.chat_page.orb
        assert orb.animating
        window.show_page("memory")
        QApplication.processEvents()
        assert not orb.animating
        window.show_page("chat")
        QApplication.processEvents()
        assert orb.animating
    finally:
        window.close()
        window.deleteLater()


@pytest.mark.parametrize(
    ("preference", "system", "reduced"),
    [("system", True, True), ("system", False, False), ("on", False, True), ("off", True, False)],
)
def test_window_applies_reduce_motion(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
    preference: str,
    system: bool,
    reduced: bool,
) -> None:
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: system)
    backend = FakeBackend()
    backend.prefs = UiPreferences(reduce_motion=preference)  # type: ignore[arg-type]
    window = MainWindow(backend)
    try:
        assert window.reduced_motion is reduced
        assert window.chat_page.orb.machine.reduced_motion is reduced
    finally:
        window.deleteLater()


def test_a_windows_setting_change_is_picked_up_on_refresh(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    system = [False]
    monkeypatch.setattr(platform, "system_prefers_reduced_motion", lambda: system[0])
    window = MainWindow(FakeBackend())
    try:
        assert not window.chat_page.orb.machine.reduced_motion
        system[0] = True  # the user turned off animations in Windows
        window.refresh_motion()  # called whenever the window is activated
        assert window.chat_page.orb.machine.reduced_motion
    finally:
        window.deleteLater()


def test_system_reduced_motion_is_a_safe_bool(monkeypatch: pytest.MonkeyPatch) -> None:
    value = platform.system_prefers_reduced_motion()
    print(f"system prefers reduced motion: {value}")  # the real setting, on Windows CI
    assert isinstance(value, bool)
    monkeypatch.setattr(sys, "platform", "linux")
    assert windows.client_area_animation_enabled() is None
    assert platform.system_prefers_reduced_motion() is False


def test_orb_and_status_stay_together_on_a_tall_page(qapp: QApplication) -> None:
    window = MainWindow(FakeBackend())
    window.resize(1600, 1000)
    window.show()
    QApplication.processEvents()
    try:
        page = window.chat_page
        gap = page.headline.geometry().top() - page.orb.geometry().bottom()
        assert 0 <= gap <= 24
        assert page.detail.geometry().top() - page.headline.geometry().bottom() <= 24
    finally:
        window.close()
        window.deleteLater()
