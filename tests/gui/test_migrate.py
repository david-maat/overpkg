from __future__ import annotations

from dataclasses import replace

import pytest

pytest.importorskip("PySide6.QtWidgets")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QComboBox, QLabel, QPlainTextEdit, QPushButton, QTableView

from overpkg.core.events import Event
from overpkg.core.models import (
    Inventory,
    MigrationPlan,
    Plan,
    Scope,
    SimResult,
    Step,
)
from overpkg.gui.migrate import MigrateTab
from overpkg.gui.widgets import Badge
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
    tab.show()
    tab.load(sample_inventory(), ["apt", "cargo", "npm"])
    qtbot.waitUntil(lambda: tab.journal_model.rowCount() == 2, timeout=3000)
    yield tab, fake
    qtbot.waitUntil(lambda: not runner.busy, timeout=3000)
    runner.shutdown()


def _step_tones(tab: MigrateTab) -> list[str]:
    tones: list[str] = []
    for i in (1, 2, 3):
        badge = tab.findChild(Badge, f"step_badge_{i}")
        assert badge is not None
        tones.append(str(badge.property("tone")))
    return tones


def test_initial_candidates_stepper_and_journal(migrate_env):
    tab, _ = migrate_env
    tool_combo = tab.findChild(QComboBox, "tool_combo")
    target_combo = tab.findChild(QComboBox, "target_combo")
    plan_button = tab.findChild(QPushButton, "plan_button")
    apply_button = tab.findChild(QPushButton, "apply_button")
    back_button = tab.findChild(QPushButton, "back_button")
    empty_label = tab.findChild(QLabel, "journal_empty")
    assert tool_combo is not None
    assert target_combo is not None
    assert plan_button is not None
    assert apply_button is not None
    assert back_button is not None
    assert empty_label is not None

    assert tool_combo.count() == 1
    assert "ripgrep" in tool_combo.itemText(0)
    assert target_combo.count() == 1
    assert target_combo.itemText(0) == "cargo"
    assert plan_button.isVisible() and plan_button.isEnabled()
    assert not apply_button.isVisible()
    assert not back_button.isVisible()
    assert not tab.in_review
    assert tab.current_step == 2
    assert _step_tones(tab) == ["step", "step-active", "step"]
    assert tab.journal_model.rowCount() == 2
    assert tab.journal_view.isVisible()
    assert not empty_label.isVisible()


def test_empty_candidates_disables_picker_and_highlights_step_1(qtbot, migrate_env):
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
    assert tab.current_step == 1
    assert _step_tones(tab) == ["step-active", "step", "step"]


def test_plan_shows_inline_without_executing(qtbot, migrate_env):
    tab, fake = migrate_env
    plan_button = tab.findChild(QPushButton, "plan_button")
    apply_button = tab.findChild(QPushButton, "apply_button")
    back_button = tab.findChild(QPushButton, "back_button")
    assert plan_button is not None and apply_button is not None and back_button is not None

    confirm_calls: list[str] = []
    tab.confirm = lambda _p, title, _b, _ok: confirm_calls.append(title) or True

    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    assert ("plan_migration", ("ripgrep", "cargo")) in fake.calls
    assert "migrate" not in fake.called()
    assert confirm_calls == []
    assert not tab.guard.busy
    assert tab.current_step == 3
    assert _step_tones(tab) == ["step", "step", "step-active"]
    assert not plan_button.isVisible()
    assert apply_button.isVisible() and apply_button.isEnabled()
    assert back_button.isVisible() and back_button.isEnabled()


