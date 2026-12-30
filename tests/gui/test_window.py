"""Tests for the PySide6 MainWindow against FakeService."""

from __future__ import annotations

import asyncio
import threading

import pytest

pytest.importorskip("PySide6.QtWidgets")

from collections.abc import Callable, Iterator

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QLineEdit, QPushButton, QStackedWidget, QTableView

from overpkg.core.events import EventSink
from overpkg.core.models import Installed, Inventory, OutdatedReport, Scope, Update
from overpkg.gui.migrate import MigrateTab
from overpkg.gui.window import MainWindow
from tests.fakes import FakeService, sample_outdated


@pytest.fixture
def make_window(qtbot) -> Iterator[Callable[..., tuple[MainWindow, FakeService]]]:
    """Build a MainWindow backed by a FakeService, closing all created windows on teardown."""
    created: list[tuple[MainWindow, list[threading.Event]]] = []

    def _build(
        *,
        fail_execute: Exception | None = None,
        fail_journal: Exception | None = None,
        fail_migrate: Exception | None = None,
        fail_rollback: Exception | None = None,
        outdated_result: OutdatedReport | None = None,
        holds: dict[str, threading.Event] | None = None,
        service_factory: Callable[[EventSink], FakeService] | None = None,
    ) -> tuple[MainWindow, FakeService]:
        holder: list[FakeService] = []

        def factory(sink: EventSink) -> FakeService:
            if service_factory is not None:
                service = service_factory(sink)
            else:
                service = FakeService(
                    on_event=sink,
                    outdated_result=(
                        outdated_result if outdated_result is not None else sample_outdated()
                    ),
                    fail_execute=fail_execute,
                    fail_journal=fail_journal,
                    fail_migrate=fail_migrate,
                    fail_rollback=fail_rollback,
                    holds=holds or {},
                )
            holder.append(service)
            return service

        window = MainWindow(factory)
        qtbot.addWidget(window)
        created.append((window, list((holds or {}).values())))
        qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
        return window, holder[0]

    yield _build

    for window, events in created:
        for ev in events:
            ev.set()
        window.close()


def _check_updates(window: MainWindow, names: set[str]) -> None:
    model = window.updates_model
    for row_idx, row in enumerate(model.rows):
        if row.name in names:
            index = model.index(row_idx, 0)
            assert model.setData(index, Qt.CheckState.Checked.value, Qt.ItemDataRole.CheckStateRole)


def test_initial_load_populates_tabs_and_status(make_window):
    window, _ = make_window()

    pages = window.findChild(QStackedWidget, "pages")
    assert pages is not None
    assert [pages.widget(i).objectName() for i in range(pages.count())] == [
        "installed_page",
        "updates_page",
        "duplicates_page",
        "migrate_tab",
        "releases_page",
        "settings_page",
    ]
    assert window.current_page() == "installed"
    assert window.findChild(QTableView, "packages_view") is not None
    assert window.findChild(QTableView, "updates_view") is not None
    assert window.findChild(MigrateTab, "migrate_tab") is not None

    assert window.packages_model.rowCount() == 4
    assert window.updates_model.rowCount() == 3

    dupes = window.duplicates_page.dupes
    assert [d.command for d in dupes] == ["rg"]
    assert dupes[0].winner.manager == "cargo"
    assert [c.manager for c in dupes[0].shadowed] == ["apt"]

    counts = {k: b.count.text() for k, b in window.sidebar.buttons.items()}
    assert counts["installed"] == "4"
    assert counts["updates"] == "3"
    assert counts["duplicates"] == "1"

    status = window.statusBar().currentMessage()
    assert "4 packages" in status
    assert "3 updates" in status
    assert "pipx" in status
    assert len(window.failures) == 1


def test_packages_search_and_manager_filter(make_window):
    window, _ = make_window()
    search = window.findChild(QLineEdit, "search")
    manager = window.findChild(QComboBox, "manager")
    assert search is not None
    assert manager is not None

    search.setText("rip")
    assert window.packages_proxy.rowCount() == 1
    assert window.packages_proxy.visible_rows()[0].name == "ripgrep"

    search.clear()
    assert window.packages_proxy.rowCount() == 4

    apt_index = manager.findData("apt")
    assert apt_index > 0
    manager.setCurrentIndex(apt_index)
    assert window.packages_proxy.rowCount() == 2

    all_index = manager.findData(None)
    assert all_index == 0
    manager.setCurrentIndex(all_index)
    assert window.packages_proxy.rowCount() == 4


