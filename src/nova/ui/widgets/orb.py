"""The NOVA orb: a custom-painted core with layered rings, glow, depth and shimmer.

The numbers come from ``viewmodels.orb.OrbStateMachine`` (Qt-free, clock-injected);
this widget only paints them and decides when to repaint:

* A frame timer runs only while animation is wanted: never in reduced motion, and
  never while the orb is hidden (another page, the window hidden in the tray) or the
  window is minimised. Without the timer, the orb repaints only when its state changes
  or Qt asks (for example after a resize).
* Idle runs at 10 fps; everything that does not move (halo, glow, core) is pre-rendered
  once per size and colour; the widget paints its
  own opaque background, so a frame never repaints the page behind it.
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable
from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, QPointF, QRectF, QSize, Qt, QTimer
from PySide6.QtGui import (
    QColor,
    QHideEvent,
    QImage,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPixmap,
    QRadialGradient,
    QShowEvent,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from nova.ui.theme import TOKENS
from nova.ui.viewmodels.core_state import CoreState
from nova.ui.viewmodels.orb import Clock, OrbFrame, OrbStateMachine

_Painter = Callable[[QPainter], None]

STATE_DESCRIPTIONS = {
    CoreState.BOOTING: "NOVA is starting",
    CoreState.IDLE: "NOVA is ready",
    CoreState.DEGRADED: "NOVA is running; something needs attention",
    CoreState.ERROR: "A NOVA service or the kernel has failed",
    CoreState.SHUTTING_DOWN: "NOVA is shutting down",
}
LAYER_CACHE_SIZE = 12
GLOW_LEVELS = 20  # the base image is re-made only when the glow changes by 5 %
AURA = 0.51  # radius of the core glow and breathing aura, relative to the orb
TICKS = 36
SHIMMER_STEPS = 4
SHIMMER_SPAN = 7.0
OUTER_RING = 0.88
MIDDLE_RING = 0.72
INNER_RING = 0.57
CORE = 0.30


class OrbWidget(QWidget):
    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        clock: Clock = time.monotonic,
        reduced_motion: bool = False,
    ) -> None:
        super().__init__(parent)
        self.machine = OrbStateMachine(clock, reduced_motion=reduced_motion)
        self.paint_count = 0
        self._layer_cache: dict[tuple[object, ...], QPixmap] = {}
        self._paths: _RingPaths | None = None
        self._watched_window: QWidget | None = None
        self._timer = QTimer(self)
        self._timer.setTimerType(Qt.TimerType.CoarseTimer)
        self._timer.timeout.connect(self._tick)
        # Paints every pixel itself: Qt need not repaint the page behind it per frame.
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMinimumSize(QSize(160, 160))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setAccessibleName("NOVA core")
        self._describe()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt API
        return QSize(300, 300)

    # ------------------------------------------------------------------ state

    @property
    def animating(self) -> bool:
        return self._timer.isActive()

    @property
    def state(self) -> CoreState:
        return self.machine.state

    def set_core_state(self, state: CoreState) -> None:
        if self.machine.set_state(state):
            self._describe()
            self._sync()
            self.update()

    def set_reduced_motion(self, reduced: bool) -> None:
        if self.machine.set_reduced_motion(reduced):
            self._sync()
            self.update()

    def _describe(self) -> None:
        self.setAccessibleDescription(STATE_DESCRIPTIONS[self.machine.state])
        self.setToolTip(STATE_DESCRIPTIONS[self.machine.state])

    # ------------------------------------------------------------------ timer control

    def _shown_on_screen(self) -> bool:
        window = self.window()
        return self.isVisible() and not window.isMinimized() and not window.isHidden()

    def _sync(self) -> None:
        """Start or stop the frame timer to match visibility and motion settings."""
        if self._shown_on_screen():
            self.machine.resume()
        else:
            self.machine.pause()
        if self.machine.needs_animation:
            self._timer.setInterval(self.machine.frame_interval_ms)
            if not self._timer.isActive():
                self._timer.start()
        else:
            self._timer.stop()

    def _tick(self) -> None:
        self.machine.advance()
        interval = self.machine.frame_interval_ms
        if self._timer.interval() != interval:
            self._timer.setInterval(interval)
        self.update()

    def _watch_window(self) -> None:
        window = self.window()
        if window is not self._watched_window and window is not self:
            if self._watched_window is not None:
                self._watched_window.removeEventFilter(self)
            window.installEventFilter(self)
            self._watched_window = window

    def showEvent(self, event: QShowEvent) -> None:  # noqa: N802 - Qt API
        super().showEvent(event)
        self._watch_window()
        self._sync()

    def hideEvent(self, event: QHideEvent) -> None:  # noqa: N802 - Qt API
        super().hideEvent(event)
        self._sync()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802 - Qt API
        if watched is self._watched_window and event.type() in (
            QEvent.Type.WindowStateChange,
            QEvent.Type.Show,
            QEvent.Type.Hide,
        ):
            self._sync()
        return False

    # ------------------------------------------------------------------ painting

    def _cached(
        self,
        key: tuple[object, ...],
        width: float,
        height: float,
        paint: _Painter,
        *,
        opaque: bool = False,
    ) -> QPixmap:
        """A pre-rendered image of something that does not move, made once per size,
        colour and scale; frames only copy it. An opaque image (no alpha channel) is
        copied without blending, the fastest way Qt can draw it."""
        dpr = self.devicePixelRatioF()
        full_key = (*key, round(width * dpr), round(height * dpr), dpr)
        cached = self._layer_cache.get(full_key)
        if cached is not None:
            return cached
        if len(self._layer_cache) >= LAYER_CACHE_SIZE:
            self._layer_cache.clear()  # e.g. after many colours during cross-fades
        image = QImage(
            max(round(width * dpr), 1),
            max(round(height * dpr), 1),
            QImage.Format.Format_RGB32 if opaque else QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.setDevicePixelRatio(dpr)
        image.fill(QColor(TOKENS.background) if opaque else QColor(0, 0, 0, 0))
        painter = QPainter(image)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            paint(painter)
        finally:
            painter.end()
        pixmap = QPixmap.fromImage(image)
        self._layer_cache[full_key] = pixmap
        return pixmap

    def _ring_paths(self, side: int) -> _RingPaths:
        """The ring shapes, built once per size around (0, 0); frames only rotate them."""
        if self._paths is None or self._paths.side != side:
            self._paths = _RingPaths.build(side)
        return self._paths

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt API
        self.paint_count += 1
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            self._paint_orb(painter, self.machine.frame)
        finally:
            painter.end()

    def _paint_orb(self, painter: QPainter, frame: OrbFrame) -> None:
        width, height = self.width(), self.height()
        side = min(width, height)
        style = frame.style
        glow_level = round(style.glow * GLOW_LEVELS) / GLOW_LEVELS
        # Opaque base: background, halo, core glow and the hairline circle in one copy.
        base = self._cached(
            ("base", style.core, glow_level),
            width,
            height,
            lambda p: _paint_base(p, width, height, QColor(*style.core), glow_level),
            opaque=True,
        )
        painter.drawPixmap(QPointF(0, 0), base)
        if side <= 0:
            return
        radius = side / 2
        center = QPointF(width / 2, height / 2)
        breath = frame.pulse * style.pulse_depth
        core = QColor(*style.core)

        # Breathing: a small aura around the core (the only glow that changes per frame).
        aura_radius = radius * AURA
        if breath > 0.005:
            aura = self._cached(
                ("aura", style.core),
                2 * aura_radius,
                2 * aura_radius,
                lambda p: _paint_aura(p, aura_radius, QColor(*style.core)),
            )
            painter.setOpacity(min(1.0, style.glow * breath * 2.2))
            painter.drawPixmap(QPointF(center.x() - aura_radius, center.y() - aura_radius), aura)
            painter.setOpacity(1.0)

        painter.setBrush(Qt.BrushStyle.NoBrush)
        opacity = style.ring_opacity
        outer_angle, middle_angle, inner_angle = frame.ring_angles
        paths = self._ring_paths(side)

        def draw_rotated(path: QPainterPath, angle: float, pen: QPen) -> None:
            painter.save()
            painter.translate(center)
            painter.rotate(angle)
            painter.setPen(pen)
            painter.drawPath(path)
            painter.restore()

        # Outer ring: three long arcs (the hairline circle is in the cached glow layer).
        pen = QPen(QColor(core.red(), core.green(), core.blue(), round(150 * opacity)))
        pen.setWidthF(max(1.5, side * 0.008))
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        draw_rotated(paths.outer, outer_angle, pen)

        # Shimmer: a bright head with a fading tail sweeping the outer ring.
        if style.shimmer > 0.01:
            for step in range(SHIMMER_STEPS):
                alpha = round(230 * style.shimmer * (1 - step / SHIMMER_STEPS))
                shimmer_pen = QPen(QColor(255, 210, 220, alpha))
                shimmer_pen.setWidthF(max(1.5, side * 0.009))
                shimmer_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
                draw_rotated(paths.shimmer, frame.shimmer_angle - step * SHIMMER_SPAN, shimmer_pen)

        # Middle ring: dashed segments turning the other way.
        dash = QPen(QColor(core.red(), core.green(), core.blue(), round(95 * opacity)))
        dash.setWidthF(max(1.0, side * 0.012))
        dash.setCapStyle(Qt.PenCapStyle.FlatCap)
        draw_rotated(paths.middle, middle_angle, dash)

        # Inner ring: fine tick marks, every fourth longer.
        draw_rotated(
            paths.ticks, inner_angle, QPen(QColor(255, 255, 255, round(55 * opacity)), 1.0)
        )

        # The core itself (cached: gradient body, rim and highlight).
        core_box = radius * CORE + 2
        body = self._cached(
            ("core", style.core),
            2 * core_box,
            2 * core_box,
            lambda p: _paint_core(p, core_box, radius * CORE, QColor(*style.core)),
        )
        painter.drawPixmap(QPointF(center.x() - core_box, center.y() - core_box), body)


@dataclass(frozen=True, slots=True)
class _RingPaths:
    side: int
    outer: QPainterPath
    shimmer: QPainterPath
    middle: QPainterPath
    ticks: QPainterPath

    @staticmethod
    def build(side: int) -> _RingPaths:
        radius = side / 2

        def arcs(fraction: float, count: int, span: float) -> QPainterPath:
            r = radius * fraction
            rect = QRectF(-r, -r, 2 * r, 2 * r)
            path = QPainterPath()
            for index in range(count):
                start = -(index * 360 / count)
                path.arcMoveTo(rect, start)
                path.arcTo(rect, start, -span)
            return path

        ticks = QPainterPath()
        inner = radius * INNER_RING
        for index in range(TICKS):
            length = side * (0.03 if index % 4 == 0 else 0.014)
            angle = math.radians(index * 360 / TICKS)
            cos, sin = math.cos(angle), math.sin(angle)
            ticks.moveTo((inner - length) * cos, (inner - length) * sin)
            ticks.lineTo(inner * cos, inner * sin)
        return _RingPaths(
            side,
            outer=arcs(OUTER_RING, 3, 64),
            shimmer=arcs(OUTER_RING, 1, SHIMMER_SPAN),
            middle=arcs(MIDDLE_RING, 12, 17),
            ticks=ticks,
        )


def _paint_base(painter: QPainter, width: float, height: float, color: QColor, glow: float) -> None:
    painter.fillRect(QRectF(0, 0, width, height), QColor(TOKENS.background))
    radius = min(width, height) / 2
    center = QPointF(width / 2, height / 2)
    rgb = (color.red(), color.green(), color.blue())
    painter.setOpacity(glow)
    halo = QRadialGradient(center, radius)
    halo.setColorAt(0.0, QColor(*rgb, 120))
    halo.setColorAt(0.32, QColor(*rgb, 70))
    halo.setColorAt(0.6, QColor(*rgb, 18))
    halo.setColorAt(1.0, QColor(*rgb, 0))
    painter.setBrush(halo)
    painter.drawEllipse(center, radius, radius)
    glow_radius = radius * AURA
    core_glow = QRadialGradient(center, glow_radius)
    core_glow.setColorAt(0.55, QColor(*rgb, 150))
    core_glow.setColorAt(1.0, QColor(*rgb, 0))
    painter.setBrush(core_glow)
    painter.drawEllipse(center, glow_radius, glow_radius)
    painter.setOpacity(1.0)
    # The outer ring's hairline circle does not move.
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(255, 255, 255, 16), 1.0))
    painter.drawEllipse(center, radius * OUTER_RING, radius * OUTER_RING)


def _paint_aura(painter: QPainter, aura_radius: float, color: QColor) -> None:
    center = QPointF(aura_radius, aura_radius)
    aura = QRadialGradient(center, aura_radius)
    aura.setColorAt(0.5, QColor(color.red(), color.green(), color.blue(), 120))
    aura.setColorAt(1.0, QColor(color.red(), color.green(), color.blue(), 0))
    painter.setBrush(aura)
    painter.drawEllipse(center, aura_radius, aura_radius)


def _paint_core(painter: QPainter, box: float, core_radius: float, color: QColor) -> None:
    center = QPointF(box, box)
    focal = QPointF(center.x() - core_radius * 0.3, center.y() - core_radius * 0.35)
    body = QRadialGradient(center, core_radius, focal)
    body.setColorAt(0.0, _mix(color, QColor(255, 255, 255), 0.55))
    body.setColorAt(0.4, color)
    body.setColorAt(0.85, color.darker(260))
    body.setColorAt(1.0, color.darker(420))
    painter.setBrush(body)
    painter.drawEllipse(center, core_radius, core_radius)
    painter.setPen(QPen(QColor(255, 255, 255, 34), 1.0))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawEllipse(center, core_radius, core_radius)
    spec_center = QPointF(center.x() - core_radius * 0.32, center.y() - core_radius * 0.42)
    spec = QRadialGradient(spec_center, core_radius * 0.38)
    spec.setColorAt(0.0, QColor(255, 255, 255, 70))
    spec.setColorAt(1.0, QColor(255, 255, 255, 0))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(spec)
    painter.drawEllipse(spec_center, core_radius * 0.38, core_radius * 0.26)


def _mix(a: QColor, b: QColor, t: float) -> QColor:
    return QColor(
        round(a.red() + (b.red() - a.red()) * t),
        round(a.green() + (b.green() - a.green()) * t),
        round(a.blue() + (b.blue() - a.blue()) * t),
    )
