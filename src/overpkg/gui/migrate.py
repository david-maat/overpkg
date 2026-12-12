"""Migrate tab: move a curated tool between managers, and undo past migrations.

Every service call runs off the Qt main thread via `AsyncRunner` (including the synchronous
`journal()` read). Root steps are handled by the service's pkexec helper, so this tab needs
no separate root gate.
"""

from __future__ import annotations

from collections.abc import Callable, Collection

from PySide6.QtCore import Signal
from PySide6.QtGui import QFont
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from overpkg.core.events import Event
from overpkg.core.models import Inventory, JournalEntry, MigrationPlan, MigrationResult
from overpkg.gui.dialogs import ask_review
from overpkg.gui.models import ROW_ROLE, RowTableModel, journal_columns
from overpkg.gui.worker import AsyncRunner
from overpkg.views.migration import (
    JournalRow,
    MigrateCandidate,
    MigrationPlanRow,
    migration_candidates,
    migration_result_summary,
    migration_review_text,
    undo_review_text,
)
from overpkg.views.plans import OperationGuard, describe_error, event_line
from overpkg.views.service import ServiceAPI

type ConfirmFn = Callable[[QWidget | None, str, str, bool], bool]


class MigrateTab(QWidget):
    """Picker for curated tool migrations, live event log, and rollback journal."""

    status_message = Signal(str)  # one-line status for the window's status bar
    changed = Signal()  # emitted after a migration or rollback finishes (success or error)

    def __init__(
        self,
        service: ServiceAPI,
        runner: AsyncRunner,
        parent: QWidget | None = None,
        *,
        guard: OperationGuard | None = None,
    ) -> None:
        super().__init__(parent)
        self.service = service
        self.runner = runner
        self.guard = guard if guard is not None else OperationGuard()
        self.confirm: ConfirmFn = ask_review
        self.last_result: MigrationResult | None = None
        self._busy = False
        self._journal: dict[int, JournalEntry] = {}

        self.tool_combo = QComboBox()
        self.tool_combo.setObjectName("tool_combo")
        self.target_combo = QComboBox()
        self.target_combo.setObjectName("target_combo")
        self.plan_button = QPushButton("Plan migration…")
        self.plan_button.setObjectName("plan_button")

        self.migrate_log = QPlainTextEdit()
        self.migrate_log.setObjectName("migrate_log")
        self.migrate_log.setReadOnly(True)
        self.migrate_log.setFont(QFont("monospace"))

        self.journal_model: RowTableModel[JournalRow] = RowTableModel(
            journal_columns(), parent=self
        )
        self.journal_view = QTableView()
        self.journal_view.setObjectName("journal_view")
        self.journal_view.setModel(self.journal_model)
        self.journal_view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.journal_view.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.journal_view.horizontalHeader().setStretchLastSection(True)

        self.undo_button = QPushButton("Undo selected")
        self.undo_button.setObjectName("undo_button")

        self._build_layout()
        self._connect_signals()
        self._update_buttons()

    def _build_layout(self) -> None:
        """Assemble the picker bar, log view, journal table, and undo button."""
        layout = QVBoxLayout(self)

        picker = QHBoxLayout()
        picker.addWidget(self.tool_combo, stretch=1)
        picker.addWidget(QLabel("to"))
        picker.addWidget(self.target_combo)
        picker.addWidget(self.plan_button)
        layout.addLayout(picker)

        layout.addWidget(self.migrate_log, stretch=1)

        journal_label = QLabel("Journal")
        journal_label.setObjectName("journal_label")
        layout.addWidget(journal_label)
        layout.addWidget(self.journal_view, stretch=1)

        footer = QHBoxLayout()
        footer.addStretch(1)
        footer.addWidget(self.undo_button)
        layout.addLayout(footer)

    def _connect_signals(self) -> None:
        self.tool_combo.currentIndexChanged.connect(self._on_tool_changed)
        self.plan_button.clicked.connect(self.plan)
        self.undo_button.clicked.connect(self.undo)
        sel = self.journal_view.selectionModel()
        if sel is not None:
            sel.selectionChanged.connect(self._update_buttons)
        self.guard.subscribe(self._on_guard_changed)

    def _on_guard_changed(self) -> None:
        if isValid(self):
            self._update_buttons()

    def load(self, inventory: Inventory, available: Collection[str]) -> None:
        """Refill the tool picker from a fresh inventory and reload the journal."""
        candidates = migration_candidates(inventory.packages, available=available)
        self._fill_candidates(candidates)
        self.reload_journal()

    def reload_journal(self) -> None:
        """Read the migration journal off the GUI thread and refresh the table."""
        self.runner.call(
            lambda: self.service.journal(),
            self._on_journal_loaded,
            self._on_journal_error,
        )

    def log_event(self, event: Event) -> None:
        """Called by the window for every service event; logs it while a migration runs."""
        if self._busy and isValid(self):
            self._log(event_line(event))

    def plan(self) -> None:
        """Plan the selected migration, confirm it, and execute it."""
        candidate = self._current_candidate()
        target = self.target_combo.currentText()
        if candidate is None or not target:
            return
        token = self.guard.acquire("migrate")
        if token is None:
            self.status_message.emit(self.guard.reason)
            return
        tool = candidate.tool
        try:
            self.runner.submit(
                lambda: self.service.plan_migration(tool, target),
                lambda mplan: self._on_plan_ready(mplan, token),
                lambda exc: self._on_plan_error(exc, token),
            )
        except Exception:
            self.guard.release(token)
            raise

    def undo(self) -> None:
        """Confirm and roll back the selected journal entry."""
        row = self._selected_journal_row()
        if row is None or not row.can_undo:
            return
        token = self.guard.acquire("undo")
        if token is None:
            self.status_message.emit(self.guard.reason)
            return
        submitted = False
        try:
            entry = self._journal.get(row.id)
            prompt = undo_review_text(entry) if entry is not None else f"Undo {row.tool}?"
            if not self.confirm(self, f"Undo migration #{row.id}", prompt, True):
                self._log("Cancelled.")
                return
            self._busy = True
            journal_id = row.id
            self.runner.submit(
                lambda: self.service.rollback(journal_id),
                lambda result: self._on_action_done(result, token),
                lambda exc: self._on_action_error(exc, token),
            )
            submitted = True
        finally:
            if not submitted:
                self._busy = False
                self.guard.release(token)

    def _fill_candidates(self, candidates: list[MigrateCandidate]) -> None:
        self.tool_combo.blockSignals(True)
        try:
            self.tool_combo.clear()
            if candidates:
                for candidate in candidates:
                    self.tool_combo.addItem(candidate.label, candidate)
            else:
                self.tool_combo.addItem("No curated tools to migrate", None)
        finally:
            self.tool_combo.blockSignals(False)
        self._on_tool_changed(self.tool_combo.currentIndex())

    def _on_tool_changed(self, _index: int) -> None:
        self.target_combo.clear()
        candidate = self._current_candidate()
        if candidate is not None:
            for target in candidate.targets:
                self.target_combo.addItem(target)
        self._update_buttons()

    def _on_journal_loaded(self, entries: list[JournalEntry]) -> None:
        if not isValid(self):
            return
        self._journal = {entry.id: entry for entry in entries}
        self.journal_model.set_rows([JournalRow.from_entry(entry) for entry in entries])
        self._update_buttons()

    def _on_journal_error(self, exc: BaseException) -> None:
        if not isValid(self):
            return
        self._log(f"Cannot read the journal: {describe_error(exc)}")

    def _on_plan_ready(self, mplan: MigrationPlan, token: int) -> None:
        submitted = False
        try:
            if not isValid(self):
                return
            row = MigrationPlanRow.from_plan(mplan)
            body = migration_review_text(row)
            if not self.confirm(self, f"Migrate {mplan.tool}", body, row.ok):
                self._log("Cancelled.")
                return
            self._busy = True
            self.runner.submit(
                lambda: self.service.migrate(mplan),
                lambda result: self._on_action_done(result, token),
                lambda exc: self._on_action_error(exc, token),
            )
            submitted = True
        finally:
            if not submitted:
                self._busy = False
                self.guard.release(token)

    def _on_plan_error(self, exc: BaseException, token: int) -> None:
        try:
            if not isValid(self):
                return
            msg = f"Cannot migrate: {describe_error(exc)}"
            self._log(msg)
            self.status_message.emit(msg.splitlines()[0] if msg else "")
        finally:
            self.guard.release(token)

    def _on_action_done(self, result: MigrationResult, token: int) -> None:
        try:
            if not isValid(self):
                return
            self._busy = False
            summary = migration_result_summary(result)
            self._log(summary)
            first_line = summary.splitlines()[0] if summary else ""
            self.status_message.emit(first_line)
            self.last_result = result
            self.reload_journal()
            self.changed.emit()
        finally:
            self.guard.release(token)

    def _on_action_error(self, exc: BaseException, token: int) -> None:
        try:
            if not isValid(self):
                return
            self._busy = False
            msg = f"Error: {describe_error(exc)}"
            self._log(msg)
            first_line = msg.splitlines()[0] if msg else ""
            self.status_message.emit(first_line)
            self.changed.emit()
        finally:
            self.guard.release(token)

    def _current_candidate(self) -> MigrateCandidate | None:
        data = self.tool_combo.currentData()
        return data if isinstance(data, MigrateCandidate) else None

    def _selected_journal_row(self) -> JournalRow | None:
        sel = self.journal_view.selectionModel()
        if sel is None:
            return None
        indexes = sel.selectedRows() or sel.selectedIndexes()
        if not indexes:
            return None
        row = indexes[0].data(ROW_ROLE)
        return row if isinstance(row, JournalRow) else None

    def _update_buttons(self) -> None:
        idle = not self.guard.busy
        reason = self.guard.reason
        has_candidate = self._current_candidate() is not None
        has_target = self.target_combo.count() > 0
        self.tool_combo.setEnabled(idle and has_candidate)
        self.target_combo.setEnabled(idle and has_candidate and has_target)
        self.plan_button.setEnabled(idle and has_candidate and has_target)
        self.plan_button.setToolTip(reason)
        selected = self._selected_journal_row()
        self.undo_button.setEnabled(idle and selected is not None and selected.can_undo)
        self.undo_button.setToolTip(reason)

    def _log(self, line: str) -> None:
        self.migrate_log.appendPlainText(line)
