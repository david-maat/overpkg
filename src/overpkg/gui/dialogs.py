"""Dialogs shared by the main window and the migrate tab."""

from __future__ import annotations

from typing import override

from PySide6.QtGui import QCloseEvent, QFont
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
    QWidget,
)


def _mono_text(text: str) -> QPlainTextEdit:
    view = QPlainTextEdit(text)
    view.setReadOnly(True)
    view.setFont(QFont("monospace"))
    view.setMinimumSize(640, 280)
    return view


class ReviewDialog(QDialog):
    """Show a plan as text and ask for confirmation. `exec()` returns Accepted on confirm."""

    def __init__(
        self, title: str, body: str, *, can_confirm: bool = True, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(title))
        layout.addWidget(_mono_text(body))
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        ok = buttons.button(QDialogButtonBox.StandardButton.Ok)
        ok.setText("Confirm")
        ok.setEnabled(can_confirm)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)


def ask_review(parent: QWidget | None, title: str, body: str, can_confirm: bool) -> bool:
    """Default confirm hook. Tests replace the window's `confirm` attribute instead."""
    dialog = ReviewDialog(title, body, can_confirm=can_confirm, parent=parent)
    return dialog.exec() == QDialog.DialogCode.Accepted


class ProgressDialog(QDialog):
    """A live log fed by service events. It cannot be closed (Close button, Escape or the
    window manager) until `finish` is called, so the result is never sent to a hidden
    dialog."""

    def __init__(self, title: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        self.status = QLabel("Running...")
        layout.addWidget(self.status)
        self.log = _mono_text("")
        layout.addWidget(self.log)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        self.buttons.rejected.connect(self.reject)
        self.buttons.setEnabled(False)
        layout.addWidget(self.buttons)
        self.finished_running = False

    def append(self, line: str) -> None:
        self.log.appendPlainText(line)

    def finish(self, summary: str) -> None:
        self.status.setText(summary)
        self.append(summary)
        self.finished_running = True
        self.buttons.setEnabled(True)

    @override
    def reject(self) -> None:
        """Escape and the Close button: ignored while the operation runs."""
        if self.finished_running:
            super().reject()

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.finished_running:
            super().closeEvent(event)
        else:
            event.ignore()

    @property
    def text(self) -> str:
        return self.log.toPlainText()