def test_select_all_toggles_updates(make_window):
    window, _ = make_window()
    select_all = window.findChild(QPushButton, "select_all")
    assert select_all is not None

    select_all.click()
    assert len(window.updates_model.checked_rows()) == 3
    select_all.click()
    assert window.updates_model.checked_rows() == []


def test_upgrade_happy_path(qtbot, make_window):
    window, fake = make_window()
    _check_updates(window, {"bat", "curl"})

    seen: list[tuple[str, str, bool]] = []

    def confirm(_parent: object, title: str, body: str, can_confirm: bool) -> bool:
        seen.append((title, body, can_confirm))
        return True

    window.confirm = confirm
    upgrade_button = window.findChild(QPushButton, "upgrade_button")
    assert upgrade_button is not None
    upgrade_button.click()

    qtbot.waitUntil(lambda: "execute" in fake.called(), timeout=3000)
    qtbot.waitUntil(lambda: window.last_report is not None, timeout=3000)

    called = fake.called()
    assert called.index("plan_upgrades") < called.index("simulate") < called.index("execute")

    planned_arg = next(arg for name, arg in fake.calls if name == "plan_upgrades")
    assert isinstance(planned_arg, tuple)
    planned_updates: tuple[Update, ...] = planned_arg
    assert [u.package.name for u in planned_updates] == ["bat", "curl"]

    assert len(seen) == 1
    title, body, can_confirm = seen[0]
    assert "2" in title
    assert "upgrade curl" in body
    assert can_confirm is True

    assert window.progress is not None
    text = window.progress.text
    assert "[cargo] step-start" in text
    assert "All 2 steps succeeded" in text


def test_upgrade_cancelled_does_not_execute(qtbot, make_window):
    window, fake = make_window()
    _check_updates(window, {"bat"})

    confirmed = False

    def deny(_parent: object, _title: str, _body: str, _can_confirm: bool) -> bool:
        nonlocal confirmed
        confirmed = True
        return False

    window.confirm = deny
    upgrade_button = window.findChild(QPushButton, "upgrade_button")
    assert upgrade_button is not None
    upgrade_button.click()

    qtbot.waitUntil(lambda: confirmed, timeout=3000)
    qtbot.wait(300)
    assert "execute" not in fake.called()
    assert window.statusBar().currentMessage() == "Upgrade cancelled"


def test_upgrade_with_no_selection_does_not_plan(qtbot, make_window):
    window, fake = make_window()
    upgrade_button = window.findChild(QPushButton, "upgrade_button")
    assert upgrade_button is not None
    upgrade_button.click()

    qtbot.wait(100)
    assert "plan_upgrades" not in fake.called()
    assert window.statusBar().currentMessage() == "Select updates first"


def test_upgrade_execute_error_shows_in_progress(qtbot, make_window):
    window, _ = make_window(fail_execute=RuntimeError("boom"))
    _check_updates(window, {"bat"})
    window.confirm = lambda _p, _t, _b, _c: True

    upgrade_button = window.findChild(QPushButton, "upgrade_button")
    assert upgrade_button is not None
    upgrade_button.click()

    qtbot.waitUntil(lambda: window.last_error is not None, timeout=3000)
    assert window.progress is not None
    assert "boom" in window.progress.text
    assert "boom" in window.statusBar().currentMessage()


def test_refresh_preserves_manager_and_handles_error(qtbot, monkeypatch, make_window):
    window, fake = make_window()
    manager = window.findChild(QComboBox, "manager")
    assert manager is not None

    manager.setCurrentIndex(manager.findData("apt"))
    assert window.packages_proxy.rowCount() == 2

    prev_calls = len(fake.calls)
    window.refresh()
    qtbot.waitUntil(lambda: window.pages.isEnabled(), timeout=3000)
    assert len(fake.calls) > prev_calls
    assert manager.currentData() == "apt"
    assert window.packages_proxy.rowCount() == 2

    window.migrate_tab.status_message.emit("Migrated ripgrep")
    assert window.statusBar().currentMessage() == "Migrated ripgrep"

    async def broken_inventory():
        raise RuntimeError("refresh failed")

    monkeypatch.setattr(fake, "inventory", broken_inventory)
    window.refresh()
    qtbot.waitUntil(lambda: window.last_error is not None, timeout=3000)
    assert "refresh failed" in window.statusBar().currentMessage()
    assert window.pages.isEnabled()


