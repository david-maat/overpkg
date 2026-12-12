"""Tests for the Migrate tab of the Textual TUI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from textual.app import App, ComposeResult
from textual.widgets import Button, DataTable, Footer, Log, Select, Static

from overpkg.core.events import Event
from overpkg.core.models import Inventory
from overpkg.tui.common import ReviewScreen
from overpkg.tui.migrate import MigratePane
from tests.fakes import FakeService, sample_inventory, sample_journal, step


class _HostApp(App[None]):
    """Minimal host app mounting only MigratePane, a Footer and a recording root_gate."""

    def __init__(self, service: FakeService, *, allow_root: bool = True) -> None:
        super().__init__()
        self.service = service
        self.gate_calls: list[App[Any]] = []
        self._allow_root = allow_root
        self.root_gate = self._gate

    def _gate(self, app: App[Any]) -> bool:
        self.gate_calls.append(app)
        return self._allow_root

    def compose(self) -> ComposeResult:
        yield MigratePane(self.service, id="migrate-pane")
        yield Footer()


def _log_text(pane: MigratePane) -> str:
    return "\n".join(pane.query_one("#migrate-log", Log).lines)


async def test_load_populates_candidates_target_and_journal() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        await pilot.pause()

        tool_select = pane.query_one("#migrate-tool", Select)
        target_select = pane.query_one("#migrate-target", Select)
        table = pane.query_one("#journal-table", DataTable)

        assert tool_select.value == 0
        assert "ripgrep" in str(tool_select.query_one("#label", Static).render())
        assert target_select.value == "cargo"
        assert table.row_count == 2
        assert table.get_row_at(0)[0] == "2"
        assert table.get_row_at(1)[0] == "1"


async def test_plan_and_migrate_happy_path() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        called = fake.called()
        assert "plan_migration" in called
        assert "migrate" in called
        assert called.index("plan_migration") < called.index("migrate")
        assert ("plan_migration", ("ripgrep", "cargo")) in fake.calls
        assert "ripgrep: done" in _log_text(pane)
        assert app.gate_calls == [app]


async def test_plan_cancel_with_n_does_not_migrate() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("n")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "plan_migration" in fake.called()
        assert "migrate" not in fake.called()
        assert app.gate_calls == []
        assert "Cancelled." in _log_text(pane)


async def test_plan_failure_logs_error_and_skips_review() -> None:
    fake = FakeService(fail_migration_plan=ValueError("not curated"))
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert not isinstance(app.screen, ReviewScreen)
        assert "migrate" not in fake.called()
        assert "not curated" in _log_text(pane)


async def test_plan_aborted_when_root_gate_fails() -> None:
    fake = FakeService()
    app = _HostApp(fake, allow_root=False)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.gate_calls == [app]
        assert "migrate" not in fake.called()
        assert "Root authentication failed" in _log_text(pane)


async def test_plan_without_selection_does_not_call_service() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(Inventory(()), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "plan_migration" not in fake.called()
        assert not isinstance(app.screen, ReviewScreen)


async def test_undo_finished_journal_entry() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        table = pane.query_one("#journal-table", DataTable)
        table.focus()
        await pilot.pause()

        await pilot.press("z")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert ("rollback", 2) in fake.calls
        assert app.gate_calls == []
        assert "fd: rolled-back" in _log_text(pane)


async def test_undo_calls_root_gate_when_steps_done_needed_root() -> None:
    entries = sample_journal()
    entries[0] = replace(entries[0], steps_done=(step("fd", "apt", "remove", root=True),))
    fake = FakeService(journal_result=entries)
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#journal-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("z")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.gate_calls == [app]
        assert ("rollback", 2) in fake.calls


async def test_undo_rolled_back_entry_is_rejected() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        table = pane.query_one("#journal-table", DataTable)
        table.focus()
        table.move_cursor(row=1)
        await pilot.pause()

        await pilot.press("z")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert not isinstance(app.screen, ReviewScreen)
        assert "rollback" not in fake.called()


async def test_log_event_only_writes_while_migrating() -> None:
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        fake.on_event = pane.log_event
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        pane.log_event(Event("adapter-start", "apt", "before-migration"))
        assert "before-migration" not in _log_text(pane)

        await pilot.press("m")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        pane.log_event(Event("adapter-done", "apt", "after-migration"))

        text = _log_text(pane)
        assert "smoke-start" in text
        assert "smoke-done" in text
        assert "before-migration" not in text
        assert "after-migration" not in text


async def test_multiline_migration_summary_writes_each_line_and_notifies_full_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    multiline = "ripgrep: done (All 2 steps succeeded)\nwarning: leftover config in /etc/rg"
    monkeypatch.setattr("overpkg.tui.migrate.migration_result_summary", lambda _res: multiline)

    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        notifications: list[str] = []
        orig_notify = app.notify

        def record_notify(message: str, *args: Any, **kwargs: Any) -> None:
            notifications.append(message)
            orig_notify(message, *args, **kwargs)

        app.notify = record_notify  # type: ignore[method-assign]

        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        lines = list(pane.query_one("#migrate-log", Log).lines)
        assert "ripgrep: done (All 2 steps succeeded)" in lines
        assert "warning: leftover config in /etc/rg" in lines
        assert multiline in notifications


async def test_migrate_and_undo_use_sudo_keepalive_only_when_root_needed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []

    @asynccontextmanager
    async def fake_keepalive(*_args: Any, **_kwargs: Any) -> AsyncIterator[None]:
        events.append("enter")
        try:
            yield
        finally:
            events.append("exit")

    monkeypatch.setattr("overpkg.tui.migrate.sudo_keepalive", fake_keepalive)

    # 1. Migrate ripgrep (apt -> cargo, needs root): keepalive enters & exits.
    fake = FakeService()
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#migrate-plan", Button).focus()
        await pilot.pause()

        await pilot.press("m")
        await pilot.pause()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert events == ["enter", "exit"]

        # 2. Undo default journal entry (non-root steps): keepalive NOT entered.
        events.clear()
        pane.query_one("#journal-table", DataTable).focus()
        await pilot.pause()
        await pilot.press("z")
        await pilot.pause()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert events == []

    # 3. Undo journal entry with a root step: keepalive enters & exits.
    entries = sample_journal()
    entries[0] = replace(entries[0], steps_done=(step("fd", "apt", "remove", root=True),))
    app_root = _HostApp(FakeService(journal_result=entries))
    async with app_root.run_test(size=(120, 40)) as pilot:
        pane = app_root.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#journal-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("z")
        await pilot.pause()
        await pilot.press("y")
        await app_root.workers.wait_for_complete()
        await pilot.pause()
        assert events == ["enter", "exit"]


async def test_undo_calls_root_gate_when_only_the_pending_step_needed_root() -> None:
    """An interrupted migration whose root step never finished may still need root to undo."""
    entries = sample_journal()
    entries[0] = replace(
        entries[0], state="running", pending=step("fd", "apt", "remove", root=True)
    )
    fake = FakeService(journal_result=entries)
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one("#migrate-pane", MigratePane)
        pane.load(sample_inventory(), ["apt", "cargo", "npm"])
        pane.query_one("#journal-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("z")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.gate_calls == [app]
        assert ("rollback", 2) in fake.calls
