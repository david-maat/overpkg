"""Main Textual TUI application for overpkg.

Presents five tabs over `ServiceAPI`:
- Packages: filterable inventory across every available package manager.
- Updates: selectable outdated packages with simulation review, live progress log and upgrades.
- Duplicates: PATH shadowing tree showing the winning executable and shadowed copies.
- Migrate: move curated tools between managers and roll back past migrations.
- Releases: installed software from GitHub, its new releases, changelogs and updates.

Root authentication: before executing a plan that needs root, `overpkg.tui.common.root_gate`
defaults to `sudo_gate`, which suspends the Textual app (`App.suspend()`) and runs `sudo -v`
in the real terminal so the helper can reuse cached sudo credentials (see `overpkg.tui`).
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from typing import Any, ClassVar

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.containers import Horizontal
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Log,
    Select,
    Static,
    TabbedContent,
    TabPane,
    Tree,
)
from textual.widgets.data_table import ColumnKey, RowKey

from overpkg.core.events import Event
from overpkg.core.models import AdapterFailure, Inventory, PathResolution, Update
from overpkg.tui import ServiceFactory
from overpkg.tui.common import ReviewScreen, ServiceEvent, root_gate, sudo_keepalive
from overpkg.tui.migrate import MigratePane
from overpkg.tui.releases import ReleasesPane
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
from overpkg.views.rows import DupeRow, PackageRow, filter_rows
from overpkg.views.service import ServiceAPI


def _format_result_line(row: ResultRow) -> str:
    """Format one executed or skipped step result for the updates log."""
    base = f"{row.status:<7} {row.op} {row.name} ({row.manager})"
    return f"{base}: {row.detail}" if row.detail else base


def _dedupe_failures(
    *groups: tuple[AdapterFailure, ...],
) -> list[tuple[str, str]]:
    """Collect unique (manager, error) failure pairs in first-seen order."""
    seen: dict[tuple[str, str], None] = {}
    for group in groups:
        for failure in group:
            seen[(failure.manager, failure.error)] = None
    return list(seen)


class OverpkgApp(App[None]):
    """Interactive terminal interface for viewing, updating and migrating packages."""

    TITLE = "overpkg"

    DEFAULT_CSS = """
    TabbedContent { height: 1fr; }
    TabbedContent ContentSwitcher { height: 1fr; }
    TabPane { height: 1fr; padding: 0 1; }
    #packages-bar { height: auto; margin-bottom: 1; }
    #filter { width: 1fr; margin-right: 1; }
    #manager { width: 28; }
    #packages-table { height: 1fr; }
    #updates-table { height: 1fr; }
    #updates-bar { height: auto; margin: 1 0; align-vertical: middle; }
    #updates-status { width: 1fr; margin-left: 2; content-align-vertical: middle; }
    #updates-log { height: 10; border: solid $panel; }
    #dupes-tree { height: 1fr; }
    #migrate-pane { height: 1fr; }
    #releases-pane { height: 1fr; }
    #failures { height: auto; padding: 0 1; background: $warning 20%; color: $warning; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding("q", "quit", "Quit"),
        Binding("r", "refresh", "Refresh"),
        Binding("1", "switch_tab('packages')", "Packages"),
        Binding("2", "switch_tab('updates')", "Updates"),
        Binding("3", "switch_tab('dupes')", "Duplicates"),
        Binding("4", "switch_tab('migrate')", "Migrate"),
        Binding("5", "switch_tab('releases')", "Releases"),
        Binding("slash", "focus_filter", "Filter", key_display="/"),
        Binding("u", "upgrade", "Upgrade selected"),
        Binding("space", "toggle_update", "Toggle"),
        Binding("a", "toggle_all_updates", "Select all"),
    ]

    root_gate: Callable[[App[Any]], bool]

    def __init__(
        self,
        factory: ServiceFactory,
        *,
        root_gate: Callable[[App[Any]], bool] | None = None,
    ) -> None:
        super().__init__()
        self._ui_thread = threading.get_ident()
        self.operations = OperationGuard()
        self.service: ServiceAPI = factory(self._on_service_event_threadsafe)
        if root_gate is not None:
            self.root_gate = root_gate
        self._package_rows: list[PackageRow] = []
        self._updates_by_key: dict[RowKey, UpdateChoice] = {}
        self._selected_keys: set[RowKey] = set()
        self._check_col: ColumnKey | None = None

    def _on_service_event_threadsafe(self, event: Event) -> None:
        """Capture the active operation at emission time and deliver the event to the UI."""
        operation = self.operations.active
        if threading.get_ident() == self._ui_thread:
            self._dispatch_event(event, operation)
        else:
            self.post_message(ServiceEvent(event, operation))

    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id="tabs"):
            with TabPane("Packages", id="packages"):
                with Horizontal(id="packages-bar"):
                    yield Input(placeholder="Filter by name", id="filter")
                    yield Select[str](
                        [],
                        prompt="All managers",
                        allow_blank=True,
                        id="manager",
                    )
                yield DataTable(id="packages-table", cursor_type="row", zebra_stripes=True)
            with TabPane("Updates", id="updates"):
                yield DataTable(id="updates-table", cursor_type="row", zebra_stripes=True)
                with Horizontal(id="updates-bar"):
                    yield Button("Upgrade selected [u]", id="upgrade", variant="primary")
                    yield Static("", id="updates-status", markup=False)
                yield Log(id="updates-log")
            with TabPane("Duplicates", id="dupes"):
                yield Tree("Duplicates", id="dupes-tree")
            with TabPane("Migrate", id="migrate"):
                yield MigratePane(self.service, guard=self.operations, id="migrate-pane")
            with TabPane("Releases", id="releases"):
                yield ReleasesPane(self.service, guard=self.operations, id="releases-pane")
        yield Static("", id="failures", markup=False)
        yield Footer()

    def on_mount(self) -> None:
        """Initialize widget columns and kick off the initial data load."""
        pkg_table = self.query_one("#packages-table", DataTable)
        pkg_table.add_columns("Name", "Version", "Manager", "Scope", "Arch", "Explicit")

        upd_table = self.query_one("#updates-table", DataTable)
        self._check_col = upd_table.add_column("", key="selected", width=3)
        upd_table.add_columns("Name", "Manager", "Scope", "Arch", "Current", "Latest")

        dupes_tree = self.query_one("#dupes-tree", Tree)
        dupes_tree.show_root = False

        self.query_one("#failures", Static).display = False
        self.operations.subscribe(self._sync_operation_controls)
        self._sync_operation_controls()
        self.action_refresh()

    def _sync_operation_controls(self) -> None:
        """Disable the upgrade button and set a tooltip while any mutating operation runs."""
        if not self.is_running or not self.is_mounted:
            return
        btn = self.query_one("#upgrade", Button)
        btn.disabled = self.operations.busy
        btn.tooltip = self.operations.reason or None

    def _notify_quit_blocked(self) -> None:
        """Warn the user that quitting is blocked while a mutating operation runs."""
        self.notify(
            f"An operation is running ({self.operations.reason}); "
            "wait for it to finish before quitting.",
            severity="warning",
        )

    async def action_quit(self) -> None:
        """Exit the app unless a mutating operation is currently running."""
        if self.operations.busy:
            self._notify_quit_blocked()
            return
        await super().action_quit()

    def action_help_quit(self) -> None:
        """Guard Textual's default Ctrl+C binding while a mutating operation runs."""
        if self.operations.busy:
            self._notify_quit_blocked()
            return
        super().action_help_quit()

    def action_refresh(self) -> None:
        """Reload inventory, updates, duplicates and migration state."""
        self._load_all()

    def action_switch_tab(self, tab_id: str) -> None:
        """Switch the main TabbedContent to `tab_id`."""
        self.query_one(TabbedContent).active = tab_id

    def action_focus_filter(self) -> None:
        """Switch to Packages and focus the name filter input."""
        self.query_one(TabbedContent).active = "packages"
        self.query_one("#filter", Input).focus()

    def _updates_context_active(self) -> bool:
        table = self.query_one("#updates-table", DataTable)
        return self.query_one(TabbedContent).active == "updates" or self.focused is table

    def action_toggle_update(self) -> None:
        """Toggle selection on the highlighted row of the updates table."""
        if not self._updates_context_active() or self._check_col is None:
            return
        table = self.query_one("#updates-table", DataTable)
        if table.row_count == 0:
            return
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key
        if row_key in self._selected_keys:
            self._selected_keys.remove(row_key)
            marker = ""
        else:
            self._selected_keys.add(row_key)
            marker = "✓"
        table.update_cell(row_key, self._check_col, marker)

    def action_toggle_all_updates(self) -> None:
        """Toggle selection of all rows in the updates table (all or none)."""
        if not self._updates_context_active() or self._check_col is None:
            return
        if not self._updates_by_key:
            return
        table = self.query_one("#updates-table", DataTable)
        select_all = len(self._selected_keys) < len(self._updates_by_key)
        self._selected_keys = set(self._updates_by_key) if select_all else set()
        marker = "✓" if select_all else ""
        for row_key in self._updates_by_key:
            table.update_cell(row_key, self._check_col, marker)

    def action_upgrade(self) -> None:
        """Start upgrading the selected outdated packages, or the selected release."""
        if self.query_one(TabbedContent).active == "releases":
            self.query_one(ReleasesPane).action_update()
            return
        selected = [c.update for k, c in self._updates_by_key.items() if k in self._selected_keys]
        if not selected:
            self.notify("Select updates first (space)")
            return
        token = self.operations.acquire("upgrade")
        if token is None:
            self.notify(self.operations.reason, severity="warning")
            return
        self._run_upgrade(selected, token)

    @on(Button.Pressed, "#upgrade")
    def _on_upgrade_pressed(self) -> None:
        self.action_upgrade()

    @on(Input.Changed, "#filter")
    def _on_filter_changed(self) -> None:
        self._render_packages()

    @on(Select.Changed, "#manager")
    def _on_manager_changed(self) -> None:
        self._render_packages()

    def on_service_event(self, message: ServiceEvent) -> None:
        self._dispatch_event(message.event, message.operation)

    def on_migrate_pane_changed(self, _message: MigratePane.Changed) -> None:
        """Refresh every tab after a migration or rollback call completes."""
        self._load_all()

    def on_releases_pane_failed(self, message: ReleasesPane.Failed) -> None:
        """Notify about repositories that could not be checked."""
        for failure in message.failures:
            self.notify(f"{failure.manager}: {failure.error}", severity="warning")

    def on_releases_pane_updated(self, _message: ReleasesPane.Updated) -> None:
        """Refresh every tab after new releases were installed."""
        self._load_all()

    def _dispatch_event(self, event: Event, operation: str | None = None) -> None:
        """Route progress events to the log of the operation that emitted them."""
        if not self.is_running:
            return
        if operation in ("migrate", "undo"):
            self.query_one(MigratePane).write_event(event)
        elif operation == "release update":
            if event.kind != "step-done":
                self.query_one(ReleasesPane).show_progress(event.detail)
        else:
            self.query_one("#updates-log", Log).write_line(event_line(event))

    @work(exclusive=True, group="load")
    async def _load_all(self) -> None:
        """Fetch inventory, adapters, duplicates and updates from the service."""
        pkg_table = self.query_one("#packages-table", DataTable)
        upd_table = self.query_one("#updates-table", DataTable)
        dupes_tree = self.query_one("#dupes-tree", Tree)
        pkg_table.loading = True
        upd_table.loading = True
        dupes_tree.loading = True
        try:
            inv = await self.service.inventory()
            self._populate_packages(inv)

            available = [a.id for a in await self.service.available_adapters()]
            dupes = await self.service.path_report(inv)
            self._populate_dupes(dupes)

            outdated = await self.service.outdated(inv)
            self._populate_updates(outdated.updates)

            self.query_one(MigratePane).load(inv, available)
            self._show_failures(_dedupe_failures(inv.failures, outdated.failures))
            self.query_one(ReleasesPane).load(inv)
        except Exception as exc:
            self.notify(describe_error(exc), severity="error")
        finally:
            pkg_table.loading = False
            upd_table.loading = False
            dupes_tree.loading = False

    def _populate_packages(self, inv: Inventory) -> None:
        self._package_rows = [PackageRow.from_installed(p) for p in inv.packages]
        managers = sorted({r.manager for r in self._package_rows})
        select = self.query_one("#manager", Select)
        current = select.value
        with select.prevent(Select.Changed):
            select.set_options([(m, m) for m in managers])
            if isinstance(current, str) and current in managers:
                select.value = current
        self._render_packages()

    def _render_packages(self) -> None:
        table = self.query_one("#packages-table", DataTable)
        text = self.query_one("#filter", Input).value
        select_val = self.query_one("#manager", Select).value
        manager = select_val if isinstance(select_val, str) else None
        rows = filter_rows(self._package_rows, manager=manager, text=text or None)
        table.clear()
        for row in rows:
            table.add_row(
                row.name,
                row.version,
                row.manager,
                row.scope,
                row.arch or "",
                "yes" if row.explicit else "no",
            )

    def _populate_updates(self, updates: tuple[Update, ...]) -> None:
        table = self.query_one("#updates-table", DataTable)
        table.clear()
        self._updates_by_key.clear()
        self._selected_keys.clear()
        for update in updates:
            choice = UpdateChoice(update)
            key = table.add_row(
                "",
                choice.name,
                choice.manager,
                choice.scope,
                choice.arch,
                choice.current,
                choice.latest,
            )
            self._updates_by_key[key] = choice

    def _populate_dupes(self, resolutions: list[PathResolution]) -> None:
        tree = self.query_one("#dupes-tree", Tree)
        tree.clear()
        for res in resolutions:
            dupe = DupeRow.from_resolution(res)
            node = tree.root.add(dupe.command, expand=True)
            node.add_leaf(f"★ {dupe.winner.path}  {dupe.winner.owner_label}")
            for shadowed in dupe.shadowed:
                node.add_leaf(f"  {shadowed.path}  {shadowed.owner_label}")
        tree.root.expand_all()

    def _show_failures(self, failures: list[tuple[str, str]]) -> None:
        banner = self.query_one("#failures", Static)
        if not failures:
            banner.update("")
            banner.display = False
            return
        parts = [f"{manager}: {error}" for manager, error in failures]
        banner.update("Failed: " + "; ".join(parts))
        banner.display = True
        for part in parts:
            self.notify(part, severity="warning")

    @work(group="exec")
    async def _run_upgrade(self, updates: list[Update], token: int) -> None:
        """Plan, simulate, confirm, root-gate, execute and log an upgrade batch."""
        log = self.query_one("#updates-log", Log)
        try:
            plan = self.service.plan_upgrades(updates)
            plan = await self.service.simulate(plan)
            plan_row = PlanRow.from_plan(plan)
            confirmed = await self.push_screen_wait(
                ReviewScreen(
                    f"Upgrade {len(updates)} package(s)",
                    upgrade_review_text(updates, plan_row),
                    can_confirm=plan_row.can_execute,
                )
            )
            if not confirmed:
                log.write_line("Cancelled.")
                return
            if not root_gate(self, plan_row.needs_root):
                msg = "Root authentication failed; nothing was changed."
                log.write_line(msg)
                self.notify(msg, severity="warning")
                return
            keepalive = sudo_keepalive() if plan_row.needs_root else contextlib.nullcontext()
            async with keepalive:
                report = await self.service.execute(plan)
            for res_row in result_rows(report):
                log.write_line(_format_result_line(res_row))
            self.query_one("#updates-status", Static).update(report_summary(report))
            self._selected_keys.clear()
            self._load_all()
        except Exception as exc:
            log.write_line(f"Error: {describe_error(exc)}")
            self.notify(describe_error(exc), severity="error")
        finally:
            self.operations.release(token)
