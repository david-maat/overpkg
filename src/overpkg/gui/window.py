"""PySide6 main window for overpkg, laid out after the overpkg Figma design.

A fixed sidebar (brand, machine card, workspace navigation, Settings) switches a
`QStackedWidget` of pages: Installed, Updates, Duplicates, Migrate
(`overpkg.gui.migrate.MigrateTab`), Releases and Settings. The look comes from `overpkg.gui.theme`.

All `ServiceAPI` work runs off the Qt main thread through `AsyncRunner` (see
`overpkg.gui.worker`), and progress events arrive on the GUI thread via `EventBridge`.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import override

from PySide6.QtCore import QSettings, QTimer
from PySide6.QtGui import QAction, QCloseEvent, QKeySequence
from PySide6.QtWidgets import QHBoxLayout, QMainWindow, QPushButton, QStackedWidget, QWidget
from shiboken6 import isValid

from overpkg.core.events import Event
from overpkg.core.models import (
    AdapterFailure,
    ExecutionReport,
    Inventory,
    OutdatedReport,
    PathResolution,
    Plan,
    ReleaseUpdate,
    ReleaseUpdateResult,
    Update,
)
from overpkg.gui import ServiceFactory
from overpkg.gui.dialogs import ProgressDialog, ask_review
from overpkg.gui.migrate import MigrateTab
from overpkg.gui.models import RowFilterProxy, RowTableModel
from overpkg.gui.pages.duplicates import DuplicatesPage
from overpkg.gui.pages.installed import InstalledPage, InstalledRow, build_installed_rows
from overpkg.gui.pages.releases import ReleasesPage
from overpkg.gui.pages.settings import SettingsPage, app_settings
from overpkg.gui.pages.updates import UpdatesPage
from overpkg.gui.theme import resolve_theme, sans_font, stylesheet, theme_manager
from overpkg.gui.widgets import Sidebar
from overpkg.gui.worker import AsyncRunner, EventBridge
from overpkg.views.migration import migration_candidates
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
from overpkg.views.releases import update_summary, update_text, update_title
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


PAGE_KEYS = ("installed", "updates", "duplicates", "migrate", "releases", "settings")


class MainWindow(QMainWindow):
    """Top-level desktop window: sidebar navigation over the workspace pages."""

    def __init__(
        self,
        factory: ServiceFactory,
        parent: QWidget | None = None,
        *,
        settings: QSettings | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("overpkg")
        self.resize(1320, 820)
        self.setMinimumSize(1080, 640)

        self.bridge = EventBridge(self)
        self.service: ServiceAPI = factory(self.bridge)
        self.runner = AsyncRunner(self)
        self.confirm: ConfirmFn = ask_review
        self.bridge.received.connect(self._on_event)

        self.failures: list[AdapterFailure] = []
        self._package_failures: list[AdapterFailure] = []
        self._release_failures: list[AdapterFailure] = []
        self.last_error: BaseException | None = None
        self.last_report: ExecutionReport | None = None
        self.progress: ProgressDialog | None = None
        self.operations = OperationGuard()
        self._refresh_depth = 0
        self._refresh_generation = 0
        self._close_pending = False
        self._result_note = ""  # last operation outcome, kept visible across the refresh

        self.settings_page = SettingsPage(settings if settings is not None else app_settings())
        self.settings_page.setObjectName("settings_page")
        self._apply_theme(self.settings_page.theme)
        theme_manager().set_compact(self.settings_page.compact)

        self.sidebar = Sidebar(self)
        self.pages = QStackedWidget(self)
        self.pages.setObjectName("pages")

        self.installed_page = InstalledPage(self)
        self.installed_page.setObjectName("installed_page")
        self.updates_page = UpdatesPage(self)
        self.updates_page.setObjectName("updates_page")
        self.duplicates_page = DuplicatesPage(self)
        self.duplicates_page.setObjectName("duplicates_page")
        self.migrate_tab = MigrateTab(self.service, self.runner, self, guard=self.operations)
        self.migrate_tab.setObjectName("migrate_tab")
        self.releases_page = ReleasesPage(self.service, self.runner, self)
        self.releases_page.setObjectName("releases_page")

        self._pages: dict[str, QWidget] = {
            "installed": self.installed_page,
            "updates": self.updates_page,
            "duplicates": self.duplicates_page,
            "migrate": self.migrate_tab,
            "releases": self.releases_page,
            "settings": self.settings_page,
        }
        for key in PAGE_KEYS:
            self.pages.addWidget(self._pages[key])

        central = QWidget(self)
        central.setObjectName("central")
        layout = QHBoxLayout(central)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.sidebar)
        layout.addWidget(self.pages, stretch=1)
        self.setCentralWidget(central)
        self.statusBar().setSizeGripEnabled(False)

        self._setup_actions()
        self._connect_pages()
        self.show_page("installed")

        self.operations.subscribe(self._on_operations_changed)
        if self.settings_page.scan_on_launch:
            self.refresh()
        else:
            self.statusBar().showMessage("Scan on launch is off — press Rescan to load packages")

    # --- page aliases (kept for callers and tests) --------------------------------------

    @property
    def packages_model(self) -> RowTableModel[InstalledRow]:
        return self.installed_page.packages_model

    @property
    def packages_proxy(self) -> RowFilterProxy:
        return self.installed_page.packages_proxy

    @property
    def updates_model(self) -> RowTableModel[UpdateChoice]:
        return self.updates_page.updates_model

    @property
    def upgrade_button(self) -> QPushButton:
        return self.updates_page.upgrade_button

    # --- setup --------------------------------------------------------------------------

    def _setup_actions(self) -> None:
        """Window-wide shortcuts: Refresh (F5 / Ctrl+R) and Quit (Ctrl+Q)."""
        refresh_action = QAction("Refresh", self)
        refresh_action.setShortcuts(
            [QKeySequence(QKeySequence.StandardKey.Refresh), QKeySequence("Ctrl+R")]
        )
        refresh_action.triggered.connect(self.refresh)
        self.addAction(refresh_action)

        quit_action = QAction("Quit", self)
        quit_action.setShortcut(QKeySequence("Ctrl+Q"))
        quit_action.triggered.connect(self.close)
        self.addAction(quit_action)

    def _connect_pages(self) -> None:
        self.sidebar.navigate.connect(self.show_page)
        self.installed_page.rescan_requested.connect(self.refresh)
        self.installed_page.compare_requested.connect(self._compare)
        self.installed_page.migrate_requested.connect(self._start_migration)
        self.updates_page.check_requested.connect(self.refresh)
        self.updates_page.upgrade_requested.connect(self.upgrade)
        self.duplicates_page.rescan_requested.connect(self.refresh)
        self.duplicates_page.migrate_requested.connect(self._start_migration)
        self.migrate_tab.status_message.connect(self._show_outcome)
        self.migrate_tab.changed.connect(self.refresh)
        self.releases_page.status_message.connect(self._show_outcome)
        self.releases_page.update_requested.connect(self.update_releases)
        self.releases_page.counted.connect(
            lambda n: self.sidebar.set_count("releases", n, accent=True)
        )
        self.releases_page.checked.connect(self._on_releases_checked)
        self.settings_page.theme_changed.connect(self._apply_theme)
        self.settings_page.density_changed.connect(theme_manager().set_compact)

    def show_page(self, key: str) -> None:
        """Switch to page `key` (one of PAGE_KEYS) and highlight it in the sidebar."""
        self.pages.setCurrentWidget(self._pages[key])
        self.sidebar.set_current(key)

    def current_page(self) -> str:
        current = self.pages.currentWidget()
        return next(k for k, w in self._pages.items() if w is current)

    def _apply_theme(self, choice: str) -> None:
        palette = resolve_theme(choice)
        theme_manager().set_palette(palette)
        self.setFont(sans_font(12))
        self.setStyleSheet(stylesheet(palette))

    def _compare(self, command: str) -> None:
        self.show_page("duplicates")
        self.duplicates_page.select(command)

    def _start_migration(self, manager: str, name: str) -> None:
        self.show_page("migrate")
        if not self.migrate_tab.select_package(manager, name):
            self.statusBar().showMessage(f"No curated migration for {name} ({manager})")

    def _on_operations_changed(self) -> None:
        """Keep the update action in sync with the guard and finish a deferred close."""
        if not isValid(self):
            return
        self.updates_page.set_busy(self.operations.busy, self.operations.reason)
        self.releases_page.set_busy(self.operations.busy, self.operations.reason)
        if self._close_pending and not self.operations.busy:
            self._close_pending = False
            QTimer.singleShot(0, self.close)

    # --- refresh ------------------------------------------------------------------------

    def refresh(self) -> None:
        """Fetch inventory, adapters, duplicates and outdated packages on the worker thread."""
        if self._close_pending:
            return
        self._refresh_generation += 1
        generation = self._refresh_generation
        self._refresh_depth += 1
        self.pages.setEnabled(False)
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
            self.pages.setEnabled(True)

    def _apply_snapshot(self, snap: _Snapshot, generation: int) -> None:
        """Populate every page, the sidebar counts and the status bar from a snapshot."""
        try:
            if generation != self._refresh_generation:
                return
            packages = [PackageRow.from_installed(p) for p in snap.inventory.packages]
            choices = [UpdateChoice(u) for u in snap.outdated.updates]
            dupes = [DupeRow.from_resolution(r) for r in snap.dupes]
            migratable = {
                (c.manager, c.name)
                for c in migration_candidates(snap.inventory.packages, available=snap.available)
            }

            self.installed_page.load(build_installed_rows(packages, choices, dupes, migratable))
            self.updates_page.load(choices)
            self.duplicates_page.load(dupes, migratable)
            self.migrate_tab.load(snap.inventory, snap.available)

            self.sidebar.set_count("installed", len(packages))
            self.sidebar.set_count("updates", len(choices), accent=True)
            self.sidebar.set_count("duplicates", len(dupes))

            self._package_failures = _dedupe_failures(
                snap.inventory.failures, snap.outdated.failures
            )
            self._release_failures = []
            self._show_status()
            self.releases_page.load(snap.inventory)
        finally:
            self._end_refresh()

    def _show_status(self) -> None:
        """Summarize the last refresh, after the last operation's outcome if there is one."""
        self.failures = _dedupe_failures(self._package_failures, self._release_failures)
        status = _status_text(
            self.packages_model.rowCount(), self.updates_model.rowCount(), self.failures
        )
        if self._result_note:
            status = f"{self._result_note} — {status}"
        self.statusBar().showMessage(status)

    def _on_releases_checked(self, failures: Sequence[AdapterFailure]) -> None:
        """Releases load after the packages; add their failures to the status."""
        if list(failures) != self._release_failures:
            self._release_failures = list(failures)
            self._show_status()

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

    # --- upgrades -----------------------------------------------------------------------

    def upgrade(self) -> None:
        """Plan, simulate, confirm and execute upgrades for the checked update rows."""
        choices = self.updates_page.checked_choices()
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

    # --- GitHub releases ------------------------------------------------------------------

    def update_releases(self, updates: Sequence[ReleaseUpdate]) -> None:
        """Confirm and install new releases."""
        token = self.operations.acquire("release update")
        if token is None:
            self.statusBar().showMessage(self.operations.reason)
            return
        submitted = False
        try:
            title = update_title(updates)
            if not self.confirm(self, title, update_text(updates), True):
                self.statusBar().showMessage("Update cancelled")
                return
            self._result_note = ""
            self.progress = ProgressDialog(title, self)
            self.progress.show()
            self.statusBar().showMessage(f"{title}…")
            self.runner.submit(
                lambda: self.service.update_releases(updates),
                lambda results: self._on_releases_updated(results, token),
                lambda exc: self._on_execute_error(exc, token),
            )
            submitted = True
        finally:
            if not submitted:
                self.operations.release(token)

    def _on_releases_updated(self, results: Sequence[ReleaseUpdateResult], token: int) -> None:
        try:
            summary = update_summary(results)
            if self.progress is not None:
                self.progress.finish(summary)
            self._show_outcome(summary)
            self.refresh()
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
