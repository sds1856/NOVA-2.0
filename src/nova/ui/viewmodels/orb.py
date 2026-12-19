"""The NOVA orb's animation state, independent of Qt (ADR-0006).

``OrbStateMachine`` turns the real core state (``CoreState``) into the numbers the orb
widget paints: colours, glow, ring angles, breathing and shimmer. Time comes only from
the injected clock, so every frame is reproducible in tests.

* Exactly the five real states exist (booting, idle, degraded, error, shutting down):
  no thinking, listening or speaking state.
* State changes cross-fade over ``TRANSITION_S``; angles are integrated over time, so
  the rings never jump when their speed changes.
* Reduced motion: one fixed pose, no continuous animation, instant state changes. The
  colour and glow still show the state (and the widget's text says it).
* Paused (window hidden or minimised, page not shown): time stops; on resume the orb
  continues where it was, without a jump.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from types import MappingProxyType

from nova.ui.contracts import ReduceMotion
from nova.ui.viewmodels.core_state import CoreState

Clock = Callable[[], float]  # seconds, monotonic
RGB = tuple[int, int, int]

TRANSITION_S = 0.6
MAX_STEP_S = 0.25  # a stalled event loop never makes the rings jump further than this
RING_RATIOS = (1.0, -0.62, 0.38)  # outer, middle, inner ring speed relative to the base
SHIMMER_DEG_PER_S = 48.0
STATIC_RING_ANGLES = (-90.0, 24.0, 138.0)
STATIC_PULSE = 0.5
STATIC_SHIMMER_ANGLE = -60.0


@dataclass(frozen=True, slots=True)
class OrbStyle:
    core: RGB  # the core's colour
    glow: float  # 0..1 halo strength
    ring_speed: float  # degrees per second of the outer ring
    pulse_hz: float  # breathing frequency; 0 = no breathing
    pulse_depth: float  # 0..1 how much the breathing changes size and glow
    shimmer: float  # 0..1 strength of the highlight that sweeps the outer ring
    ring_opacity: float  # 0..1
    fps: int  # frames per second while animating (kept low for idle CPU)


STYLES: MappingProxyType[CoreState, OrbStyle] = MappingProxyType(
    {
        # Spinning up: faster rings, a quick pulse, a soft core.
        CoreState.BOOTING: OrbStyle((225, 29, 72), 0.45, 54.0, 0.8, 0.35, 0.8, 0.8, 30),
        # Calm: slow rotation and slow breathing. 10 fps keeps idle CPU low.
        CoreState.IDLE: OrbStyle((225, 29, 72), 0.72, 8.0, 0.2, 0.18, 0.35, 0.65, 10),
        # Something needs attention: amber core, slower and dimmer.
        CoreState.DEGRADED: OrbStyle((245, 160, 70), 0.55, 4.0, 0.25, 0.22, 0.15, 0.5, 10),
        # Failure: the rings stop, a slow alarm pulse.
        CoreState.ERROR: OrbStyle((255, 77, 77), 0.6, 0.0, 0.4, 0.3, 0.0, 0.4, 10),
        # Winding down: dim and slow.
        CoreState.SHUTTING_DOWN: OrbStyle((120, 30, 45), 0.18, 3.0, 0.0, 0.0, 0.0, 0.3, 10),
    }
)


@dataclass(frozen=True, slots=True)
class OrbFrame:
    state: CoreState
    style: OrbStyle
    ring_angles: tuple[float, float, float]  # degrees
    pulse: float  # 0..1 breathing value
    shimmer_angle: float  # degrees
    transition: float  # 0..1; 1 when the style has settled on the state


def resolve_reduced_motion(preference: ReduceMotion, system_prefers_reduced: bool) -> bool:
    """NOVA's ``[ui] reduce_motion`` wins; "system" follows the Windows setting."""
    if preference == "on":
        return True
    if preference == "off":
        return False
    return system_prefers_reduced


def smoothstep(x: float) -> float:
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


