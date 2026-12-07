"""The card that picks the two JSON configuration files."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, Optional

from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)
from PySide6.QtCore import Signal

HINT = (
    "Both files are validated against a JSON Schema before the run. "
    "The import configuration may only refer to DBMSs declared in the "
    "connection configuration."
)
FIELDS = ("config_path", "dbms_config_path")


class ConfigPanel(QGroupBox):
    """Two rows: import configuration and DBMS configuration."""

    changed = Signal()

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__("Configuration files", parent)
        self.config_edit = QLineEdit(self)
        self.dbms_edit = QLineEdit(self)
        self.error_label = QLabel("", self)
        self.error_label.setObjectName("errorLabel")
        self.error_label.setWordWrap(True)

        hint = QLabel(HINT, self)
        hint.setObjectName("hintLabel")
        hint.setWordWrap(True)

        config_button = QPushButton("Browse…", self)
        dbms_button = QPushButton("Browse…", self)
        config_button.clicked.connect(self._browse_config)
        dbms_button.clicked.connect(self._browse_dbms)

        layout = QGridLayout(self)
        layout.addWidget(QLabel("Import configuration (--config)", self), 0, 0)
        layout.addWidget(self.config_edit, 0, 1)
        layout.addWidget(config_button, 0, 2)
        layout.addWidget(QLabel("DBMS configuration (--dbms-config)", self), 1, 0)
        layout.addWidget(self.dbms_edit, 1, 1)
        layout.addWidget(dbms_button, 1, 2)
        layout.addWidget(hint, 2, 0, 1, 3)
        layout.addWidget(self.error_label, 3, 0, 1, 3)
        layout.setColumnStretch(1, 1)

        self.config_edit.textChanged.connect(self.changed)
        self.dbms_edit.textChanged.connect(self.changed)

        # Injection point, so tests never open a real dialog. Same device as
        # SourcesPanel.choose_files / ConsolePanel.confirm_discard.
        self.choose_file = self._ask_for_file

    # -- reading ----------------------------------------------------------

    def config_path(self) -> Optional[Path]:
        return _as_path(self.config_edit.text())

    def dbms_config_path(self) -> Optional[Path]:
        return _as_path(self.dbms_edit.text())

    # -- writing ----------------------------------------------------------

    def set_paths(self, config: Optional[Path], dbms: Optional[Path]) -> None:
        self.config_edit.setText(str(config) if config else "")
        self.dbms_edit.setText(str(dbms) if dbms else "")

    def set_errors(self, errors: Dict[str, str]) -> None:
        messages = [errors[field] for field in FIELDS if field in errors]
        self.error_label.setText("  ·  ".join(messages))

    # -- internals --------------------------------------------------------

    def _browse_config(self) -> None:
        self._browse(self.config_edit, "Choose the import configuration")

    def _browse_dbms(self) -> None:
        self._browse(self.dbms_edit, "Choose the DBMS configuration")

    def _browse(self, edit: QLineEdit, title: str) -> None:
        start = edit.text() or ""
        chosen = self.choose_file(title, start)
        if not chosen:
            return
        text = str(Path(chosen))
        if text == edit.text():
            # setText() below would be a no-op and emit no textChanged, but
            # the person just confirmed this same file again in "Browse…"
            # (e.g. after fixing it externally): the form must still refresh.
            self.changed.emit()
        else:
            edit.setText(text)

    def _ask_for_file(self, title: str, start: str) -> str:
        chosen, _ = QFileDialog.getOpenFileName(
            self, title, start, "JSON or YAML (*.json *.yaml *.yml);;All files (*)"
        )
        return chosen


def _as_path(text: str) -> Optional[Path]:
    stripped = text.strip()
    return Path(stripped) if stripped else None