def test_apply_executes_migration_and_returns_to_editing(qtbot, migrate_env):
    tab, fake = migrate_env
    plan_button = tab.findChild(QPushButton, "plan_button")
    apply_button = tab.findChild(QPushButton, "apply_button")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert plan_button is not None and apply_button is not None and log is not None

    statuses: list[str] = []
    changed_count = 0

    def on_changed() -> None:
        nonlocal changed_count
        changed_count += 1

    tab.status_message.connect(statuses.append)
    tab.changed.connect(on_changed)

    # Events arriving while idle must be ignored.
    tab.log_event(Event("adapter-start", "apt", "idle"))
    assert "idle" not in log.toPlainText()

    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    qtbot.mouseClick(apply_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(
        lambda: (
            tab.last_result is not None
            and fake.called().count("journal") == 2
            and not tab.guard.busy
        ),
        timeout=3000,
    )

    assert "migrate" in fake.called()
    assert changed_count == 1
    assert not tab.in_review
    assert tab.current_step == 2
    assert plan_button.isVisible() and plan_button.isEnabled()
    assert not apply_button.isVisible()

    text = log.toPlainText()
    assert "smoke-start" in text
    assert "ripgrep: done" in text
    assert any("ripgrep: done" in msg for msg in statuses)


def test_back_button_drops_plan_and_returns_to_editing(qtbot, migrate_env):
    tab, fake = migrate_env
    plan_button = tab.findChild(QPushButton, "plan_button")
    apply_button = tab.findChild(QPushButton, "apply_button")
    back_button = tab.findChild(QPushButton, "back_button")
    assert plan_button is not None and apply_button is not None and back_button is not None

    qtbot.mouseClick(plan_button, Qt.MouseButton.LeftButton)
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    qtbot.mouseClick(back_button, Qt.MouseButton.LeftButton)
    assert not tab.in_review
    assert tab.current_step == 2
    assert _step_tones(tab) == ["step", "step-active", "step"]
    assert plan_button.isVisible() and plan_button.isEnabled()
    assert not apply_button.isVisible()
    assert not back_button.isVisible()
    assert "migrate" not in fake.called()
    assert not tab.guard.busy


def test_changing_tool_or_target_drops_plan(qtbot, monkeypatch, migrate_env):
    tab, fake = migrate_env
    curated = {
        "bat": {"binaries": ["bat"], "smoke": ["bat", "--version"], "apt": "bat", "cargo": "bat"},
        "ripgrep": {
            "binaries": ["rg"],
            "smoke": ["rg", "--version"],
            "apt": "ripgrep",
            "cargo": "ripgrep",
            "mise": "ripgrep",
        },
    }
    monkeypatch.setattr("overpkg.views.migration.load_curated", lambda: curated)
    tab.load(sample_inventory(), ["apt", "cargo", "mise"])
    qtbot.waitUntil(lambda: fake.called().count("journal") == 2, timeout=3000)

    assert tab.select_package("apt", "ripgrep")
    assert tab.target_combo.count() == 2

    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    # Changing target drops the plan.
    tab.target_combo.setCurrentIndex(1)
    assert not tab.in_review
    assert tab.current_step == 2

    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    # Changing tool drops the plan.
    tab.tool_combo.setCurrentIndex(0)
    assert not tab.in_review
    assert tab.current_step == 2


def test_apply_disabled_when_plan_not_ok(qtbot, monkeypatch, migrate_env):
    tab, fake = migrate_env

    async def failing_plan(tool: str, to_manager: str, _inventory=None) -> MigrationPlan:
        fake.calls.append(("plan_migration", (tool, to_manager)))
        source = next(p for p in fake.inventory_result.packages if p.name == tool)
        install = Plan(
            (Step(to_manager, "install", tool, None, Scope.USER, needs_root=False),),
            simulations=((to_manager, SimResult(False, "cargo: crate conflict")),),
        )
        remove = Plan(
            (Step(source.manager, "remove", source.name, None, source.scope, needs_root=True),),
            simulations=((source.manager, SimResult(True, "apt: ok")),),
        )
        return MigrationPlan(
            tool,
            source,
            to_manager,
            tool,
            install,
            remove,
            (tool, "--version"),
            (*remove.steps, *install.steps),
        )

    monkeypatch.setattr(fake, "plan_migration", failing_plan)

    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    assert tab.apply_button.isVisible()
    assert not tab.apply_button.isEnabled()
    assert not tab.guard.busy

    # Calling apply() directly must also be a no-op.
    tab.apply()
    qtbot.wait(50)
    assert "migrate" not in fake.called()
    assert not tab.guard.busy


def test_plan_migration_error_logs_stays_in_editing_and_releases_guard(qtbot, migrate_env):
    tab, fake = migrate_env
    fake.fail_migration_plan = ValueError("not curated")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert log is not None

    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    tab.plan()
    qtbot.waitUntil(lambda: "not curated" in log.toPlainText() and not tab.guard.busy, timeout=3000)

    assert not tab.in_review
    assert tab.current_step == 2
    assert not tab.guard.busy
    assert any("not curated" in msg for msg in statuses)


def test_apply_error_logs_emits_changed_and_releases_guard(qtbot, migrate_env):
    tab, fake = migrate_env
    fake.fail_migrate = RuntimeError("apply exploded")
    log = tab.findChild(QPlainTextEdit, "migrate_log")
    assert log is not None

    statuses: list[str] = []
    changed_count = 0

    def on_changed() -> None:
        nonlocal changed_count
        changed_count += 1

    tab.status_message.connect(statuses.append)
    tab.changed.connect(on_changed)

    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    tab.apply()
    qtbot.waitUntil(
        lambda: "apply exploded" in log.toPlainText() and not tab.guard.busy, timeout=3000
    )

    assert not tab.in_review
    assert tab.current_step == 2
    assert changed_count == 1
    assert any("apply exploded" in msg for msg in statuses)
    assert not tab.guard.busy


def test_submit_exception_releases_guard_on_plan_and_apply(qtbot, monkeypatch, migrate_env):
    tab, _ = migrate_env

    def boom(*_args, **_kwargs):
        raise RuntimeError("runner down")

    monkeypatch.setattr(tab.runner, "submit", boom)
    with pytest.raises(RuntimeError, match="runner down"):
        tab.plan()
    assert not tab.guard.busy

    # Also verify apply() releases guard if runner.submit raises.
    monkeypatch.undo()
    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)

    monkeypatch.setattr(tab.runner, "submit", boom)
    with pytest.raises(RuntimeError, match="runner down"):
        tab.apply()
    assert not tab.guard.busy


