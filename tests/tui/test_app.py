"""Tests for the main Textual TUI application (`OverpkgApp`)."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from textual.app import App
from textual.widgets import Button, DataTable, Input, Log, Select, Static, TabbedContent, Tree

from overpkg.core.events import Event, EventSink
from overpkg.core.models import Installed, OutdatedReport, Scope, Update
from overpkg.tui.app import OverpkgApp
from overpkg.tui.common import ReviewScreen
from tests.fakes import FakeService, sample_journal, sample_outdated, step


def _make_harness(
    *,
    gate_result: bool = True,
    fail_execute: Exception | None = None,
) -> tuple[OverpkgApp, list[FakeService], list[App[Any]]]:
    """Build an OverpkgApp wired to a FakeService and a recording root gate."""
    created: list[FakeService] = []
    gate_calls: list[App[Any]] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(on_event=sink, fail_execute=fail_execute)
        created.append(svc)
        return svc

    def gate(app: App[Any]) -> bool:
        gate_calls.append(app)
        return gate_result

    return OverpkgApp(factory, root_gate=gate), created, gate_calls


def _tree_labels(tree: Tree[Any]) -> list[str]:
    """Collect every rendered node label in `tree` recursively."""
    labels: list[str] = []

    def walk(node: Any) -> None:
        labels.append(str(node.label))
        for child in node.children:
            walk(child)

    walk(tree.root)
    return labels


async def test_initial_load_populates_tabs_and_failures() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        pkg_table = app.query_one("#packages-table", DataTable)
        upd_table = app.query_one("#updates-table", DataTable)
        dupes_tree = app.query_one("#dupes-tree", Tree)
        failures = app.query_one("#failures", Static)

        assert pkg_table.row_count == 4
        assert upd_table.row_count == 3
        labels = _tree_labels(dupes_tree)
        assert "rg" in labels
        assert any("★ /home/user/.cargo/bin/rg" in label for label in labels)
        assert any("/usr/bin/rg" in label for label in labels)
        assert failures.display is True
        assert "pipx exploded" in str(failures.content)


async def test_filter_by_name_and_manager() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        pkg_table = app.query_one("#packages-table", DataTable)
        filter_input = app.query_one("#filter", Input)
        manager_select = app.query_one("#manager", Select)

        filter_input.focus()
        await pilot.press("r", "i", "p")
        await pilot.pause()
        assert pkg_table.row_count == 1

        filter_input.value = ""
        await pilot.pause()
        assert pkg_table.row_count == 4

        manager_select.value = "apt"
        await pilot.pause()
        assert pkg_table.row_count == 2


async def test_upgrade_happy_path() -> None:
    app, created, gate_calls = _make_harness(gate_result=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        app.query_one(TabbedContent).active = "updates"
        upd_table = app.query_one("#updates-table", DataTable)
        upd_table.focus()
        await pilot.pause()

        # Select bat (row 0) and curl (row 1).
        await pilot.press("space", "down", "space")
        await pilot.pause()

        await pilot.press("u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        called = fake.called()
        plan_idx = called.index("plan_upgrades")
        sim_idx = called.index("simulate")
        exec_idx = called.index("execute")
        assert plan_idx < sim_idx < exec_idx

        expected = sample_outdated().updates[:2]
        plan_arg = next(arg for name, arg in fake.calls if name == "plan_upgrades")
        assert plan_arg == expected
        assert len(gate_calls) == 1

        status = app.query_one("#updates-status", Static)
        assert str(status.content) == "All 2 steps succeeded"

        log_lines = list(app.query_one("#updates-log", Log).lines)
        assert any("[cargo] step-start" in line for line in log_lines)
        assert any("upgrade bat (cargo)" in line for line in log_lines)


async def test_upgrade_cancel_does_not_execute() -> None:
    app, created, gate_calls = _make_harness(gate_result=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("n")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "execute" not in fake.called()
        assert gate_calls == []
        assert "Cancelled." in app.query_one("#updates-log", Log).lines


async def test_upgrade_blocked_when_root_gate_fails() -> None:
    app, created, gate_calls = _make_harness(gate_result=False)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        # Select curl (row 1, SYSTEM scope -> needs_root=True).
        await pilot.press("down", "space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert len(gate_calls) == 1
        assert "execute" not in fake.called()
        log_lines = list(app.query_one("#updates-log", Log).lines)
        assert any("Root authentication failed" in line for line in log_lines)


async def test_upgrade_with_nothing_selected_does_not_plan() -> None:
    app, created, _gate_calls = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        await pilot.press("u")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "plan_upgrades" not in fake.called()


async def test_execute_error_is_handled_and_logged() -> None:
    app, created, _gate_calls = _make_harness(fail_execute=RuntimeError("boom"))
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert "execute" in fake.called()
        log_lines = list(app.query_one("#updates-log", Log).lines)
        assert any("boom" in line for line in log_lines)


async def test_tab_filter_and_select_all_bindings() -> None:
    app, _created, _gate_calls = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        tabs = app.query_one(TabbedContent)
        await pilot.press("2")
        await pilot.pause()
        assert tabs.active == "updates"

        # Toggle all on, then all off with 'a'.
        await pilot.press("a")
        await pilot.pause()
        upd_table = app.query_one("#updates-table", DataTable)
        assert all(upd_table.get_row_at(i)[0] == "✓" for i in range(upd_table.row_count))

        await pilot.press("a")
        await pilot.pause()
        assert all(upd_table.get_row_at(i)[0] == "" for i in range(upd_table.row_count))

        await pilot.press("3")
        await pilot.pause()
        assert tabs.active == "dupes"

        await pilot.press("slash")
        await pilot.pause()
        assert tabs.active == "packages"
        assert app.focused is app.query_one("#filter", Input)


async def test_migration_events_reach_migrate_log_through_the_app() -> None:
    app, created, gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.press("4")
        await pilot.pause()
        app.query_one("#migrate-plan").focus()
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        log = "\n".join(str(line) for line in app.query_one("#migrate-log", Log).lines)
        assert "[cargo] smoke-start: ripgrep" in log
        assert "ripgrep: done" in log
        called = created[0].called()
        migrate_idx = called.index("migrate")
        assert "inventory" in called[migrate_idx + 1 :]
        assert "journal" in called[migrate_idx + 1 :]
        assert len(gates) == 1  # removing the apt package needs root


async def test_broken_journal_does_not_hide_failures() -> None:
    def factory(sink: EventSink) -> FakeService:
        return FakeService(on_event=sink, fail_journal=NotImplementedError())

    app = OverpkgApp(factory, root_gate=lambda _app: True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert "pipx exploded" in str(app.query_one("#failures", Static).content)
        log = "\n".join(str(line) for line in app.query_one("#migrate-log", Log).lines)
        assert "Cannot read the journal: NotImplementedError" in log


async def _wait_for_call(fake: FakeService, method: str) -> None:
    """Wait until `method` has been recorded on `fake`."""
    async with asyncio.timeout(5.0):
        while method not in fake.called():  # noqa: ASYNC110 - FakeService.calls is a plain list
            await asyncio.sleep(0.01)


async def test_updates_table_shows_scope_arch_and_plans_exact_update() -> None:
    system = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.SYSTEM, arch="x86_64")
    user = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.USER, arch="x86_64")
    system_update = Update(system, "2.10.38")
    user_update = Update(user, "2.10.38")
    outdated = OutdatedReport((system_update, user_update), ())

    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(outdated_result=outdated, on_event=sink)
        created.append(svc)
        return svc

    app = OverpkgApp(factory, root_gate=lambda _app: True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        fake = created[0]
        app.query_one(TabbedContent).active = "updates"
        upd_table = app.query_one("#updates-table", DataTable)
        upd_table.focus()
        await pilot.pause()

        assert upd_table.get_row_at(0) == [
            "",
            "org.gimp.GIMP",
            "flatpak",
            "system",
            "x86_64",
            "2.10.36",
            "2.10.38",
        ]
        assert upd_table.get_row_at(1) == [
            "",
            "org.gimp.GIMP",
            "flatpak",
            "user",
            "x86_64",
            "2.10.36",
            "2.10.38",
        ]

        # Select only the user row (row 1).
        await pilot.press("down", "space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)

        body = str(app.screen.query_one("#review-body", Static).content)
        assert "(flatpak, user, x86_64)" in body
        assert "None" not in body

        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        plan_arg = next(arg for name, arg in fake.calls if name == "plan_upgrades")
        assert isinstance(plan_arg, tuple)
        assert len(plan_arg) == 1
        assert plan_arg[0] is user_update


async def test_upgrade_ignores_second_trigger_while_executing() -> None:
    exec_hold = threading.Event()
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(on_event=sink, holds={"execute": exec_hold})
        created.append(svc)
        return svc

    app = OverpkgApp(factory, root_gate=lambda _app: True)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            fake = created[0]
            app.query_one(TabbedContent).active = "updates"
            app.query_one("#updates-table", DataTable).focus()
            await pilot.pause()

            # Select bat and curl, start upgrade, confirm review.
            await pilot.press("space", "down", "space", "u")
            await pilot.pause()
            assert isinstance(app.screen, ReviewScreen)

            await pilot.press("y")
            await _wait_for_call(fake, "execute")
            await pilot.pause()

            upgrade_btn = app.query_one("#upgrade", Button)
            assert upgrade_btn.disabled is True
            assert upgrade_btn.tooltip is not None
            assert "upgrade" in str(upgrade_btn.tooltip)
            assert app.query_one("#migrate-plan", Button).disabled is True
            assert app.query_one("#undo", Button).disabled is True

            # Pressing 'u' again while executing must not cancel or open a second review.
            await pilot.press("u")
            await pilot.pause()
            assert not isinstance(app.screen, ReviewScreen)
            assert fake.called().count("plan_upgrades") == 1

            exec_hold.set()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert str(app.query_one("#updates-status", Static).content) == "All 2 steps succeeded"
            log_lines = list(app.query_one("#updates-log", Log).lines)
            assert any("upgrade bat (cargo)" in line for line in log_lines)
            assert any("upgrade curl (apt)" in line for line in log_lines)
            assert app.operations.busy is False
            assert upgrade_btn.disabled is False
            assert upgrade_btn.tooltip is None
    finally:
        exec_hold.set()


async def test_upgrade_blocked_while_migration_running() -> None:
    migrate_hold = threading.Event()
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(on_event=sink, holds={"migrate": migrate_hold})
        created.append(svc)
        return svc

    app = OverpkgApp(factory, root_gate=lambda _app: True)
    try:
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            await pilot.pause()

            fake = created[0]
            # Select an update row first.
            app.query_one(TabbedContent).active = "updates"
            app.query_one("#updates-table", DataTable).focus()
            await pilot.pause()
            await pilot.press("space")
            await pilot.pause()

            # Start a migration and hold it mid-flight.
            await pilot.press("4")
            await pilot.pause()
            app.query_one("#migrate-plan", Button).focus()
            await pilot.press("m")
            await pilot.pause()
            assert isinstance(app.screen, ReviewScreen)
            await pilot.press("y")
            await _wait_for_call(fake, "migrate")
            await pilot.pause()

            # Switch back to updates and press 'u': must be blocked by the shared guard.
            await pilot.press("2")
            await pilot.pause()
            assert app.query_one("#upgrade", Button).disabled is True
            await pilot.press("u")
            await pilot.pause()

            assert not isinstance(app.screen, ReviewScreen)
            assert "plan_upgrades" not in fake.called()

            migrate_hold.set()
            await app.workers.wait_for_complete()
            await pilot.pause()
            await app.workers.wait_for_complete()
            await pilot.pause()

            assert app.operations.busy is False
            assert app.query_one("#upgrade", Button).disabled is False
            assert app.query_one("#upgrade", Button).tooltip is None
    finally:
        migrate_hold.set()


async def test_cancelled_review_releases_operation_guard() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        await pilot.press("space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        assert app.operations.busy is True

        await pilot.press("n")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.operations.busy is False
        assert app.query_one("#upgrade", Button).disabled is False
        assert app.query_one("#upgrade", Button).tooltip is None


async def test_upgrade_survives_root_gate_exception() -> None:
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(on_event=sink)
        created.append(svc)
        return svc

    def broken_gate(_app: App[Any]) -> bool:
        raise FileNotFoundError("sudo missing")

    app = OverpkgApp(factory, root_gate=broken_gate)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        notifications: list[str] = []
        orig_notify = app.notify

        def record_notify(message: str, *args: Any, **kwargs: Any) -> None:
            notifications.append(message)
            orig_notify(message, *args, **kwargs)

        app.notify = record_notify  # type: ignore[method-assign]

        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        # Select curl (row 1, SYSTEM scope -> needs_root=True).
        await pilot.press("down", "space", "u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.is_running
        assert "execute" not in created[0].called()
        assert any("Root authentication failed" in msg for msg in notifications)
        assert app.operations.busy is False


async def test_migrate_survives_root_gate_exception() -> None:
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(on_event=sink)
        created.append(svc)
        return svc

    def broken_gate(_app: App[Any]) -> bool:
        raise FileNotFoundError("sudo missing")

    app = OverpkgApp(factory, root_gate=broken_gate)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        notifications: list[str] = []
        orig_notify = app.notify

        def record_notify(message: str, *args: Any, **kwargs: Any) -> None:
            notifications.append(message)
            orig_notify(message, *args, **kwargs)

        app.notify = record_notify  # type: ignore[method-assign]

        await pilot.press("4")
        await pilot.pause()
        app.query_one("#migrate-plan", Button).focus()
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.is_running
        assert "migrate" not in created[0].called()
        assert any("Root authentication failed" in msg for msg in notifications)
        assert app.operations.busy is False


async def test_undo_survives_root_gate_exception() -> None:
    entries = sample_journal()
    entries[0] = replace(entries[0], steps_done=(step("fd", "apt", "remove", root=True),))
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(journal_result=entries, on_event=sink)
        created.append(svc)
        return svc

    def broken_gate(_app: App[Any]) -> bool:
        raise FileNotFoundError("sudo missing")

    app = OverpkgApp(factory, root_gate=broken_gate)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        notifications: list[str] = []
        orig_notify = app.notify

        def record_notify(message: str, *args: Any, **kwargs: Any) -> None:
            notifications.append(message)
            orig_notify(message, *args, **kwargs)

        app.notify = record_notify  # type: ignore[method-assign]

        await pilot.press("4")
        await pilot.pause()
        app.query_one("#journal-table", DataTable).focus()
        await pilot.press("z")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert app.is_running
        assert "rollback" not in created[0].called()
        assert any("Root authentication failed" in msg for msg in notifications)
        assert app.operations.busy is False


async def test_migrate_triggers_full_app_refresh() -> None:
    app, created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        await pilot.press("4")
        await pilot.pause()
        app.query_one("#migrate-plan", Button).focus()
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        called = created[0].called()
        migrate_idx = called.index("migrate")
        assert "inventory" in called[migrate_idx + 1 :]


async def test_failed_migrate_logs_error_and_refreshes_app() -> None:
    created: list[FakeService] = []

    def factory(sink: EventSink) -> FakeService:
        svc = FakeService(
            on_event=sink,
            fail_migrate=ValueError("Refusing: apt would also remove libfoo"),
        )
        created.append(svc)
        return svc

    app = OverpkgApp(factory, root_gate=lambda _app: True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        await pilot.press("4")
        await pilot.pause()
        app.query_one("#migrate-plan", Button).focus()
        await pilot.press("m")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        log = "\n".join(str(line) for line in app.query_one("#migrate-log", Log).lines)
        assert "Refusing: apt would also remove libfoo" in log
        called = created[0].called()
        migrate_idx = called.index("migrate")
        assert "inventory" in called[migrate_idx + 1 :]


async def test_undo_triggers_full_app_refresh() -> None:
    app, created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        await pilot.press("4")
        await pilot.pause()
        app.query_one("#journal-table", DataTable).focus()
        await pilot.press("z")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        await app.workers.wait_for_complete()
        await pilot.pause()

        called = created[0].called()
        rollback_idx = called.index("rollback")
        assert "inventory" in called[rollback_idx + 1 :]


async def test_cross_thread_event_routed_by_emission_operation() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        token = app.operations.acquire("migrate")
        assert token is not None
        ev = Event("smoke-start", "cargo", "from-worker-thread")
        thread = threading.Thread(target=app._on_service_event_threadsafe, args=(ev,))
        thread.start()
        thread.join()
        app.operations.release(token)

        await pilot.pause()

        migrate_lines = list(app.query_one("#migrate-log", Log).lines)
        updates_lines = list(app.query_one("#updates-log", Log).lines)
        assert any("[cargo] smoke-start: from-worker-thread" in line for line in migrate_lines)
        assert not any("from-worker-thread" in line for line in updates_lines)


async def test_quit_blocked_while_operation_guard_held_and_exits_after_release() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        notifications: list[tuple[str, str]] = []
        orig_notify = app.notify

        def record_notify(
            message: str, *args: Any, severity: str = "information", **kwargs: Any
        ) -> None:
            notifications.append((message, severity))
            orig_notify(message, *args, severity=severity, **kwargs)  # type: ignore[arg-type]

        app.notify = record_notify  # type: ignore[method-assign]

        token = app.operations.acquire("upgrade")
        assert token is not None

        for key in ("q", "ctrl+q", "ctrl+c"):
            await pilot.press(key)
            await pilot.pause()
            assert app.is_running is True

        assert len(notifications) == 3
        assert all(sev == "warning" for _msg, sev in notifications)
        assert all("upgrade" in msg for msg, _sev in notifications)

        app.operations.release(token)
        await pilot.press("q")
        await pilot.pause()
        assert app.is_running is False


async def test_ctrl_q_exits_once_operation_guard_released() -> None:
    app, _created, _gates = _make_harness()
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        token = app.operations.acquire("migrate")
        assert token is not None
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.is_running is True

        app.operations.release(token)
        await pilot.press("ctrl+q")
        await pilot.pause()
        assert app.is_running is False


async def test_upgrade_uses_sudo_keepalive_only_when_root_needed(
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

    monkeypatch.setattr("overpkg.tui.app.sudo_keepalive", fake_keepalive)

    app, _created, _gates = _make_harness(gate_result=True)
    async with app.run_test(size=(120, 40)) as pilot:
        await app.workers.wait_for_complete()
        await pilot.pause()

        app.query_one(TabbedContent).active = "updates"
        app.query_one("#updates-table", DataTable).focus()
        await pilot.pause()

        # Row 0 is bat (cargo, USER -> needs_root=False).
        await pilot.press("space", "u")
        await pilot.pause()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert events == []

        # Row 1 is curl (apt, SYSTEM -> needs_root=True).
        app.query_one("#updates-table", DataTable).focus()
        await pilot.press("down", "space", "u")
        await pilot.pause()
        await pilot.press("y")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert events == ["enter", "exit"]
