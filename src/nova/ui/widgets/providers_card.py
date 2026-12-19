"""The AI services section of the Settings page (M7.5, ADR-0009).

One row per AI service NOVA knows: switch it on or off, move it up or down in the
order NOVA asks them, save or remove its key, choose a model and check the key with
one request. Every change goes through the backend (saved in NOVA's database; keys in
Windows Credential Manager only) and says what happened. The key field is a password
field: what is typed is never shown, copied, logged or read back, and it is emptied
after every save attempt.
"""

from __future__ import annotations

from collections.abc import Callable

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nova.ui import theme
from nova.ui.contracts import ActionResult, Backend, ProvidersView, ProviderView
from nova.ui.viewmodels import providers as vm
from nova.ui.widgets.announce import announce
from nova.ui.widgets.controls import ToggleSwitch


def _label(text: str, parent: QWidget, role: str | None = None) -> QLabel:
    label = QLabel(text, parent)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    if role:
        label.setProperty("role", role)
    return label


class KeyField(QLineEdit):
    """A password field for an API key: masked, no copy or drag, no context menu."""

    def __init__(self, name: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setEchoMode(QLineEdit.EchoMode.Password)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
        self.setDragEnabled(False)
        self.setPlaceholderText("Paste the API key")
        self.setAccessibleName(f"{name} API key")
        self.setAccessibleDescription("Hidden while you type. Saved only in Credential Manager.")
        self.setMaxLength(4096)

    def take(self) -> str:
        """The typed key, and the field emptied."""
        value = self.text()
        self.clear()
        return value


class ProviderRow(QWidget):
    def __init__(self, provider: ProviderView, section: ProvidersSection) -> None:
        super().__init__(section)
        self.provider_id = provider.provider_id
        self._section = section
        name = provider.display_name
        self.setAccessibleName(name)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 10, 0, 6)
        layout.setSpacing(6)

        top = QHBoxLayout()
        self.name = QLabel(name, self)
        self.name.setFont(theme.display_font(12, bold=True))
        self.switch = ToggleSwitch(f"Use {name}", self)
        self.up_button = QPushButton("Move up", self)
        self.up_button.setAccessibleName(f"Ask {name} earlier")
        self.down_button = QPushButton("Move down", self)
        self.down_button.setAccessibleName(f"Ask {name} later")
        top.addWidget(self.name, 1)
        top.addWidget(self.up_button)
        top.addWidget(self.down_button)
        top.addWidget(self.switch)
        layout.addLayout(top)
        self.status = _label("", self, "muted")
        self.status.setAccessibleName(f"{name} status")
        layout.addWidget(self.status)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        self.key_field = KeyField(name, self)
        self.save_key_button = QPushButton("Save key", self)
        self.save_key_button.setAccessibleName(f"Save the {name} key")
        self.remove_key_button = QPushButton("Remove key", self)
        self.remove_key_button.setAccessibleName(f"Remove the {name} key")
        self.check_button = QPushButton("Check key", self)
        self.check_button.setAccessibleName(f"Check the {name} key")
        self.check_button.setAccessibleDescription("Sends one small request to the service.")
        grid.addWidget(self.key_field, 0, 0)
        grid.addWidget(self.save_key_button, 0, 1)
        grid.addWidget(self.remove_key_button, 0, 2)
        grid.addWidget(self.check_button, 0, 3)
        self.model_field = QLineEdit(self)
        self.model_field.setAccessibleName(f"{name} model")
        self.model_field.setMaxLength(200)
        self.save_model_button = QPushButton("Save model", self)
        self.save_model_button.setAccessibleName(f"Save the {name} model")
        grid.addWidget(self.model_field, 1, 0)
        grid.addWidget(self.save_model_button, 1, 1)
        grid.setColumnStretch(0, 1)
        layout.addLayout(grid)
        self.key_status = _label("", self, "faint")
        self.key_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.check_result = _label("", self, "faint")
        self.check_result.setAccessibleName(f"{name} check result")
        self.privacy = _label(provider.privacy_note, self, "faint")
        self.message = _label("", self, "notice")
        self.message.setAccessibleName(f"{name} message")
        self.message.hide()
        for widget in (self.key_status, self.check_result, self.privacy, self.message):
            layout.addWidget(widget)

        self.switch.toggled_by_user.connect(self._on_switch)
        self.up_button.clicked.connect(lambda: self._section.move_provider(self.provider_id, -1))
        self.down_button.clicked.connect(lambda: self._section.move_provider(self.provider_id, 1))
        self.save_key_button.clicked.connect(self._on_save_key)
        self.key_field.returnPressed.connect(self._on_save_key)
        self.remove_key_button.clicked.connect(
            lambda: self._section.run(self, lambda b: b.remove_provider_key(self.provider_id))
        )
        self.check_button.clicked.connect(
            lambda: self._section.run(self, lambda b: b.check_provider(self.provider_id))
        )
        self.save_model_button.clicked.connect(self._on_save_model)
        self.model_field.returnPressed.connect(self._on_save_model)
        self.show_provider(provider, ProvidersView((), False, True, "", "default"))

    def show_provider(self, provider: ProviderView, view: ProvidersView) -> None:
        self.switch.set_value(provider.in_use)
        self.status.setText(vm.status_text(provider))
        order = vm.in_use_order(view)
        self.up_button.setEnabled(vm.moved(view, provider.provider_id, -1) is not None)
        self.down_button.setEnabled(vm.moved(view, provider.provider_id, 1) is not None)
        self.up_button.setVisible(len(order) > 1 and provider.in_use)
        self.down_button.setVisible(len(order) > 1 and provider.in_use)
        keys = view.keys_available
        self.key_field.setEnabled(keys)
        self.save_key_button.setEnabled(keys)
        self.remove_key_button.setEnabled(keys and provider.key_saved)
        self.check_button.setEnabled(provider.key_saved and not view.local_only)
        self.key_status.setText(vm.key_text(provider, keys))
        self.model_field.setPlaceholderText(f"Default: {provider.default_model}")
        if not self.model_field.hasFocus() and not self.model_field.isModified():
            self.model_field.setText(provider.model)
        self.check_result.setText(provider.last_check)
        self.check_result.setVisible(bool(provider.last_check))

    def show_message(self, result: ActionResult) -> None:
        self.message.setText(result.message)
        self.message.setProperty("role", "notice" if result.ok else "error")
        self.message.style().unpolish(self.message)
        self.message.style().polish(self.message)
        self.message.setVisible(bool(result.message))

    def _on_switch(self, on: bool) -> None:
        self._section.set_enabled(self.provider_id, on)

    def _on_save_key(self) -> None:
        key = self.key_field.take()  # emptied whatever happens next
        self._section.run(self, lambda b: b.save_provider_key(self.provider_id, key))

    def _on_save_model(self) -> None:
        model = self.model_field.text()
        self.model_field.setModified(False)
        self._section.run(self, lambda b: b.set_provider_model(self.provider_id, model))