def test_journal_empty_state(qtbot, migrate_env):
    tab, fake = migrate_env
    empty_label = tab.findChild(QLabel, "journal_empty")
    assert empty_label is not None

    fake.journal_result = []
    tab.reload_journal()
    qtbot.waitUntil(lambda: tab.journal_model.rowCount() == 0, timeout=3000)

    assert empty_label.isVisible()
    assert empty_label.text() == "No migrations yet."
    assert not tab.journal_view.isVisible()
    assert not tab.undo_button.isEnabled()


def test_select_package_picks_candidate_and_returns_false_for_unknown(
    qtbot, monkeypatch, migrate_env
):
    tab, fake = migrate_env
    curated = {
        "bat": {"binaries": ["bat"], "smoke": ["bat", "--version"], "apt": "bat", "cargo": "bat"},
        "ripgrep": {
            "binaries": ["rg"],
            "smoke": ["rg", "--version"],
            "apt": "ripgrep",
            "cargo": "ripgrep",
        },
    }
    monkeypatch.setattr("overpkg.views.migration.load_curated", lambda: curated)
    tab.load(sample_inventory(), ["apt", "cargo"])
    qtbot.waitUntil(lambda: fake.called().count("journal") == 2, timeout=3000)

    assert tab.select_package("apt", "ripgrep") is True
    assert "ripgrep" in tab.tool_combo.currentText()
    assert tab.select_package("cargo", "bat") is True
    assert "bat" in tab.tool_combo.currentText()
    assert tab.select_package("npm", "prettier") is False

    # Selecting the already-selected package during review drops the plan.
    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)
    assert tab.select_package("cargo", "bat") is True
    assert not tab.in_review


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
        lambda: (
            tab.last_result is not None
            and fake.called().count("journal") == 2
            and not tab.guard.busy
        ),
        timeout=3000,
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
    assert not tab.guard.busy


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
    statuses: list[str] = []
    tab.status_message.connect(statuses.append)

    tab.plan()
    qtbot.waitUntil(lambda: tab.in_review and not tab.guard.busy, timeout=3000)
    tab.apply()
    qtbot.waitUntil(lambda: tab.last_result is not None, timeout=3000)
    qtbot.waitUntil(
        lambda: fake.called().count("journal") == 2 and not tab.guard.busy, timeout=3000
    )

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