def test_broken_journal_keeps_status_and_logs(qtbot, make_window):
    window, _ = make_window(fail_journal=NotImplementedError())
    log = window.migrate_tab.migrate_log
    qtbot.waitUntil(lambda: "Cannot read the journal" in log.toPlainText(), timeout=3000)
    assert "NotImplementedError" in log.toPlainText()
    assert "4 packages" in window.statusBar().currentMessage()


def test_upgrade_selects_exact_flatpak_user_instance(qtbot, make_window):
    user = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.USER, arch="x86_64")
    system = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.SYSTEM, arch="x86_64")
    system_update = Update(system, "2.10.38")
    user_update = Update(user, "2.10.38")
    outdated = OutdatedReport((system_update, user_update), ())

    window, fake = make_window(outdated_result=outdated)
    headers = [
        window.updates_model.headerData(i, Qt.Orientation.Horizontal)
        for i in range(window.updates_model.columnCount())
    ]
    assert headers == ["Package", "Manager", "Installed", "Available", ""]

    user_indexes = [i for i, row in enumerate(window.updates_model.rows) if row.scope == "user"]
    assert len(user_indexes) == 1
    assert window.updates_model.setData(
        window.updates_model.index(user_indexes[0], 0),
        Qt.CheckState.Checked.value,
        Qt.ItemDataRole.CheckStateRole,
    )

    bodies: list[str] = []

    def confirm(_parent: object, _title: str, body: str, _can_confirm: bool) -> bool:
        bodies.append(body)
        return True

    window.confirm = confirm
    window.upgrade()
    qtbot.waitUntil(lambda: window.last_report is not None, timeout=3000)

    planned = next(arg for name, arg in fake.calls if name == "plan_upgrades")
    assert isinstance(planned, tuple)
    assert len(planned) == 1
    assert planned[0] is user_update
    assert len(bodies) == 1
    assert "(flatpak, user, x86_64)" in bodies[0]
    assert "None" not in bodies[0]


def test_upgrade_selects_exact_flatpak_system_instance(qtbot, make_window):
    user = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.USER, arch="x86_64")
    system = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.SYSTEM, arch="x86_64")
    system_update = Update(system, "2.10.38")
    user_update = Update(user, "2.10.38")
    outdated = OutdatedReport((system_update, user_update), ())

    window, fake = make_window(outdated_result=outdated)
    system_indexes = [i for i, row in enumerate(window.updates_model.rows) if row.scope == "system"]
    assert len(system_indexes) == 1
    assert window.updates_model.setData(
        window.updates_model.index(system_indexes[0], 0),
        Qt.CheckState.Checked.value,
        Qt.ItemDataRole.CheckStateRole,
    )

    window.confirm = lambda _p, _t, _b, _c: True
    window.upgrade()
    qtbot.waitUntil(lambda: window.last_report is not None, timeout=3000)

    planned = next(arg for name, arg in fake.calls if name == "plan_upgrades")
    assert isinstance(planned, tuple)
    assert len(planned) == 1
    assert planned[0] is system_update


def test_operation_guard_blocks_double_upgrade(qtbot, make_window):
    hold = threading.Event()
    window, fake = make_window(holds={"simulate": hold})
    _check_updates(window, {"bat"})

    confirms: list[str] = []

    def confirm(_parent: object, title: str, _body: str, _can_confirm: bool) -> bool:
        confirms.append(title)
        return True

    window.confirm = confirm
    try:
        window.upgrade_button.click()
        qtbot.waitUntil(lambda: "simulate" in fake.called(), timeout=3000)
        assert not window.upgrade_button.isEnabled()
        assert "upgrade" in window.upgrade_button.toolTip().lower()

        window.upgrade()
        assert "upgrade" in window.statusBar().currentMessage().lower()
    finally:
        hold.set()

    qtbot.waitUntil(
        lambda: (
            window.last_report is not None
            and not window.operations.busy
            and window.pages.isEnabled()  # the refresh after an upgrade disables every page
        ),
        timeout=3000,
    )
    assert fake.called().count("plan_upgrades") == 1
    assert len(confirms) == 1
    assert window.upgrade_button.isEnabled()
    assert window.upgrade_button.toolTip() == ""