class ProvidersSection(QWidget):
    """Everything inside the "AI services" card."""

    def __init__(self, backend: Backend, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._backend = backend
        self.setAccessibleName("AI services")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        layout.addWidget(_label(vm.INTRO, self, "faint"))
        layout.addWidget(_label(vm.KEYS_NOTE, self, "faint"))
        self.local_only = _label(vm.LOCAL_ONLY_NOTE, self, "notice")
        self.keys_problem = _label("", self, "error")
        self.problems = _label("", self, "error")
        self.problems.setAccessibleName("AI service problems")
        source_row = QHBoxLayout()
        self.source = _label("", self, "muted")
        self.reset_button = QPushButton("Reset to config", self)
        self.reset_button.setAccessibleName("Reset AI services to config.toml")
        self.reset_button.clicked.connect(self._on_reset)
        source_row.addWidget(self.source, 1)
        source_row.addWidget(self.reset_button, 0, Qt.AlignmentFlag.AlignTop)
        for widget in (self.local_only, self.keys_problem, self.problems):
            layout.addWidget(widget)
        layout.addLayout(source_row)
        self.reset_message = _label("", self, "notice")
        self.reset_message.hide()
        layout.addWidget(self.reset_message)
        self._view = backend.providers()
        self.rows: dict[str, ProviderRow] = {}
        for provider in self._view.providers:
            row = ProviderRow(provider, self)
            self.rows[provider.provider_id] = row
            layout.addWidget(row)
        self.refresh()

    @property
    def view(self) -> ProvidersView:
        return self._view

    def refresh(self) -> None:
        """Show the backend's current view (called with every status update)."""
        view = self._backend.providers()
        self._view = view
        self.local_only.setVisible(view.local_only)
        self.keys_problem.setText(
            f"Keys cannot be saved: {view.keys_unavailable_reason}"
            if not view.keys_available
            else ""
        )
        self.keys_problem.setVisible(not view.keys_available)
        self.problems.setText(" ".join(view.problems))
        self.problems.setVisible(bool(view.problems))
        self.source.setText(vm.SOURCE_TEXT.get(view.source, ""))
        self.reset_button.setEnabled(view.source == "saved")
        for provider in view.providers:
            row = self.rows.get(provider.provider_id)
            if row is not None:
                row.show_provider(provider, view)

    def set_enabled(self, provider_id: str, on: bool) -> None:
        order = vm.with_enabled(self._view, provider_id, on)
        self.run(self.rows[provider_id], lambda b: b.set_provider_order(order))

    def move_provider(self, provider_id: str, step: int) -> None:
        order = vm.moved(self._view, provider_id, step)
        if order is not None:
            self.run(self.rows[provider_id], lambda b: b.set_provider_order(order))

    def run(self, row: ProviderRow, action: Callable[[Backend], ActionResult]) -> None:
        """Run a backend command for ``row``, show and announce what happened."""
        try:
            result = action(self._backend)
        except Exception:  # the backend never raises; the window must not die anyway
            result = ActionResult(False, "Something went wrong; nothing was changed.")
        row.show_message(result)
        announce(row.message, result.message, assertive=not result.ok)
        self.refresh()

    def _on_reset(self) -> None:
        result = self._backend.reset_providers()
        self.reset_message.setText(result.message)
        self.reset_message.setVisible(True)
        announce(self.reset_message, result.message, assertive=not result.ok)
        self.refresh()
