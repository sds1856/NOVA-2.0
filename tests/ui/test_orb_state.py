"""OrbStateMachine (Qt-free): every state and transition, driven by a fake clock."""

from __future__ import annotations

import itertools
from dataclasses import fields

import pytest

from nova.ui.viewmodels.core_state import CoreState
from nova.ui.viewmodels.orb import (
    MAX_STEP_S,
    RING_RATIOS,
    STATIC_PULSE,
    STATIC_RING_ANGLES,
    STYLES,
    TRANSITION_S,
    OrbFrame,
    OrbStateMachine,
    blend,
    resolve_reduced_motion,
    smoothstep,
)


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now

    def tick(self, seconds: float) -> None:
        self.now += seconds


def run(machine: OrbStateMachine, clock: FakeClock, seconds: float, step: float = 0.05) -> OrbFrame:
    frame = machine.advance()
    for _ in range(round(seconds / step)):
        clock.tick(step)
        frame = machine.advance()
    return frame


def test_styles_cover_exactly_the_real_states() -> None:
    assert set(STYLES) == set(CoreState)
    names = {s.value for s in CoreState}
    assert not names & {"thinking", "listening", "speaking"}


def test_starts_booting_and_settled() -> None:
    machine = OrbStateMachine(FakeClock())
    assert machine.state is CoreState.BOOTING
    assert machine.frame.style == STYLES[CoreState.BOOTING]
    assert machine.frame.transition == 1.0
    assert machine.needs_animation


@pytest.mark.parametrize("state", list(CoreState))
def test_every_state_settles_on_its_style(state: CoreState) -> None:
    clock = FakeClock()
    machine = OrbStateMachine(
        clock, state=CoreState.IDLE if state is CoreState.BOOTING else CoreState.BOOTING
    )
    machine.set_state(state)
    frame = run(machine, clock, TRANSITION_S + 0.1)
    assert frame.state is state
    assert frame.style == STYLES[state]
    assert frame.transition == 1.0


@pytest.mark.parametrize(
    ("source", "target"),
    [pair for pair in itertools.permutations(CoreState, 2)],
    ids=lambda s: s.value if isinstance(s, CoreState) else str(s),
)
def test_every_transition_cross_fades_smoothly(source: CoreState, target: CoreState) -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=source)
    assert machine.set_state(target)
    machine.advance()
    clock.tick(TRANSITION_S / 2)
    mid = machine.advance()
    assert 0.0 < mid.transition < 1.0
    a, b = STYLES[source], STYLES[target]
    for field in fields(a):
        if field.name in ("core", "fps"):
            continue
        low, high = sorted((getattr(a, field.name), getattr(b, field.name)))
        assert low - 1e-9 <= getattr(mid.style, field.name) <= high + 1e-9, field.name
    for channel in range(3):
        low, high = sorted((a.core[channel], b.core[channel]))
        assert low <= mid.style.core[channel] <= high
    assert mid.style.fps == max(a.fps, b.fps)  # never choppy mid-transition
    clock.tick(TRANSITION_S)
    assert machine.advance().style == b


def test_setting_the_same_state_does_not_restart_the_transition() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock)
    assert machine.set_state(CoreState.IDLE)
    clock.tick(TRANSITION_S / 2)
    before = machine.advance().transition
    assert not machine.set_state(CoreState.IDLE)
    assert machine.advance().transition == before


def test_a_new_state_mid_transition_starts_from_the_current_look() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock)
    machine.set_state(CoreState.ERROR)
    machine.advance()
    clock.tick(TRANSITION_S / 2)
    current = machine.advance().style
    machine.set_state(CoreState.IDLE)
    assert machine.advance().style == current  # no jump back to the old state's colours


def test_rings_turn_at_their_speed_and_never_jump() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.IDLE)
    start = machine.advance().ring_angles
    clock.tick(1.0 / 15)
    end = machine.advance().ring_angles
    speed = STYLES[CoreState.IDLE].ring_speed
    for index, ratio in enumerate(RING_RATIOS):
        delta = (end[index] - start[index] + 180) % 360 - 180
        assert delta == pytest.approx(speed * ratio / 15)

    # Across a state change the per-frame movement stays bounded by the faster style.
    machine.set_state(CoreState.BOOTING)
    previous = machine.advance().ring_angles
    fastest = max(s.ring_speed for s in STYLES.values())
    for _ in range(30):
        clock.tick(0.033)
        angles = machine.advance().ring_angles
        for a, b in zip(previous, angles, strict=True):
            assert abs((b - a + 180) % 360 - 180) <= fastest * 0.033 + 1e-6
        previous = angles


