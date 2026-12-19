"""The Settings page (M4.8, M7.5).

Six cards: Appearance, Animation and Accessibility, System Preferences, AI services,
Configuration (read-only) and Privacy and Connectivity. ``reduce_motion`` and
``tray_icon`` go through ``Backend.save_preferences`` (validated, saved in NOVA's
database under ``ui:`` keys); the AI services card has its own commands
(``providers_card``). A refused or failed save keeps the previous value,
puts the control back and says why; the window never crashes over a setting.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from nova.ui import theme
from nova.ui.contracts import (
    Backend,
    ConfigurationView,
    PreferenceState,
    SaveResult,
    StatusSnapshot,
)
from nova.ui.theme import TOKENS, scroll_focus_style
from nova.ui.tray import Tray
from nova.ui.viewmodels import settings as vm
from nova.ui.viewmodels.status_panel import status_panel_model
from nova.ui.widgets.announce import announce
from nova.ui.widgets.controls import Badge, SegmentedControl, ToggleSwitch
from nova.ui.widgets.glass import GlassPanel
from nova.ui.widgets.providers_card import ProvidersSection

logger = logging.getLogger("nova.ui")
COLUMN_MAX = 820


def _label(text: str, parent: QWidget, role: str | None = None, *, wrap: bool = True) -> QLabel:
    label = QLabel(text, parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(wrap)
    if role:
        label.setProperty("role", role)
    return label


class Card(GlassPanel):
    """A titled section with an optional badge."""

    def __init__(
        self, title: str, parent: QWidget, *, badge: vm.Availability | None = None
    ) -> None:
        super().__init__(parent)
        self.setAccessibleName(title)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 20, 24, 22)
        self.body.setSpacing(14)
        head = QHBoxLayout()
        self.title = QLabel(title, self)
        self.title.setFont(theme.display_font(13, bold=True))
        head.addWidget(self.title)
        head.addStretch(1)
        if badge is not None:
            head.addWidget(Badge(badge, self))
        self.body.addLayout(head)


class InfoRowWidget(QWidget):
    def __init__(self, row: vm.InfoRow, parent: QWidget) -> None:
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(2)
        self.label = _label(row.label, self)
        self.value = _label(row.value, self, "muted")
        self.badge = Badge(row.availability, self)
        grid.addWidget(self.label, 0, 0)
        grid.addWidget(self.badge, 0, 2, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.value, 1, 0, 1, 2)
        if row.detail:
            grid.addWidget(_label(row.detail, self, "faint"), 2, 0, 1, 2)
        grid.setColumnStretch(1, 1)
        accessible = f"{row.label}: {row.value}. {row.availability.value}."
        self.setAccessibleName(f"{accessible} {row.detail}".strip())


class PreferenceRow(QWidget):
    """A preference: name, control, what it does now, where the value comes from, and a
    message line for a refused or failed save."""

    def __init__(self, title: str, control: QWidget, parent: QWidget) -> None:
        super().__init__(parent)
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(16)
        grid.setVerticalSpacing(4)
        self.title = _label(title, self)
        self.title.setFont(theme.display_font(11))
        self.summary = _label("", self, "muted")
        self.source = _label("", self, "faint")
        self.message = _label("", self, "error")
        self.message.hide()
        grid.addWidget(self.title, 0, 0)
        grid.addWidget(control, 0, 1, 2, 1, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop)
        grid.addWidget(self.summary, 1, 0)
        grid.addWidget(self.source, 2, 0)
        grid.addWidget(self.message, 3, 0, 1, 2)
        grid.setColumnStretch(0, 1)

    def show_message(self, text: str) -> None:
        self.message.setText(text)
        self.message.setVisible(bool(text))


class SettingsPage(QWidget):
    """``preferences_changed`` carries the new ``UiPreferences`` after a successful save
    (the window then applies motion and the tray icon)."""

    preferences_changed = Signal(object)

    def __init__(self, backend: Backend, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._backend = backend
        self._system_reduced = False
        self.setAccessibleName("Settings")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        self.scroller = QScrollArea(self)
        self.scroller.setWidgetResizable(True)
        self.scroller.setFrameShape(QFrame.Shape.NoFrame)
        self.scroller.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroller.viewport().setAutoFillBackground(True)
        self.scroller.setStyleSheet(
            f"QScrollArea, QScrollArea > QWidget > QWidget#settingsBody "
            f"{{ background: {TOKENS.background}; }}" + scroll_focus_style()
        )
        self.scroller.setFocusPolicy(Qt.FocusPolicy.TabFocus)  # arrows, Page Up/Down scroll
        self.scroller.setAccessibleName("Settings sections")
        self.scroller.verticalScrollBar().setSingleStep(24)
        body = QWidget()
        body.setObjectName("settingsBody")
        row = QHBoxLayout(body)
        row.setContentsMargins(0, 8, 8, 24)
        self.column = QWidget(body)
        self.column.setMaximumWidth(COLUMN_MAX)
        self.column.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self._cards = QVBoxLayout(self.column)
        self._cards.setContentsMargins(0, 0, 0, 0)
        self._cards.setSpacing(18)
        row.addStretch(0)
        row.addWidget(self.column, 1)
        row.addStretch(0)
        self.scroller.setWidget(body)
        outer.addWidget(self.scroller)

        self._build_appearance()
        self._build_motion()
        self._build_system()
        self._build_ai(backend)
        self._build_configuration(backend.configuration())
        self._build_privacy()
        self._cards.addStretch(1)
        self.show_state(backend.preference_state())

    # ------------------------------------------------------------------ cards

    def _info(self, card: Card, rows: tuple[vm.InfoRow, ...]) -> None:
        for row in rows:
            card.body.addWidget(InfoRowWidget(row, card))

    def _build_appearance(self) -> None:
        card = Card("Appearance", self.column)
        card.body.addWidget(
            _label(
                "NOVA has one look in this version; there is nothing to change here.", card, "faint"
            )
        )
        self._info(card, vm.APPEARANCE)
        self._cards.addWidget(card)

    def _build_motion(self) -> None:
        card = Card("Animation and Accessibility", self.column)
        self.motion = SegmentedControl("Reduce motion", vm.REDUCE_MOTION_OPTIONS, card)
        self.motion_row = PreferenceRow("Reduce motion", self.motion, card)
        self.motion.changed.connect(self._on_motion)
        card.body.addWidget(self.motion_row)
        card.body.addWidget(_label("Keyboard", card, "muted"))
        self._info(card, vm.KEYBOARD)
        self._cards.addWidget(card)

    def _build_system(self) -> None:
        card = Card("System Preferences", self.column)
        self.tray_available = Tray.available()
        self.tray = ToggleSwitch("Tray icon", card)
        self.tray_row = PreferenceRow("Tray icon", self.tray, card)
        self.tray.toggled_by_user.connect(self._on_tray)
        card.body.addWidget(self.tray_row)
        self._info(card, vm.WINDOW)
        # Saved choices that could not be used (unreadable or invalid), said plainly.
        self.problems = _label("", card, "error")
        self.problems.setAccessibleName("Preference problems")
        self.problems.hide()
        card.body.addWidget(self.problems)
        reset_row = QHBoxLayout()
        reset_row.addWidget(_label(vm.RESET_HELP, card, "faint"), 1)
        self.reset_button = QPushButton("Reset to config", card)
        self.reset_button.setAccessibleName("Reset preferences to config.toml or the defaults")
        self.reset_button.clicked.connect(self._on_reset)
        reset_row.addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignTop)
        card.body.addLayout(reset_row)
        self._cards.addWidget(card)

    def _build_ai(self, backend: Backend) -> None:
        card = Card("AI services", self.column)
        self.ai_card = card
        self.providers = ProvidersSection(backend, card)
        card.body.addWidget(self.providers)
        self._cards.addWidget(card)

    def _build_configuration(self, view: ConfigurationView) -> None:
        card = Card("Configuration", self.column, badge=vm.Availability.READ_ONLY)
        self.configuration_card = card
        present = "found" if view.config_file_present else "not present: built-in defaults"
        card.body.addWidget(
            _label(
                "The configuration NOVA started with. Change it by editing config.toml "
                "(see config/config.example.toml) and restarting NOVA.",
                card,
                "faint",
            )
        )
        self.config_file = _label(
            f"config.toml: {view.config_file or 'unknown'} ({present})", card, "muted"
        )
        self.config_file.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        card.body.addWidget(self.config_file)
        sources = ", ".join(view.sources) or "defaults"
        card.body.addWidget(_label(f"Loaded from: {sources}", card, "faint"))
        for problem in view.problems:
            card.body.addWidget(_label(problem, card, "error"))
        grid_host = QWidget(card)
        grid = QGridLayout(grid_host)
        grid.setContentsMargins(0, 4, 0, 0)
        grid.setHorizontalSpacing(18)
        grid.setVerticalSpacing(5)
        line = 0
        self.config_values: dict[str, QLabel] = {}
        for section in view.sections:
            heading = _label(f"[{section.name}]", grid_host, "faint", wrap=False)
            heading.setContentsMargins(0, 8 if line else 0, 0, 0)
            grid.addWidget(heading, line, 0, 1, 2)
            line += 1
            for entry in section.entries:
                key = _label(entry.key, grid_host, "muted", wrap=False)
                value = _label(entry.value, grid_host)
                value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
                value.setAccessibleName(f"{section.name}.{entry.key}: {entry.value}")
                grid.addWidget(key, line, 0)
                grid.addWidget(value, line, 1)
                self.config_values[f"{section.name}.{entry.key}"] = value
                line += 1
        grid.setColumnStretch(1, 1)
        card.body.addWidget(grid_host)
        self._cards.addWidget(card)

    def _build_privacy(self) -> None:
        card = Card("Privacy and Connectivity", self.column)
        card.body.addWidget(
            _label(
                "Information only. AI services are set up in the AI services card above.",
                card,
                "faint",
            )
        )
        live = QWidget(card)
        grid = QGridLayout(live)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        self.network_value = _label("", live)
        self.network_detail = _label("", live, "faint")
        self.privacy_value = _label("", live)
        self.privacy_detail = _label("", live, "faint")
        grid.addWidget(_label("Network", live, wrap=False), 0, 0)
        grid.addWidget(self.network_value, 0, 1)
        grid.addWidget(self.network_detail, 1, 1)
        grid.addWidget(_label("Privacy", live, wrap=False), 2, 0)
        grid.addWidget(self.privacy_value, 2, 1)
        grid.addWidget(self.privacy_detail, 3, 1)
        grid.setColumnStretch(1, 1)
        card.body.addWidget(live)
        self._info(card, vm.PRIVACY_FIXED)
        card.body.addWidget(_label("Reserved for later milestones", card, "muted"))
        self._info(card, vm.LATER)
        self._cards.addWidget(card)
        self.apply_status(None)

    # ------------------------------------------------------------------ state

    def focus_first(self, reason: Qt.FocusReason) -> None:
        """Focus the selected reduce-motion choice (the first setting on the page)."""
        self.motion.segments[self.motion.value].setFocus(reason)
        self.scroller.ensureWidgetVisible(self.motion)

    @property
    def state(self) -> PreferenceState:
        return self._state

    def show_state(self, state: PreferenceState) -> None:
        self._state = state
        prefs = state.preferences
        self.motion.set_value(prefs.reduce_motion)
        self.motion_row.summary.setText(
            vm.motion_summary(prefs.reduce_motion, self._system_reduced)
        )
        self.motion_row.source.setText(vm.source_text(state.reduce_motion_source))
        self.tray.set_value(prefs.tray_icon)
        self.tray.setEnabled(self.tray_available)
        self.tray_row.summary.setText(vm.tray_summary(prefs.tray_icon, self.tray_available))
        self.tray_row.source.setText(vm.source_text(state.tray_icon_source))
        self.reset_button.setEnabled(
            "saved" in (state.reduce_motion_source, state.tray_icon_source)
        )
        self.problems.setText(" ".join(state.problems))
        self.problems.setVisible(bool(state.problems))

    def set_system_motion(self, system_prefers_reduced: bool) -> None:
        """Windows' animation setting (read again when the window is activated)."""
        self._system_reduced = system_prefers_reduced
        choice = self._state.preferences.reduce_motion
        self.motion_row.summary.setText(vm.motion_summary(choice, system_prefers_reduced))

    def apply_status(self, snapshot: StatusSnapshot | None) -> None:
        """The live network and privacy state, the same words as the status panel."""
        self.providers.refresh()
        model = status_panel_model(snapshot)
        network, privacy = model.row("network"), model.row("privacy")
        for label, text in (
            (self.network_value, network.value),
            (self.network_detail, network.detail),
            (self.privacy_value, privacy.value),
            (self.privacy_detail, privacy.detail),
        ):
            if label.text() != text:
                label.setText(text)

    # ------------------------------------------------------------------ changes

    def _on_motion(self, value: str) -> None:
        if value == self._state.preferences.reduce_motion:
            return
        prefs = replace(self._state.preferences, reduce_motion=value)  # type: ignore[arg-type]
        self._save(lambda: self._backend.save_preferences(prefs), self.motion_row)

    def _on_tray(self, value: bool) -> None:
        prefs = replace(self._state.preferences, tray_icon=value)
        self._save(lambda: self._backend.save_preferences(prefs), self.tray_row)

    def _on_reset(self) -> None:
        self._save(self._backend.reset_preferences, self.tray_row)

    def _save(self, action: Callable[[], SaveResult], row: PreferenceRow) -> None:
        before = self._state.preferences
        try:
            result = action()
        except Exception:  # the backend never raises; the window must not die anyway
            logger.exception("A preference change failed unexpectedly")
            self.show_state(self._state)
            row.show_message(vm.UNEXPECTED_ERROR)
            announce(self, vm.UNEXPECTED_ERROR, assertive=True)
            return
        self.show_state(result.state)  # on failure: the previous value, control put back
        row.show_message("" if result.ok else result.message)
        announce(self, result.message, assertive=not result.ok)
        if result.state.preferences != before:
            self.preferences_changed.emit(result.state.preferences)