def test_operation_guard_blocks_migrate_during_upgrade(qtbot, make_window):
    hold = threading.Event()
    window, fake = make_window(holds={"simulate": hold})
    _check_updates(window, {"bat"})
    window.confirm = lambda _p, _t, _b, _c: True

    try:
        window.upgrade()
        qtbot.waitUntil(lambda: "simulate" in fake.called(), timeout=3000)
        assert not window.migrate_tab.plan_button.isEnabled()
        assert "upgrade" in window.migrate_tab.plan_button.toolTip().lower()

        window.migrate_tab.plan()
        qtbot.wait(100)
        assert "plan_migration" not in fake.called()
    finally:
        hold.set()

    qtbot.waitUntil(
        lambda: (
            window.last_report is not None
            and not window.operations.busy
            and window.pages.isEnabled()  # the refresh after an upgrade disables every page
        ),
        timeout=3000,
    )
    assert window.migrate_tab.plan_button.isEnabled()
    assert window.migrate_tab.plan_button.toolTip() == ""


def test_operation_guard_idle_after_cancelled_confirm(qtbot, make_window):
    window, _ = make_window()
    _check_updates(window, {"bat"})

    asked = False

    def deny(_p: object, _t: str, _b: str, _c: bool) -> bool:
        nonlocal asked
        asked = True
        return False

    window.confirm = deny
    window.upgrade()
    qtbot.waitUntil(lambda: asked, timeout=3000)
    assert not window.operations.busy
    assert window.upgrade_button.isEnabled()

    # Also verify undo acquires the guard before confirm and releases when cancelled.
    qtbot.waitUntil(lambda: window.migrate_tab.journal_model.rowCount() > 0, timeout=3000)
    window.migrate_tab.journal_view.selectRow(0)
    seen_active: list[str | None] = []

    def deny_undo(_p: object, _t: str, _b: str, _c: bool) -> bool:
        seen_active.append(window.operations.active)
        return False

    window.migrate_tab.confirm = deny_undo
    window.migrate_tab.undo()
    assert seen_active == ["undo"]
    assert not window.operations.busy
    assert window.migrate_tab.undo_button.isEnabled()


def test_close_deferred_until_running_upgrade_finishes(qtbot, make_window):
    hold = threading.Event()
    window, fake = make_window(holds={"execute": hold})
    window.show()
    _check_updates(window, {"bat"})
    window.confirm = lambda _p, _t, _b, _c: True

    try:
        window.upgrade()
        qtbot.waitUntil(lambda: "execute" in fake.called(), timeout=3000)
        closed = window.close()
        assert closed is False
        assert window.isVisible()
        assert window.runner._thread.is_alive()
        assert "upgrade" in window.statusBar().currentMessage()
    finally:
        hold.set()

    qtbot.waitUntil(lambda: not window.isVisible(), timeout=3000)
    assert window.progress is not None
    assert "All 1 step succeeded" in window.progress.text
    assert not window.runner._thread.is_alive()


def test_stale_refresh_does_not_overwrite_newer_refresh(qtbot, make_window):
    first_gate = threading.Event()
    first_started = threading.Event()
    inv_old = Inventory((Installed("cargo", "oldpkg", "1.0", Scope.USER),), ())
    inv_new = Inventory(
        (
            Installed("cargo", "newpkg-a", "2.0", Scope.USER),
            Installed("apt", "newpkg-b", "3.0", Scope.SYSTEM),
        ),
        (),
    )

    class _RacingService(FakeService):
        def __init__(self, sink: EventSink) -> None:
            super().__init__(on_event=sink)
            self._inv_calls = 0

        async def inventory(self) -> Inventory:
            self.calls.append(("inventory", None))
            idx = self._inv_calls
            self._inv_calls += 1
            if idx == 0:
                return self.inventory_result
            if idx == 1:
                first_started.set()
                while not first_gate.is_set():  # noqa: ASYNC110 - threading.Event
                    await asyncio.sleep(0.005)
                return inv_old
            return inv_new

    try:
        window, _ = make_window(service_factory=_RacingService)
        window.refresh()
        qtbot.waitUntil(first_started.is_set, timeout=3000)
        window.refresh()
        qtbot.waitUntil(
            lambda: [r.name for r in window.packages_model.rows] == ["newpkg-a", "newpkg-b"],
            timeout=3000,
        )
    finally:
        first_gate.set()

    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    assert [r.name for r in window.packages_model.rows] == ["newpkg-a", "newpkg-b"]
    assert "2 packages" in window.statusBar().currentMessage()


def test_migrate_triggers_full_window_refresh(qtbot, make_window):
    window, fake = make_window()

    window.migrate_tab.plan()
    qtbot.waitUntil(
        lambda: window.migrate_tab.in_review and not window.operations.busy, timeout=3000
    )
    window.migrate_tab.apply()
    qtbot.waitUntil(
        lambda: (
            "migrate" in fake.called()
            and "inventory" in fake.called()[fake.called().index("migrate") + 1 :]
        ),
        timeout=3000,
    )
    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    assert not window.operations.busy