def test_a_stalled_event_loop_moves_at_most_one_capped_step() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.BOOTING)
    start = machine.advance().ring_angles[0]
    clock.tick(30.0)  # e.g. the machine slept
    end = machine.advance().ring_angles[0]
    assert (end - start) % 360 == pytest.approx(STYLES[CoreState.BOOTING].ring_speed * MAX_STEP_S)


def test_error_rings_stand_still() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.ERROR)
    first = run(machine, clock, 0.1).ring_angles
    assert run(machine, clock, 2.0).ring_angles == first


def test_breathing_follows_the_pulse_frequency() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.IDLE)
    period = 1 / STYLES[CoreState.IDLE].pulse_hz
    assert run(machine, clock, period / 2).pulse == pytest.approx(1.0)  # peak at half
    assert run(machine, clock, period / 2).pulse == pytest.approx(0.0, abs=1e-6)


def test_pause_freezes_time_and_resume_does_not_jump() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.IDLE)
    frame = run(machine, clock, 0.5)
    machine.pause()
    assert machine.paused
    assert not machine.needs_animation
    clock.tick(60.0)
    assert machine.advance() == frame
    machine.resume()
    assert machine.needs_animation
    assert machine.advance().ring_angles == frame.ring_angles  # first frame after resume
    clock.tick(0.1)
    moved = machine.advance().ring_angles[0]
    assert (moved - frame.ring_angles[0]) % 360 == pytest.approx(
        STYLES[CoreState.IDLE].ring_speed * 0.1
    )


def test_reduced_motion_is_one_static_pose_with_instant_state_changes() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, reduced_motion=True)
    assert not machine.needs_animation
    first = machine.advance()
    assert first.ring_angles == STATIC_RING_ANGLES
    assert first.pulse == STATIC_PULSE
    clock.tick(10.0)
    assert machine.advance() == first  # nothing moves

    assert machine.set_state(CoreState.ERROR)
    frame = machine.frame
    assert frame.style == STYLES[CoreState.ERROR]  # no cross-fade
    assert frame.transition == 1.0
    assert frame.ring_angles == STATIC_RING_ANGLES


def test_reduced_motion_can_be_switched_at_run_time() -> None:
    clock = FakeClock()
    machine = OrbStateMachine(clock, state=CoreState.IDLE)
    run(machine, clock, 1.0)
    assert machine.set_reduced_motion(True)
    assert not machine.set_reduced_motion(True)
    assert machine.frame.ring_angles == STATIC_RING_ANGLES
    assert not machine.needs_animation
    assert machine.set_reduced_motion(False)
    assert machine.needs_animation
    first = machine.advance()
    clock.tick(0.1)
    assert machine.advance().ring_angles != first.ring_angles


@pytest.mark.parametrize("state", list(CoreState))
def test_frame_rates_stay_low(state: CoreState) -> None:
    machine = OrbStateMachine(FakeClock(), state=state)
    assert machine.frame_interval_ms >= 33  # at most ~30 fps, only while booting
    if state is not CoreState.BOOTING:
        assert machine.frame_interval_ms >= 100  # 10 fps


def test_identical_clocks_give_identical_frames() -> None:
    frames: list[list[OrbFrame]] = []
    for _ in range(2):
        clock = FakeClock()
        machine = OrbStateMachine(clock)
        seq = [machine.advance()]
        for state in (CoreState.IDLE, CoreState.DEGRADED, CoreState.ERROR, CoreState.SHUTTING_DOWN):
            machine.set_state(state)
            for _ in range(10):
                clock.tick(0.07)
                seq.append(machine.advance())
        frames.append(seq)
    assert frames[0] == frames[1]


@pytest.mark.parametrize(
    ("preference", "system", "expected"),
    [
        ("on", False, True),
        ("on", True, True),
        ("off", True, False),
        ("off", False, False),
        ("system", True, True),
        ("system", False, False),
    ],
)
def test_resolve_reduced_motion(preference: str, system: bool, expected: bool) -> None:
    assert resolve_reduced_motion(preference, system) is expected  # type: ignore[arg-type]


def test_blend_and_smoothstep_edges() -> None:
    a, b = STYLES[CoreState.IDLE], STYLES[CoreState.ERROR]
    assert blend(a, b, -1) == a
    assert blend(a, b, 2) == b
    assert smoothstep(-1) == 0.0
    assert smoothstep(0.5) == 0.5
    assert smoothstep(2) == 1.0
