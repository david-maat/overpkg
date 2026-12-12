from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QPlainTextEdit, QPushButton, QTableView

from overpkg.core.events import Event
from overpkg.core.models import Inventory
from overpkg.gui.migrate import MigrateTab
from overpkg.gui.worker import AsyncRunner, EventBridge
from tests.fakes import FakeService, journal_entry, sample_inventory, step


@pytest.fixture
def migrate_env(qtbot):
    bridge = EventBridge()
    fake = FakeService(on_event=bridge)
    runner = AsyncRunner()
    tab = MigrateTab(fake, runner)
    bridge.received.connect(tab.log_event)
    qtbot.addWidget(tab)
    tab.load(sample_inventory(), ["apt", "cargo", "npm"])
    qtbot.waitUntil(lambda: tab.journal_model.rowCount() == 2, timeout=3000)
    yield tab, fake
    qtbot.waitUntil(lambda: not runner.busy, timeout=3000)
    runner.shutdown()


def test_initial_candidates_and_journal(migrate_env):
    tab, _ = migrate_env
    tool_combo = tab.findChild(QComboBox, "tool_combo")
    target_combo = tab.findChild(QComboBox, "target_combo")
    plan_button = tab.findChild(QPushButton, "plan_button")
    assert tool_combo is not None
    assert target_combo is not None
    assert plan_button is not None

    assert tool_combo.count() == 1
    assert "ripgrep" in tool_combo.itemText(0)
    assert target_combo.count() == 1
    assert target_combo.itemText(0) == "cargo"
    assert plan_button.isEnabled()
    assert tab.journal_model.rowCount() == 2


def test_empty_candidates_disables_picker(qtbot, migrate_env):
    tab, fake = migrate_env
    tool_combo = tab.findChild(QComboBox, "tool_combo")
    plan_button = tab.findChild(QPushButton, "plan_button")
    assert tool_combo is not None
    assert plan_button is not None

    tab.load(Inventory(()), ["apt", "cargo"])
    qtbot.waitUntil(lambda: fake.called().count("journal") == 2, timeout=3000)
    assert tool_combo.itemText(0) == "No curated tools to migrate"
    assert not tool_combo.isEnabled()
    assert not plan_button.isEnabled()


def test_plan_and_migrate_happy_path(qtbot, migrate_env):
    tab, fake = migrate_env
    plan_button = tab.findChild(QPushButton, "plan_button")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert plan_button is not None
    assert log is not None

    confirmed: list[tuple[str, str, bool]] = []

    def accept(_parent, title: str, body: str, can_confirm: bool) -> bool:
        confirmed.append((title, body, can_confirm))
        return True

    tab.confirm = accept
    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    # Events arriving while idle must be ignored.
    tab.log_event(Event("adapter-start", "apt", "idle"))
    assert "idle" not in log.toPlainText()

    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "migrate" in fake.called(), timeout=3000)
    qtbot.waitUntil(
        lambda: tab.last_result is not None and fake.called().count("journal") == 2, timeout=3000
    )

    assert ("plan_migration", ("ripgrep", "cargo")) in fake.calls
    assert len(confirmed) == 1
    title, body, can_confirm = confirmed[0]
    assert title == "Migrate ripgrep"
    assert "Smoke test: ripgrep --version" in body
    assert can_confirm is True

    text = log.toPlainText()
    assert "smoke-start" in text
    assert "ripgrep: done" in text
    assert any("ripgrep: done" in msg for msg in statuses)


def test_plan_cancelled_does_not_migrate(qtbot, migrate_env):
    tab, fake = migrate_env
    plan_button = tab.findChild(QPushButton, "plan_button")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert plan_button is not None
    assert log is not None

    asked: list[str] = []

    def reject(_parent, title: str, _body: str, _can_confirm: bool) -> bool:
        asked.append(title)
        return False

    tab.confirm = reject
    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: len(asked) == 1, timeout=3000)
    qtbot.wait(300)

    assert "migrate" not in fake.called()
    assert "Cancelled." in log.toPlainText()


