"""Migrate tab: move a curated tool between managers, and undo past migrations.

TUI root handling (suspending the app for ``sudo -v``) lives in
``overpkg.tui.common.root_gate``; this pane only calls it before running root steps.
"""

from __future__ import annotations

import contextlib
from collections.abc import Collection
from typing import Any

from textual import work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.message import Message
from textual.widgets import Button, DataTable, Label, Log, Select

from overpkg.core.events import Event
from overpkg.core.models import Inventory, JournalEntry
from overpkg.tui.common import ReviewScreen, root_gate, sudo_keepalive
from overpkg.views.migration import (
    JournalRow,
    MigrateCandidate,
    MigrationPlanRow,
    migration_candidates,
    migration_result_summary,
    undo_review_text,
)
from overpkg.views.plans import OperationGuard, describe_error, event_line, plan_text
from overpkg.views.service import ServiceAPI


def _migration_body(row: MigrationPlanRow) -> str:
    """Plain-text review body for a planned migration."""
    return (
        f"{row.summary}\n\n"
        f"Install:\n{plan_text(row.install)}\n\n"
        f"Smoke test: {row.smoke}\n\n"
        f"Remove:\n{plan_text(row.remove)}"
    )


class MigratePane(Vertical):
    """Tab pane for planning, running and rolling back curated tool migrations."""

    DEFAULT_CSS = """
    MigratePane {
        padding: 1 2;
    }
    MigratePane #migrate-controls {
        height: auto;
        align-vertical: middle;
        margin: 1 0;
    }
    MigratePane #migrate-tool {
        width: 2fr;
    }
    MigratePane #migrate-target {
        width: 1fr;
        margin-left: 1;
    }
    MigratePane #migrate-plan {
        width: auto;
        margin-left: 1;
    }
    MigratePane #migrate-log {
        height: 8;
        border: solid $panel;
        margin-bottom: 1;
    }
    MigratePane #journal-table {
        height: 1fr;
        margin-top: 1;
        margin-bottom: 1;
    }
    MigratePane #undo {
        width: auto;
    }
    """

    class Changed(Message):
        """Posted after a migration or rollback call completes, whether it succeeded or failed."""

    BINDINGS = [  # noqa: RUF012
        Binding("m", "plan", "Plan migration"),
        Binding("z", "undo", "Undo"),
    ]

    def __init__(
        self,
        service: ServiceAPI,
        *,
        guard: OperationGuard | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.service = service
        self.operations = guard if guard is not None else OperationGuard()
        self._candidates: list[MigrateCandidate] = []
        self._entries: dict[int, JournalEntry] = {}
        self._journal_rows: dict[int, JournalRow] = {}

    def compose(self) -> ComposeResult:
        yield Label("Move a curated tool to another manager")
        with Horizontal(id="migrate-controls"):
            yield Select([], prompt="Tool", id="migrate-tool")
            yield Select([], prompt="Target manager", id="migrate-target")
            yield Button("Plan migration [m]", id="migrate-plan", variant="primary")
        yield Log(id="migrate-log")
        yield Label("Journal")
        yield DataTable(id="journal-table", cursor_type="row")
        yield Button("Undo selected [z]", id="undo")

    def on_mount(self) -> None:
        table = self.query_one("#journal-table", DataTable)
        table.add_columns("ID", "When", "Tool", "From", "To", "State", "Error")
        self.operations.subscribe(self._sync_operation_controls)
        self._sync_operation_controls()

    def _sync_operation_controls(self) -> None:
        """Disable migration buttons and show a tooltip while any mutating operation runs."""
        if not self.is_mounted:
            return
        busy = self.operations.busy
        tip = self.operations.reason or None
        for selector in ("#migrate-plan", "#undo"):
            btn = self.query_one(selector, Button)
            btn.disabled = busy
            btn.tooltip = tip

    def load(self, inventory: Inventory, available: Collection[str]) -> None:
        """Refill the candidate list from a fresh inventory and reload the journal."""
        self._candidates = migration_candidates(inventory.packages, available=available)
        tool_select = self.query_one("#migrate-tool", Select)
        options = [(c.label, i) for i, c in enumerate(self._candidates)]
        with tool_select.prevent(Select.Changed):
            tool_select.set_options(options)
            if self._candidates:
                tool_select.value = 0
        self._fill_targets(0 if self._candidates else None)
        self.reload_journal()

    def reload_journal(self) -> None:
        """Reload journal entries from the service into the journal table."""
        try:
            entries = self.service.journal()
        except Exception as exc:
            self._write_log(f"Cannot read the journal: {describe_error(exc)}")
            return
        self._entries = {e.id: e for e in entries}
        rows = [JournalRow.from_entry(e) for e in entries]
        self._journal_rows = {row.id: row for row in rows}
        table = self.query_one("#journal-table", DataTable)
        table.clear()
        for row in rows:
            table.add_row(
                str(row.id),
                row.created,
                row.tool,
                row.source,
                row.target,
                row.state,
                row.error,
                key=str(row.id),
            )

    def write_event(self, event: Event) -> None:
        """Unconditionally write a service progress event to the migrate log."""
        self._write_log(event_line(event))

    def log_event(self, event: Event) -> None:
        """Write a progress event while this pane's guard is held by migrate or undo."""
        if self.operations.active in ("migrate", "undo"):
            self.write_event(event)

    def on_select_changed(self, event: Select.Changed) -> None:
        if event.select.id != "migrate-tool":
            return
        val = event.value
        idx = val if isinstance(val, int) and not isinstance(val, bool) else None
        self._fill_targets(idx)

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "migrate-plan":
            self.action_plan()
        elif event.button.id == "undo":
            self.action_undo()

    def action_plan(self) -> None:
        """Plan and, if confirmed, execute the selected migration."""
        token = self.operations.acquire("migrate")
        if token is None:
            self.notify(self.operations.reason, severity="warning")
            return
        self._run_plan(token)

    def action_undo(self) -> None:
        """Confirm and roll back the selected journal entry."""
        token = self.operations.acquire("undo")
        if token is None:
            self.notify(self.operations.reason, severity="warning")
            return
        self._run_undo(token)

    @work(group="migrate")
    async def _run_plan(self, token: int) -> None:
        try:
            selection = self._selected_migration()
            if selection is None:
                self.notify("Pick a tool and a target manager")
                return
            tool, target = selection
            try:
                mp = await self.service.plan_migration(tool, target)
            except Exception as exc:
                msg = f"Cannot migrate: {describe_error(exc)}"
                self._write_log(msg)
                self.notify(msg, severity="error")
                return

            row = MigrationPlanRow.from_plan(mp)
            confirmed = await self.app.push_screen_wait(
                ReviewScreen(f"Migrate {mp.tool}", _migration_body(row), can_confirm=row.ok)
            )
            if not confirmed:
                self._write_log("Cancelled.")
                return
            if not root_gate(self.app, row.needs_root):
                msg = "Root authentication failed; nothing was changed."
                self._write_log(msg)
                self.notify(msg, severity="warning")
                return

            try:
                keepalive = sudo_keepalive() if row.needs_root else contextlib.nullcontext()
                async with keepalive:
                    result = await self.service.migrate(mp)
            except Exception as exc:
                msg = f"Migration failed: {describe_error(exc)}"
                self._write_log(msg)
                self.notify(msg, severity="error")
                self.reload_journal()
                self.post_message(self.Changed())
                return

            summary = migration_result_summary(result)
            self.query_one("#migrate-log", Log).write_lines(summary.splitlines())
            severity = "information" if result.entry.state == "done" else "error"
            self.notify(summary, severity=severity)
            self.reload_journal()
            self.post_message(self.Changed())
        finally:
            self.operations.release(token)

    @work(group="migrate")
    async def _run_undo(self, token: int) -> None:
        try:
            row = self._selected_journal_row()
            if row is None:
                self.notify("No journal entry selected")
                return
            if not row.can_undo:
                self.notify(
                    f"Migration #{row.id} is {row.state}; there is nothing to undo",
                    severity="warning",
                )
                return

            entry = self._entries[row.id]
            confirmed = await self.app.push_screen_wait(
                ReviewScreen(f"Undo migration #{row.id}", undo_review_text(entry))
            )
            if not confirmed:
                self._write_log("Cancelled.")
                return

            # The step in flight may have taken effect too, so its inverse may need root.
            attempted = [*entry.steps_done, *([entry.pending] if entry.pending else [])]
            needed = any(s.needs_root for s in attempted)
            if not root_gate(self.app, needed):
                msg = "Root authentication failed; nothing was changed."
                self._write_log(msg)
                self.notify(msg, severity="warning")
                return

            try:
                keepalive = sudo_keepalive() if needed else contextlib.nullcontext()
                async with keepalive:
                    result = await self.service.rollback(row.id)
            except Exception as exc:
                msg = f"Undo failed: {describe_error(exc)}"
                self._write_log(msg)
                self.notify(msg, severity="error")
                self.reload_journal()
                self.post_message(self.Changed())
                return

            summary = migration_result_summary(result)
            self.query_one("#migrate-log", Log).write_lines(summary.splitlines())
            severity = "information" if result.entry.state == "rolled-back" else "error"
            self.notify(summary, severity=severity)
            self.reload_journal()
            self.post_message(self.Changed())
        finally:
            self.operations.release(token)

    def _fill_targets(self, index: int | None) -> None:
        target_select = self.query_one("#migrate-target", Select)
        if index is None or not (0 <= index < len(self._candidates)):
            target_select.set_options([])
            return
        targets = self._candidates[index].targets
        target_select.set_options([(t, t) for t in targets])
        if len(targets) == 1:
            target_select.value = targets[0]

    def _selected_migration(self) -> tuple[str, str] | None:
        tool_val = self.query_one("#migrate-tool", Select).value
        target_val = self.query_one("#migrate-target", Select).value
        if (
            not isinstance(tool_val, int)
            or isinstance(tool_val, bool)
            or not isinstance(target_val, str)
            or not (0 <= tool_val < len(self._candidates))
        ):
            return None
        return self._candidates[tool_val].tool, target_val

    def _selected_journal_row(self) -> JournalRow | None:
        table = self.query_one("#journal-table", DataTable)
        if table.row_count == 0:
            return None
        row_key = table.coordinate_to_cell_key(table.cursor_coordinate).row_key.value
        if row_key is None:
            return None
        return self._journal_rows.get(int(row_key))

    def _write_log(self, text: str) -> None:
        self.query_one("#migrate-log", Log).write_lines(text.splitlines())
