"""PySide6 main window for overpkg.

Layout: a central `QTabWidget` with four tabs — Packages (searchable/filterable table),
Updates (checkable table with upgrade workflow), Duplicates (PATH shadow tree), and
Migrate (delegated to `overpkg.gui.migrate.MigrateTab`) — plus a File menu, toolbar and
status bar.

All `ServiceAPI` work runs off the Qt main thread through `AsyncRunner` (see
`overpkg.gui.worker`), and progress events arrive on the GUI thread via `EventBridge`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import override

from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence, QStandardItem, QStandardItemModel
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QTableView,
    QTabWidget,
    QTreeView,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from overpkg.core.events import Event
from overpkg.core.models import (
    AdapterFailure,
    ExecutionReport,
    Inventory,
    OutdatedReport,
    PathResolution,
    Plan,
    Update,
)
from overpkg.gui import ServiceFactory
from overpkg.gui.dialogs import ProgressDialog, ask_review
from overpkg.gui.migrate import MigrateTab
from overpkg.gui.models import RowFilterProxy, RowTableModel, package_columns, update_columns
from overpkg.gui.worker import AsyncRunner, EventBridge
from overpkg.views.plans import (
    OperationGuard,
    PlanRow,
    ResultRow,
    UpdateChoice,
    describe_error,
    event_line,
    report_summary,
    result_rows,
    upgrade_review_text,
)
from overpkg.views.rows import DupeRow, PackageRow
from overpkg.views.service import ServiceAPI

type ConfirmFn = Callable[[QWidget | None, str, str, bool], bool]


@dataclass(frozen=True, slots=True)
class _Snapshot:
    inventory: Inventory
    available: list[str]
    dupes: list[PathResolution]
    outdated: OutdatedReport


def _dedupe_failures(
    *groups: Sequence[AdapterFailure],
) -> list[AdapterFailure]:
    """Combine failure lists and remove duplicates by (manager, error), preserving order."""
    seen: set[tuple[str, str]] = set()
    out: list[AdapterFailure] = []
    for group in groups:
        for failure in group:
            key = (failure.manager, failure.error)
            if key not in seen:
                seen.add(key)
                out.append(failure)
    return out


def _status_text(packages: int, updates: int, failures: Sequence[AdapterFailure]) -> str:
    """Format the summary line shown in the status bar after a refresh."""
    text = f"{packages} packages, {updates} updates"
    if failures:
        failed = ", ".join(f"{f.manager} ({f.error})" for f in failures)
        text += f" — Failed: {failed}"
    return text


def _result_line(row: ResultRow) -> str:
    """Format one executed or skipped step for the progress dialog log."""
    detail = f": {row.detail}" if row.detail else ""
    return f"{row.index}. [{row.status}] {row.op} {row.name} ({row.manager}){detail}"


def _configure_table(view: QTableView) -> None:
    """Apply consistent read-only row-selection and sorting defaults to a table view."""
    view.setSortingEnabled(True)
    # Enabling sorting applies the header's default indicator (descending); start A→Z.
    view.sortByColumn(0, Qt.SortOrder.AscendingOrder)
    view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    view.setAlternatingRowColors(True)
    view.verticalHeader().setVisible(False)
    view.horizontalHeader().setStretchLastSection(True)


class MainWindow(QMainWindow):
    """Top-level desktop window showing inventory, updates, duplicates and migrations."""

    def __init__(self, factory: ServiceFactory, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("overpkg")
        self.resize(1000, 700)

        self.bridge = EventBridge(self)
        self.service: ServiceAPI = factory(self.bridge)
        self.runner = AsyncRunner(self)
        self.confirm: ConfirmFn = ask_review
        self.bridge.received.connect(self._on_event)

        self.failures: list[AdapterFailure] = []
        self.last_error: BaseException | None = None
        self.last_report: ExecutionReport | None = None
        self.progress: ProgressDialog | None = None
        self.operations = OperationGuard()
        self._refresh_depth = 0
        self._refresh_generation = 0
        self._close_pending = False
        self._result_note = ""  # last operation outcome, kept visible across the refresh

        self._setup_actions()

        self.tabs = QTabWidget(self)
        self.tabs.setObjectName("tabs")
        self.setCentralWidget(self.tabs)

        self.tabs.addTab(self._build_packages_tab(), "Packages")
        self.tabs.addTab(self._build_updates_tab(), "Updates")
        self.tabs.addTab(self._build_dupes_tab(), "Duplicates")

        self.migrate_tab = MigrateTab(self.service, self.runner, self, guard=self.operations)
        self.migrate_tab.setObjectName("migrate_tab")
        self.migrate_tab.status_message.connect(self._show_outcome)
        self.migrate_tab.changed.connect(self.refresh)
        self.tabs.addTab(self.migrate_tab, "Migrate")

        self.operations.subscribe(self._on_operations_changed)
        self.refresh()

    def _setup_actions(self) -> None:
        """Create Refresh and Quit actions and place them in the File menu and toolbar."""
        refresh_action = QAction("Refresh", self)
        refresh_action.setShortcuts(
            [QKeySequence(QKeySequence.StandardKey.Refresh), QKeySequence("Ctrl+R")]
        )
        refresh_action.triggered.connect(self.refresh)

        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.triggered.connect(self.close)

        file_menu = self.menuBar().addMenu("File")
        file_menu.addAction(refresh_action)
        file_menu.addAction(quit_action)

        toolbar = self.addToolBar("Main")
        toolbar.addAction(refresh_action)
        toolbar.addAction(quit_action)

    def _build_packages_tab(self) -> QWidget:
        """Build the Packages tab with search box, manager filter and sortable table."""
        tab = QWidget(self)
        layout = QVBoxLayout(tab)

        self.packages_model = RowTableModel(package_columns(), parent=self)
        self.packages_proxy = RowFilterProxy(
            text_of=lambda r: r.name,
            manager_of=lambda r: r.manager,
            parent=self,
        )
        self.packages_proxy.setSourceModel(self.packages_model)

        controls = QHBoxLayout()
        self.search_edit = QLineEdit(tab)
        self.search_edit.setObjectName("search")
        self.search_edit.setPlaceholderText("Filter by name")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.textChanged.connect(self.packages_proxy.set_text)
        controls.addWidget(self.search_edit, stretch=1)

        self.manager_combo = QComboBox(tab)
        self.manager_combo.setObjectName("manager")
        self.manager_combo.addItem("All managers", None)
        self.manager_combo.currentIndexChanged.connect(self._on_manager_changed)
        controls.addWidget(self.manager_combo)
        layout.addLayout(controls)

        self.packages_view = QTableView(tab)
        self.packages_view.setObjectName("packages_view")
        self.packages_view.setModel(self.packages_proxy)
        _configure_table(self.packages_view)
        layout.addWidget(self.packages_view)
        return tab

    def _build_updates_tab(self) -> QWidget:
        """Build the Updates tab with checkable table, select-all toggle and upgrade button."""
        tab = QWidget(self)
        layout = QVBoxLayout(tab)

        self.updates_model = RowTableModel(update_columns(), checkable=True, parent=self)
        self.updates_proxy = RowFilterProxy(parent=self)
        self.updates_proxy.setSourceModel(self.updates_model)

        controls = QHBoxLayout()
        self.select_all_button = QPushButton("Select all", tab)
        self.select_all_button.setObjectName("select_all")
        self.select_all_button.clicked.connect(self._toggle_select_all)
        controls.addWidget(self.select_all_button)

        self.upgrade_button = QPushButton("Upgrade selected…", tab)
        self.upgrade_button.setObjectName("upgrade_button")
        self.upgrade_button.clicked.connect(self.upgrade)
        controls.addWidget(self.upgrade_button)
        controls.addStretch()
        layout.addLayout(controls)

        self.updates_view = QTableView(tab)
        self.updates_view.setObjectName("updates_view")
        self.updates_view.setModel(self.updates_proxy)
        _configure_table(self.updates_view)
        layout.addWidget(self.updates_view)

        self.updates_model.dataChanged.connect(self._sync_select_all_label)
        self.updates_model.modelReset.connect(self._sync_select_all_label)
        return tab

    def _build_dupes_tab(self) -> QWidget:
        """Build the Duplicates tab showing shadowed executables per command."""
        tab = QWidget(self)
        layout = QVBoxLayout(tab)

        self.dupes_model = QStandardItemModel(self)
        self.dupes_model.setHorizontalHeaderLabels(["Path", "Owner"])

        self.dupes_view = QTreeView(tab)
        self.dupes_view.setObjectName("dupes_view")
        self.dupes_view.setModel(self.dupes_model)
        self.dupes_view.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.dupes_view.header().setStretchLastSection(True)
        layout.addWidget(self.dupes_view)
        return tab

    def _on_operations_changed(self) -> None:
        """Keep the upgrade button in sync with the guard and finish a deferred close."""
        if not isValid(self):
            return
        self.upgrade_button.setEnabled(not self.operations.busy)
        self.upgrade_button.setToolTip(self.operations.reason)
        if self._close_pending and not self.operations.busy:
            self._close_pending = False
            QTimer.singleShot(0, self.close)

    def refresh(self) -> None:
        """Fetch inventory, adapters, duplicates and outdated packages on the worker thread."""
        if self._close_pending:
            return
        self._refresh_generation += 1
        generation = self._refresh_generation
        self._refresh_depth += 1
        self.tabs.setEnabled(False)
        self.statusBar().showMessage("Loading…")

        async def load() -> _Snapshot:
            inv = await self.service.inventory()
            available = [a.id for a in await self.service.available_adapters()]
            dupes = await self.service.path_report(inv)
            outdated = await self.service.outdated(inv)
            return _Snapshot(inv, available, dupes, outdated)

        self.runner.submit(
            load,
            lambda snap: self._apply_snapshot(snap, generation),
            lambda exc: self._on_refresh_error(exc, generation),
        )

    def _end_refresh(self) -> None:
        self._refresh_depth = max(0, self._refresh_depth - 1)
        if self._refresh_depth == 0:
            self.tabs.setEnabled(True)

    def _apply_snapshot(self, snap: _Snapshot, generation: int) -> None:
        """Populate all models and status bar from a completed refresh snapshot."""
        try:
            if generation != self._refresh_generation:
                return
            pkg_rows = [PackageRow.from_installed(p) for p in snap.inventory.packages]
            self.packages_model.set_rows(pkg_rows)
            self._refill_managers(sorted({p.manager for p in snap.inventory.packages}))

            update_choices = [UpdateChoice(u) for u in snap.outdated.updates]
            self.updates_model.set_rows(update_choices)

            self._refill_dupes([DupeRow.from_resolution(r) for r in snap.dupes])
            self.migrate_tab.load(snap.inventory, snap.available)

            self.failures = _dedupe_failures(snap.inventory.failures, snap.outdated.failures)
            status = _status_text(len(pkg_rows), len(update_choices), self.failures)
            if self._result_note:
                status = f"{self._result_note} — {status}"
            self.statusBar().showMessage(status)
        finally:
            self._end_refresh()

    def _on_refresh_error(self, exc: BaseException, generation: int) -> None:
        try:
            if generation != self._refresh_generation:
                return
            self._record_error(exc)
        finally:
            self._end_refresh()

    def _show_outcome(self, message: str) -> None:
        """Show an operation's outcome now and keep it in the status after the refresh."""
        self._result_note = message
        self.statusBar().showMessage(message)

    def _record_error(self, exc: BaseException) -> None:
        self.last_error = exc
        self.statusBar().showMessage(f"Error: {describe_error(exc)}")

    def _refill_managers(self, managers: Sequence[str]) -> None:
        """Repopulate the manager filter combo while preserving the active selection if valid."""
        current = self.manager_combo.currentData()
        was_blocked = self.manager_combo.blockSignals(True)
        try:
            self.manager_combo.clear()
            self.manager_combo.addItem("All managers", None)
            for manager in managers:
                self.manager_combo.addItem(manager, manager)
            index = self.manager_combo.findData(current)
            self.manager_combo.setCurrentIndex(index if index >= 0 else 0)
        finally:
            self.manager_combo.blockSignals(was_blocked)
        self.packages_proxy.set_manager(self.manager_combo.currentData())

    def _refill_dupes(self, dupes: Sequence[DupeRow]) -> None:
        """Populate the duplicates tree with one top-level command item per shadowed binary."""
        self.dupes_model.removeRows(0, self.dupes_model.rowCount())
        for dupe in dupes:
            top = QStandardItem(dupe.command)
            top.appendRow(
                [QStandardItem(f"★ {dupe.winner.path}"), QStandardItem(dupe.winner.owner_label)]
            )
            for copy in dupe.shadowed:
                top.appendRow([QStandardItem(copy.path), QStandardItem(copy.owner_label)])
            self.dupes_model.appendRow([top, QStandardItem("")])
        self.dupes_view.expandAll()

    def _on_manager_changed(self, _index: int) -> None:
        self.packages_proxy.set_manager(self.manager_combo.currentData())

    def _toggle_select_all(self) -> None:
        all_checked = bool(self.updates_model.rows) and len(
            self.updates_model.checked_rows()
        ) == len(self.updates_model.rows)
        self.updates_model.set_all_checked(not all_checked)

    def _sync_select_all_label(self) -> None:
        all_checked = bool(self.updates_model.rows) and len(
            self.updates_model.checked_rows()
        ) == len(self.updates_model.rows)
        self.select_all_button.setText("Select none" if all_checked else "Select all")

    def upgrade(self) -> None:
        """Plan, simulate, confirm and execute upgrades for the checked update rows."""
        choices = self.updates_model.checked_rows()
        if not choices:
            self.statusBar().showMessage("Select updates first")
            return
        token = self.operations.acquire("upgrade")
        if token is None:
            self.statusBar().showMessage(self.operations.reason)
            return
        updates = [choice.update for choice in choices]
        self._result_note = ""
        self.statusBar().showMessage("Planning upgrades…")

        async def plan_and_simulate() -> Plan:
            plan = self.service.plan_upgrades(updates)
            return await self.service.simulate(plan)

        try:
            self.runner.submit(
                plan_and_simulate,
                lambda plan: self._confirm_and_execute(plan, updates, token),
                lambda exc: self._on_plan_error(exc, token),
            )
        except Exception:
            self.operations.release(token)
            raise

    def _on_plan_error(self, exc: BaseException, token: int) -> None:
        try:
            self._record_error(exc)
        finally:
            self.operations.release(token)

    def _confirm_and_execute(self, plan: Plan, updates: Sequence[Update], token: int) -> None:
        """Show the review dialog for a simulated plan and execute it if confirmed."""
        submitted = False
        try:
            row = PlanRow.from_plan(plan)
            body = upgrade_review_text(updates, row)
            if not self.confirm(self, f"Upgrade {len(updates)} package(s)", body, row.can_execute):
                self.statusBar().showMessage("Upgrade cancelled")
                return
            self.progress = ProgressDialog("Upgrading", self)
            self.progress.show()
            self.statusBar().showMessage("Upgrading…")
            self.runner.submit(
                lambda: self.service.execute(plan),
                lambda report: self._on_execute_done(report, token),
                lambda exc: self._on_execute_error(exc, token),
            )
            submitted = True
        finally:
            if not submitted:
                self.operations.release(token)

    def _on_execute_done(self, report: ExecutionReport, token: int) -> None:
        try:
            summary = report_summary(report)
            if self.progress is not None:
                for row in result_rows(report):
                    self.progress.append(_result_line(row))
                self.progress.finish(summary)
            self.last_report = report
            self._show_outcome(f"Upgrade: {summary}")
            self.refresh()
        finally:
            self.operations.release(token)

    def _on_execute_error(self, exc: BaseException, token: int) -> None:
        try:
            self.last_error = exc
            message = f"Error: {describe_error(exc)}"
            if self.progress is not None:
                self.progress.finish(message)
            self._show_outcome(message)
        finally:
            self.operations.release(token)

    def _on_event(self, ev: Event) -> None:
        """Forward live service events to an active progress dialog and the Migrate tab."""
        if (
            self.progress is not None
            and self.progress.isVisible()
            and not self.progress.buttons.isEnabled()
        ):
            self.progress.append(event_line(ev))
        self.migrate_tab.log_event(ev)

    @override
    def closeEvent(self, event: QCloseEvent) -> None:
        """Defer closing until any running operation finishes, then stop the worker."""
        if self.operations.busy:
            self._close_pending = True
            self.statusBar().showMessage(
                f"overpkg will close when the {self.operations.active} finishes"
            )
            event.ignore()
            return
        self.runner.shutdown()
        event.accept()