def test_plan_migration_error_logs_without_confirm(qtbot, migrate_env):
    tab, fake = migrate_env
    fake.fail_migration_plan = ValueError("not curated")
    plan_button = tab.findChild(QPushButton, "plan_button")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert plan_button is not None
    assert log is not None

    confirm_calls: list[str] = []
    tab.confirm = lambda _p, title, _b, _ok: (confirm_calls.append(title), True)[1]
    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: "not curated" in log.toPlainText(), timeout=3000)

    assert confirm_calls == []
    assert any("not curated" in msg for msg in statuses)


def test_undo_done_entry_rolls_back(qtbot, migrate_env):
    tab, fake = migrate_env
    journal_view = tab.findChild(QTableView, "journal_view")
    undo_button = tab.findChild(QPushButton, "undo_button")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert journal_view is not None
    assert undo_button is not None
    assert log is not None

    assert not undo_button.isEnabled()
    journal_view.selectRow(0)
    assert undo_button.isEnabled()

    prompts: list[tuple[str, str]] = []

    def accept(_parent, title: str, body: str, _can_confirm: bool) -> bool:
        prompts.append((title, body))
        return True

    tab.confirm = accept
    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    qtbot.mouseClick(undo_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: ("rollback", 2) in fake.calls, timeout=3000)
    qtbot.waitUntil(
        lambda: tab.last_result is not None and fake.called().count("journal") == 2, timeout=3000
    )

    assert prompts == [
        (
            "Undo migration #2",
            "Undo migration #2 of fd (done):\n"
            "  - nothing was changed; the entry is only marked rolled back",
        )
    ]
    assert "fd: rolled-back" in log.toPlainText()
    assert any("fd: rolled-back" in msg for msg in statuses)


def test_undo_disabled_for_rolled_back_entry(migrate_env):
    tab, _ = migrate_env
    journal_view = tab.findChild(QTableView, "journal_view")
    undo_button = tab.findChild(QPushButton, "undo_button")
    assert journal_view is not None
    assert undo_button is not None

    journal_view.selectRow(1)
    assert not undo_button.isEnabled()


def test_multiline_summary_logs_full_and_status_shows_first_line(qtbot, monkeypatch, migrate_env):
    tab, fake = migrate_env
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert log is not None

    monkeypatch.setattr(
        "overpkg.gui.migrate.migration_result_summary",
        lambda _res: "ripgrep: done (All 2 steps succeeded)\nwarning: leftover config",
    )
    tab.confirm = lambda _p, _t, _b, _ok: True
    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    tab.plan()
    qtbot.waitUntil(lambda: tab.last_result is not None, timeout=3000)
    qtbot.waitUntil(lambda: fake.called().count("journal") == 2, timeout=3000)

    assert "warning: leftover config" in log.toPlainText()
    assert statuses[-1] == "ripgrep: done (All 2 steps succeeded)"
    assert "\n" not in statuses[-1]


def test_undo_failed_entry_lists_inverse_steps(qtbot, migrate_env):
    """Failed (and interrupted) migrations can be undone; the prompt lists the real steps."""
    tab, fake = migrate_env
    done = (step("fd", "cargo", "install"), step("fd", "apt", "remove", root=True))
    fake.journal_result = [
        replace(journal_entry(3, "fd", "apt", "cargo", "failed"), steps_done=done, error="boom")
    ]
    tab.reload_journal()
    qtbot.waitUntil(lambda: tab.journal_model.rowCount() == 1, timeout=3000)
    journal_view = tab.findChild(QTableView, "journal_view")
    undo_button = tab.findChild(QPushButton, "undo_button")
    assert journal_view is not None and undo_button is not None
    journal_view.selectRow(0)
    assert undo_button.isEnabled()

    bodies: list[str] = []
    tab.confirm = lambda _p, _t, body, _ok: bodies.append(body) or False
    undo_button.click()

    assert bodies and "reinstall fd 1.0 (apt, system)" in bodies[0]
    assert "remove fd (cargo, user)" in bodies[0]
    assert "Original error: boom" in bodies[0]
    assert not tab.guard.busy