def test_failed_migrate_logs_error_and_refreshes_window(qtbot, make_window):
    window, fake = make_window(fail_migrate=ValueError("x"))

    window.migrate_tab.plan()
    qtbot.waitUntil(
        lambda: window.migrate_tab.in_review and not window.operations.busy, timeout=3000
    )
    window.migrate_tab.apply()
    qtbot.waitUntil(
        lambda: (
            "migrate" in fake.called()
            and "inventory" in fake.called()[fake.called().index("migrate") + 1 :]
        ),
        timeout=3000,
    )
    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    assert "Error: x" in window.migrate_tab.migrate_log.toPlainText()
    assert not window.operations.busy


def test_undo_triggers_full_window_refresh(qtbot, make_window):
    window, fake = make_window()
    qtbot.waitUntil(lambda: window.migrate_tab.journal_model.rowCount() > 0, timeout=3000)
    window.migrate_tab.journal_view.selectRow(0)
    window.migrate_tab.confirm = lambda _p, _t, _b, _c: True

    window.migrate_tab.undo()
    qtbot.waitUntil(
        lambda: (
            "rollback" in fake.called()
            and "inventory" in fake.called()[fake.called().index("rollback") + 1 :]
        ),
        timeout=3000,
    )
    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    assert not window.operations.busy


def test_failed_undo_logs_error_and_refreshes_window(qtbot, make_window):
    window, fake = make_window(fail_rollback=ValueError("undo boom"))
    qtbot.waitUntil(lambda: window.migrate_tab.journal_model.rowCount() > 0, timeout=3000)
    window.migrate_tab.journal_view.selectRow(0)
    window.migrate_tab.confirm = lambda _p, _t, _b, _c: True

    window.migrate_tab.undo()
    qtbot.waitUntil(
        lambda: (
            "rollback" in fake.called()
            and "inventory" in fake.called()[fake.called().index("rollback") + 1 :]
        ),
        timeout=3000,
    )
    qtbot.waitUntil(lambda: window.pages.isEnabled() and not window.runner.busy, timeout=3000)
    assert "Error: undo boom" in window.migrate_tab.migrate_log.toPlainText()
    assert not window.operations.busy


def test_tables_start_sorted_ascending(make_window):
    window, _ = make_window()
    for view_name in ("packages_view", "updates_view"):
        view = window.findChild(QTableView, view_name)
        assert view is not None
        header = view.horizontalHeader()
        assert header.sortIndicatorSection() == 0
        assert header.sortIndicatorOrder() == Qt.SortOrder.AscendingOrder
    names = window.packages_proxy.visible_rows()
    assert [r.name for r in names] == sorted(r.name for r in names)


def test_progress_dialog_cannot_be_dismissed_while_running(qtbot, make_window):
    hold = threading.Event()
    window, fake = make_window(holds={"execute": hold})
    _check_updates(window, {"bat"})
    window.confirm = lambda _p, _t, _b, _c: True
    try:
        window.upgrade()
        qtbot.waitUntil(lambda: "execute" in fake.called(), timeout=3000)
        progress = window.progress
        assert progress is not None and progress.isVisible()
        qtbot.keyClick(progress, Qt.Key.Key_Escape)
        progress.reject()
        progress.close()
        assert progress.isVisible()
    finally:
        hold.set()
    qtbot.waitUntil(lambda: window.last_report is not None, timeout=3000)
    qtbot.waitUntil(lambda: not window.runner.busy, timeout=3000)
    assert "All 1 step succeeded" in progress.text
    # The outcome stays visible after the post-upgrade refresh rewrote the status bar.
    status = window.statusBar().currentMessage()
    assert "All 1 step succeeded" in status and "4 packages" in status
    progress.reject()
    assert not progress.isVisible()


def test_migration_outcome_survives_refresh(qtbot, make_window):
    window, fake = make_window()
    window.migrate_tab.plan()
    qtbot.waitUntil(
        lambda: window.migrate_tab.in_review and not window.operations.busy, timeout=3000
    )
    window.migrate_tab.apply()
    qtbot.waitUntil(lambda: fake.called().count("inventory") == 2, timeout=3000)
    qtbot.waitUntil(lambda: not window.runner.busy, timeout=3000)
    status = window.statusBar().currentMessage()
    assert "ripgrep: done" in status and "4 packages" in status