def blend(a: OrbStyle, b: OrbStyle, t: float) -> OrbStyle:
    """``a`` at t=0, ``b`` at t=1. Colours and numbers are interpolated; the frame rate
    is the higher of the two, so a transition is never choppy."""
    if t <= 0.0:
        return a
    if t >= 1.0:
        return b
    core = (
        round(a.core[0] + (b.core[0] - a.core[0]) * t),
        round(a.core[1] + (b.core[1] - a.core[1]) * t),
        round(a.core[2] + (b.core[2] - a.core[2]) * t),
    )
    values: dict[str, object] = {"core": core, "fps": max(a.fps, b.fps)}
    for field in fields(OrbStyle):
        if field.name not in values:
            start: float = getattr(a, field.name)
            end: float = getattr(b, field.name)
            values[field.name] = start + (end - start) * t
    return replace(a, **values)  # type: ignore[arg-type]


class OrbStateMachine:
    def __init__(
        self,
        clock: Clock,
        *,
        state: CoreState = CoreState.BOOTING,
        reduced_motion: bool = False,
    ) -> None:
        self._clock = clock
        self._state = state
        self._reduced_motion = reduced_motion
        self._paused = False
        self._from = STYLES[state]
        self._transition_start = clock()
        self._last: float | None = None
        self._angles = list(STATIC_RING_ANGLES)
        self._pulse_phase = 0.0
        self._shimmer = STATIC_SHIMMER_ANGLE
        self._frame = self._make_frame(1.0)

    # ------------------------------------------------------------------ inputs

    @property
    def state(self) -> CoreState:
        return self._state

    @property
    def reduced_motion(self) -> bool:
        return self._reduced_motion

    @property
    def paused(self) -> bool:
        return self._paused

    def set_state(self, state: CoreState) -> bool:
        """Start the cross-fade to ``state``. False if it is already the state."""
        if state is self._state:
            return False
        now = self._clock()
        self._from = self._frame.style if not self._reduced_motion else STYLES[state]
        self._state = state
        self._transition_start = now
        self._frame = self._make_frame(self._progress(now))
        return True

    def set_reduced_motion(self, reduced: bool) -> bool:
        if reduced == self._reduced_motion:
            return False
        self._reduced_motion = reduced
        self._from = STYLES[self._state]  # settle at once either way
        self._last = None
        self._frame = self._make_frame(1.0)
        return True

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        if self._paused:
            self._paused = False
            self._last = None  # time spent paused does not move the orb

    # ------------------------------------------------------------------ outputs

    @property
    def needs_animation(self) -> bool:
        """True if the widget should keep a frame timer running."""
        return not self._paused and not self._reduced_motion

    @property
    def frame_interval_ms(self) -> int:
        return max(round(1000 / self._frame.style.fps), 1)

    @property
    def frame(self) -> OrbFrame:
        """The last computed frame (no time passes)."""
        return self._frame

    def advance(self) -> OrbFrame:
        """Read the clock and move the animation forward."""
        now = self._clock()
        if self._reduced_motion:
            self._frame = self._make_frame(1.0)
            return self._frame
        if self._paused:
            return self._frame
        step = 0.0 if self._last is None else min(max(now - self._last, 0.0), MAX_STEP_S)
        self._last = now
        style = blend(self._from, STYLES[self._state], smoothstep(self._progress(now)))
        for index, ratio in enumerate(RING_RATIOS):
            self._angles[index] = (self._angles[index] + style.ring_speed * ratio * step) % 360
        self._pulse_phase = (self._pulse_phase + style.pulse_hz * step) % 1.0
        self._shimmer = (self._shimmer + SHIMMER_DEG_PER_S * style.shimmer * step) % 360
        self._frame = self._make_frame(self._progress(now))
        return self._frame

    # ------------------------------------------------------------------ internals

    def _progress(self, now: float) -> float:
        if self._reduced_motion:
            return 1.0
        return min(max((now - self._transition_start) / TRANSITION_S, 0.0), 1.0)

    def _make_frame(self, progress: float) -> OrbFrame:
        target = STYLES[self._state]
        if self._reduced_motion:
            return OrbFrame(
                self._state, target, STATIC_RING_ANGLES, STATIC_PULSE, STATIC_SHIMMER_ANGLE, 1.0
            )
        style = blend(self._from, target, smoothstep(progress))
        pulse = 0.5 - 0.5 * math.cos(2 * math.pi * self._pulse_phase)
        angles = (self._angles[0], self._angles[1], self._angles[2])
        return OrbFrame(self._state, style, angles, pulse, self._shimmer, progress)
