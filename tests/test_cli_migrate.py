from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from overpkg.cli import migrate as migrate_cli
from overpkg.cli.app import app
from overpkg.core.events import Event
from overpkg.core.models import (
    ExecutionReport,
    Installed,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    Plan,
    Scope,
    SimResult,
    Step,
    StepResult,
)

runner = CliRunner()


@dataclass(frozen=True)
class FakeAdapter:
    id: str


def _sample_mplan(
    *,
    install_sim_ok: bool = True,
    remove_sim_ok: bool = True,
    warnings: tuple[str, ...] = (),
    install_extra_changes: tuple[str, ...] = (),
    remove_extra_changes: tuple[str, ...] = (),
) -> MigrationPlan:
    source = Installed(
        manager="apt",
        name="ripgrep",
        version="14.1.0-1",
        scope=Scope.SYSTEM,
        binaries=(Path("/usr/bin/rg"),),
    )
    install_step = Step("cargo", "install", "ripgrep", None, Scope.USER, needs_root=False)
    remove_step = Step("apt", "remove", "ripgrep", "14.1.0-1", Scope.SYSTEM, needs_root=True)
    rollback_remove = Step("cargo", "remove", "ripgrep", None, Scope.USER, needs_root=False)
    rollback_install = Step("apt", "install", "ripgrep", "14.1.0-1", Scope.SYSTEM, needs_root=True)
    return MigrationPlan(
        tool="ripgrep",
        source=source,
        to_manager="cargo",
        to_name="ripgrep",
        install=Plan(
            steps=(install_step,),
            simulations=(
                (
                    "cargo",
                    SimResult(
                        install_sim_ok,
                        "install ok" if install_sim_ok else "no net",
                        extra_changes=install_extra_changes,
                    ),
                ),
            ),
            warnings=warnings,
        ),
        remove=Plan(
            steps=(remove_step,),
            simulations=(
                (
                    "apt",
                    SimResult(
                        remove_sim_ok,
                        "1 to remove" if remove_sim_ok else "broken deps",
                        extra_changes=remove_extra_changes,
                    ),
                ),
            ),
        ),
        smoke=("rg", "--version"),
        rollback_steps=(rollback_remove, rollback_install),
    )


def _sample_entry(
    *,
    entry_id: int = 7,
    state: str = "done",
    error: str | None = None,
    tool: str = "ripgrep",
    pending: Step | None = None,
    created_target: bool | None = None,
) -> JournalEntry:
    step = Step("cargo", "install", "ripgrep", None, Scope.USER, needs_root=False)
    return JournalEntry(
        id=entry_id,
        created="2026-01-15T12:00:00Z",
        tool=tool,
        from_manager="apt",
        from_name="ripgrep",
        from_version="14.1.0-1",
        to_manager="cargo",
        to_name="ripgrep",
        state=state,  # type: ignore[arg-type]
        steps_done=(step,),
        error=error,
        pending=pending,
        created_target=created_target,
    )


def _sample_result(
    *,
    entry_id: int = 7,
    state: str = "done",
    error: str | None = None,
    smoke_ok: bool | None = True,
    warnings: tuple[str, ...] = (),
    pending: Step | None = None,
    created_target: bool | None = None,
) -> MigrationResult:
    entry = _sample_entry(
        entry_id=entry_id,
        state=state,
        error=error,
        pending=pending,
        created_target=created_target,
    )
    step = Step("cargo", "install", "ripgrep", None, Scope.USER, needs_root=False)
    report = ExecutionReport(
        results=(StepResult(step=step, ok=state == "done", returncode=0 if state == "done" else 1),)
    )
    return MigrationResult(entry=entry, report=report, smoke_ok=smoke_ok, warnings=warnings)


class FakeService:
    def __init__(
        self,
        *,
        adapters: list[FakeAdapter] | None = None,
        mplan: MigrationPlan | None = None,
        plan_error: Exception | None = None,
        migrate_result: MigrationResult | None = None,
        migrate_error: Exception | None = None,
        rollback_result: MigrationResult | None = None,
        rollback_error: Exception | None = None,
        journal_entries: list[JournalEntry] | None = None,
    ) -> None:
        self.adapters = (
            adapters
            if adapters is not None
            else [FakeAdapter("apt"), FakeAdapter("cargo"), FakeAdapter("pipx")]
        )
        self.mplan = mplan or _sample_mplan()
        self.plan_error = plan_error
        self.migrate_result = migrate_result or _sample_result()
        self.migrate_error = migrate_error
        self.rollback_result = rollback_result or _sample_result(state="rolled-back", smoke_ok=None)
        self.rollback_error = rollback_error
        self.journal_entries = journal_entries if journal_entries is not None else []
        self.calls: list[tuple[str, Any]] = []
        self.migrated_plans: list[MigrationPlan] = []

    async def plan_migration(
        self, tool: str, to_manager: str, inventory: Any = None
    ) -> MigrationPlan:
        self.calls.append(("plan_migration", (tool, to_manager)))
        if self.plan_error is not None:
            raise self.plan_error
        return self.mplan

    async def migrate(self, mplan: MigrationPlan) -> MigrationResult:
        self.calls.append(("migrate", mplan.tool))
        self.migrated_plans.append(mplan)
        if self.migrate_error is not None:
            raise self.migrate_error
        return self.migrate_result

    async def rollback(self, journal_id: int) -> MigrationResult:
        self.calls.append(("rollback", journal_id))
        if self.rollback_error is not None:
            raise self.rollback_error
        return self.rollback_result

    def journal(self, limit: int = 50) -> list[JournalEntry]:
        self.calls.append(("journal", limit))
        return self.journal_entries[:limit]


def _install_fake(monkeypatch: pytest.MonkeyPatch, fake: FakeService) -> FakeService:
    monkeypatch.setattr(migrate_cli, "_service", lambda: fake)
    return fake


def test_migrate_dry_run_shows_plan_and_does_not_migrate(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(warnings=("cargo will compile from source",))),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--dry-run"])
    assert res.exit_code == 0
    assert "Migrate ripgrep: apt ripgrep 14.1.0-1 -> cargo ripgrep" in res.stdout
    assert "Install:" in res.stdout
    assert "  install ripgrep (cargo)" in res.stdout
    assert "  simulate cargo: ok install ok" in res.stdout
    assert "  warning: cargo will compile from source" in res.stdout
    assert "Remove:" in res.stdout
    assert "  remove ripgrep 14.1.0-1 (apt, root)" in res.stdout
    assert "  simulate apt: ok 1 to remove" in res.stdout
    assert "Smoke test: rg --version" in res.stdout
    assert "Rollback:" in res.stdout
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_yes_runs_migrate_and_exits_0(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res.exit_code == 0
    assert "Migration #7: done" in res.stdout
    assert "Smoke test: ok" in res.stdout
    assert [name for name, _ in fake.calls] == ["plan_migration", "migrate"]


def test_migrate_confirm_declined_exits_1_without_migrating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo"], input="n\n")
    assert res.exit_code == 1
    assert "Aborted; nothing was changed." in res.stdout
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_confirm_accepted_runs_migrate(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo"], input="y\n")
    assert res.exit_code == 0
    assert "Migration #7: done" in res.stdout
    assert [name for name, _ in fake.calls] == ["plan_migration", "migrate"]


def test_migrate_failed_rolled_back_exits_1_and_prints_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_fake(
        monkeypatch,
        FakeService(
            migrate_result=_sample_result(
                state="rolled-back",
                error="smoke test exited 127",
                smoke_ok=False,
            )
        ),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "-y"])
    assert res.exit_code == 1
    assert "Migration #7: rolled-back" in res.stdout
    assert "Smoke test: FAILED" in res.stdout
    assert "error: smoke test exited 127" in res.stderr


def test_migrate_unknown_manager_exits_2(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "nope", "--yes"])
    assert res.exit_code == 2
    assert "error: unknown manager 'nope'" in res.stderr
    assert "apt, cargo, pipx" in res.stderr
    assert fake.calls == []


def test_migrate_plan_value_error_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(plan_error=ValueError("ripgrep is not installed")),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res.exit_code == 1
    assert "error: ripgrep is not installed" in res.stderr
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_simulation_failure_exits_1_without_migrating(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(remove_sim_ok=False)),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res.exit_code == 1
    assert "simulate apt: FAILED broken deps" in res.stdout
    assert "error: simulation failed; nothing was changed" in res.stderr
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_simulation_failure_json_prints_plan_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(install_sim_ok=False)),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--json", "--yes"])
    assert res.exit_code == 1
    data = json.loads(res.stdout)
    assert data["plan"]["install"]["ok"] is False
    assert data["result"] is None
    assert "error: simulation failed; nothing was changed" in res.stderr
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_json_requires_yes_or_dry_run(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--json"])
    assert res.exit_code == 2
    assert "error:" in res.stderr
    assert fake.calls == []


def test_migrate_json_dry_run_exits_0_with_null_result(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--json", "--dry-run"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["plan"]["source"]["manager"] == "apt"
    assert data["plan"]["source"]["binaries"] == ["/usr/bin/rg"]
    assert data["plan"]["install"]["steps"][0]["scope"] == "user"
    assert data["result"] is None
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_json_yes_output_parses(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--json", "--yes"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["plan"]["source"]["manager"] == "apt"
    assert data["plan"]["source"]["scope"] == "system"
    assert data["plan"]["source"]["binaries"] == ["/usr/bin/rg"]
    assert data["result"]["entry"]["state"] == "done"
    assert data["result"]["smoke_ok"] is True
    assert [name for name, _ in fake.calls] == ["plan_migration", "migrate"]


def test_undo_without_id_picks_newest_done_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        _sample_entry(entry_id=9, state="rolled-back"),
        _sample_entry(entry_id=8, state="done"),
        _sample_entry(entry_id=5, state="done"),
    ]
    fake = _install_fake(
        monkeypatch,
        FakeService(
            journal_entries=entries,
            rollback_result=_sample_result(entry_id=8, state="rolled-back", smoke_ok=None),
        ),
    )
    res = runner.invoke(app, ["undo", "--yes"])
    assert res.exit_code == 0
    assert (
        "Undo migration #8: ripgrep cargo -> back to apt ripgrep 14.1.0-1 (state done)"
        in res.stdout
    )
    assert "Migration #8: rolled-back" in res.stdout
    assert fake.calls == [("journal", 200), ("rollback", 8)]


def test_undo_with_nothing_done_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(journal_entries=[_sample_entry(entry_id=3, state="rolled-back")]),
    )
    res = runner.invoke(app, ["undo", "--yes"])
    assert res.exit_code == 1
    assert "error: no completed migration to undo" in res.stderr
    assert fake.calls == [("journal", 200)]


def test_undo_rollback_value_error_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(
            journal_entries=[_sample_entry(entry_id=4, state="failed")],
            rollback_error=ValueError("entry #4 is not reversible"),
        ),
    )
    res = runner.invoke(app, ["undo", "4", "--yes"])
    assert res.exit_code == 1
    assert "error: entry #4 is not reversible" in res.stderr
    assert fake.calls == [("journal", 200), ("rollback", 4)]


def test_undo_rollback_key_error_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(rollback_error=KeyError(99)),
    )
    res = runner.invoke(app, ["undo", "99", "--yes"])
    assert res.exit_code == 1
    assert "error:" in res.stderr
    assert "99" in res.stderr
    assert fake.calls == [("journal", 200), ("rollback", 99)]


def test_undo_json_requires_yes_and_works_with_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(
            journal_entries=[_sample_entry(entry_id=6, state="done")],
            rollback_result=_sample_result(entry_id=6, state="rolled-back", smoke_ok=None),
        ),
    )
    res_no_yes = runner.invoke(app, ["undo", "--json"])
    assert res_no_yes.exit_code == 2
    assert "error:" in res_no_yes.stderr

    res_yes = runner.invoke(app, ["undo", "--json", "--yes"])
    assert res_yes.exit_code == 0
    data = json.loads(res_yes.stdout)
    assert data["result"]["entry"]["id"] == 6
    assert data["result"]["entry"]["state"] == "rolled-back"
    assert fake.calls == [("journal", 200), ("rollback", 6)]


def test_undo_confirm_declined_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(journal_entries=[_sample_entry(entry_id=6, state="done")]),
    )
    res = runner.invoke(app, ["undo"], input="n\n")
    assert res.exit_code == 1
    assert "Aborted; nothing was changed." in res.stdout
    assert fake.calls == [("journal", 200)]


def test_journal_text_and_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(monkeypatch, FakeService(journal_entries=[]))
    res_empty = runner.invoke(app, ["journal"])
    assert res_empty.exit_code == 0
    assert "No migrations yet." in res_empty.stdout

    entries = [
        _sample_entry(entry_id=2, state="done"),
        _sample_entry(entry_id=1, state="failed", error="apt remove failed", tool="fd"),
    ]
    fake = _install_fake(monkeypatch, FakeService(journal_entries=entries))
    res = runner.invoke(app, ["journal", "--limit", "10"])
    assert res.exit_code == 0
    assert "#2  2026-01-15T12:00:00Z  ripgrep       apt -> cargo  done" in res.stdout
    assert "#1  2026-01-15T12:00:00Z  fd            apt -> cargo  failed" in res.stdout
    assert "  error: apt remove failed" in res.stdout
    assert fake.calls == [("journal", 10)]


def test_journal_json(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [_sample_entry(entry_id=2, state="done")]
    _install_fake(monkeypatch, FakeService(journal_entries=entries))
    res = runner.invoke(app, ["journal", "--json"])
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert len(data["journal"]) == 1
    assert data["journal"][0]["id"] == 2
    assert data["journal"][0]["state"] == "done"
    assert data["journal"][0]["steps_done"][0]["scope"] == "user"


def test_echo_event_filters_and_prints_to_stderr(capsys: pytest.CaptureFixture[str]) -> None:
    migrate_cli._echo_event(Event("adapter-start", "apt"))
    migrate_cli._echo_event(Event("step-output", "cargo", "Compiling..."))
    assert capsys.readouterr().err == ""

    migrate_cli._echo_event(Event("step-start", "cargo", "install ripgrep"))
    migrate_cli._echo_event(Event("step-done", "cargo", "ok"))
    migrate_cli._echo_event(Event("smoke-start", "cargo", "rg --version"))
    migrate_cli._echo_event(Event("smoke-done", "cargo", "ok"))
    migrate_cli._echo_event(Event("rollback-start", "apt", "restoring"))
    migrate_cli._echo_event(Event("rollback-done", "apt", "ok"))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "[cargo] install ripgrep" in captured.err
    assert "[cargo] ok" in captured.err
    assert "smoke:" in captured.err
    assert "rollback:" in captured.err


def test_end_to_end_migrate_journal_undo(tmp_path, monkeypatch):
    """The CLI over the real migration code, with fake adapters and a tmp journal."""
    from tests.fakes import PlanningService, SmokeRunner
    from tests.migration_fakes import BinFakeAdapter, installed

    apt_bin, cargo_bin = tmp_path / "usr-bin", tmp_path / "cargo-bin"
    cargo_bin.mkdir()
    monkeypatch.setenv("PATH", f"{cargo_bin}:{apt_bin}")
    log: list[tuple[str, ...]] = []
    svc = PlanningService(
        [
            BinFakeAdapter(
                "apt", [installed("apt", "ripgrep", "13.0", apt_bin)], log, apt_bin, needs_root=True
            ),
            BinFakeAdapter("cargo", [], log, cargo_bin),
        ],
        SmokeRunner(log),
        store_path=tmp_path / "db",
    )
    monkeypatch.setattr(migrate_cli, "_service", lambda: svc)

    result = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert result.exit_code == 0, result.output
    assert "Migration #1: done" in result.stdout

    result = runner.invoke(app, ["journal", "--json"])
    assert [e["state"] for e in json.loads(result.stdout)["journal"]] == ["done"]

    result = runner.invoke(app, ["undo", "--yes"])
    assert result.exit_code == 0, result.output
    assert "rolled-back" in result.stdout
    assert log[-2:] == [("apt", "install", "ripgrep"), ("cargo", "remove", "ripgrep")]


def test_migrate_plan_shows_extra_changes_and_dry_run_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(
            mplan=_sample_mplan(
                install_extra_changes=("dep-a", "dep-b"),
                remove_extra_changes=("elpa-rg", "other-pkg"),
            )
        ),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--dry-run"])
    assert res.exit_code == 0
    assert "  side effects: dep-a, dep-b" in res.stdout
    assert "  side effects: elpa-rg, other-pkg" in res.stdout
    assert "  warning: these are not reinstalled by undo" in res.stdout
    assert "note: --allow-removing-dependents is required to run this migration" in res.stdout
    assert [name for name, _ in fake.calls] == ["plan_migration"]

    res_allowed = runner.invoke(
        app,
        ["migrate", "ripgrep", "--to", "cargo", "--dry-run", "--allow-removing-dependents"],
    )
    assert res_allowed.exit_code == 0
    assert "  side effects: elpa-rg, other-pkg" in res_allowed.stdout
    assert "  warning: these are not reinstalled by undo" in res_allowed.stdout
    assert "note: --allow-removing-dependents is required to run this migration" not in (
        res_allowed.stdout
    )


def test_migrate_refuses_remove_extra_changes_without_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(remove_extra_changes=("elpa-rg", "rg-helper"))),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res.exit_code == 1
    expected_msg = (
        "removing apt ripgrep would also change: elpa-rg, rg-helper; "
        "rerun with --allow-removing-dependents to accept"
    )
    assert f"error: {expected_msg}" in res.stderr
    assert fake.migrated_plans == []
    assert [name for name, _ in fake.calls] == ["plan_migration"]


def test_migrate_refuses_remove_extra_changes_json(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(remove_extra_changes=("elpa-rg", "rg-helper"))),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes", "--json"])
    assert res.exit_code == 1
    expected_msg = (
        "removing apt ripgrep would also change: elpa-rg, rg-helper; "
        "rerun with --allow-removing-dependents to accept"
    )
    data = json.loads(res.stdout)
    assert data["result"] is None
    assert data["error"] == expected_msg
    assert data["plan"]["allow_extra_changes"] is False
    assert data["plan"]["remove"]["simulations"]["apt"]["extra_changes"] == [
        "elpa-rg",
        "rg-helper",
    ]
    assert f"error: {expected_msg}" in res.stderr
    assert fake.migrated_plans == []


def test_migrate_allow_removing_dependents_passes_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(
        monkeypatch,
        FakeService(mplan=_sample_mplan(remove_extra_changes=("elpa-rg",))),
    )
    res = runner.invoke(
        app, ["migrate", "ripgrep", "--to", "cargo", "--yes", "--allow-removing-dependents"]
    )
    assert res.exit_code == 0
    assert len(fake.migrated_plans) == 1
    assert fake.migrated_plans[0].allow_extra_changes is True
    assert fake.migrated_plans[0].allow_off_path is False


def test_migrate_allow_off_path_passes_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _install_fake(monkeypatch, FakeService())
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes", "--allow-off-path"])
    assert res.exit_code == 0
    assert len(fake.migrated_plans) == 1
    assert fake.migrated_plans[0].allow_off_path is True
    assert fake.migrated_plans[0].allow_extra_changes is False


def test_migrate_value_error_exits_1_text_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(
        monkeypatch,
        FakeService(migrate_error=ValueError("migration plan is stale")),
    )
    res_text = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res_text.exit_code == 1
    assert "error: migration plan is stale" in res_text.stderr

    res_json = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes", "--json"])
    assert res_json.exit_code == 1
    data = json.loads(res_json.stdout)
    assert data["result"] is None
    assert data["error"] == "migration plan is stale"
    assert data["plan"]["tool"] == "ripgrep"
    assert "error: migration plan is stale" in res_json.stderr


def test_migrate_prints_result_warnings_to_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    _install_fake(
        monkeypatch,
        FakeService(
            migrate_result=_sample_result(
                warnings=("rg is no longer on PATH", "check ~/.cargo/bin")
            )
        ),
    )
    res = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes"])
    assert res.exit_code == 0
    assert "Migration #7: done" in res.stdout
    assert "warning: rg is no longer on PATH" in res.stderr
    assert "warning: check ~/.cargo/bin" in res.stderr
    assert "warning: rg is no longer on PATH" not in res.stdout


def test_migrate_json_includes_new_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    pending_step = Step("apt", "remove", "ripgrep", "14.1.0-1", Scope.SYSTEM, needs_root=True)
    _install_fake(
        monkeypatch,
        FakeService(
            migrate_result=_sample_result(
                warnings=("rg is not on PATH",),
                pending=pending_step,
                created_target=True,
            )
        ),
    )
    res = runner.invoke(
        app,
        [
            "migrate",
            "ripgrep",
            "--to",
            "cargo",
            "--yes",
            "--json",
            "--allow-removing-dependents",
            "--allow-off-path",
        ],
    )
    assert res.exit_code == 0
    data = json.loads(res.stdout)
    assert data["plan"]["allow_extra_changes"] is True
    assert data["plan"]["allow_off_path"] is True
    assert data["result"]["warnings"] == ["rg is not on PATH"]
    assert data["result"]["entry"]["created_target"] is True
    assert data["result"]["entry"]["pending"] == {
        "manager": "apt",
        "op": "remove",
        "name": "ripgrep",
        "version": "14.1.0-1",
        "scope": "system",
        "needs_root": True,
        "reversible": True,
    }

    _install_fake(monkeypatch, FakeService())
    res_defaults = runner.invoke(app, ["migrate", "ripgrep", "--to", "cargo", "--yes", "--json"])
    assert res_defaults.exit_code == 0
    defaults = json.loads(res_defaults.stdout)
    assert defaults["plan"]["allow_extra_changes"] is False
    assert defaults["plan"]["allow_off_path"] is False
    assert defaults["result"]["warnings"] == []
    assert defaults["result"]["entry"]["pending"] is None
    assert defaults["result"]["entry"]["created_target"] is None


def test_journal_shows_pending_line_and_json_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    pending_step = Step("apt", "remove", "ripgrep", "14.1.0-1", Scope.SYSTEM, needs_root=True)
    entry = _sample_entry(
        entry_id=12,
        state="running",
        pending=pending_step,
        created_target=True,
    )
    _install_fake(monkeypatch, FakeService(journal_entries=[entry]))

    res = runner.invoke(app, ["journal"])
    assert res.exit_code == 0
    assert (
        "  pending: remove ripgrep (apt) — effect unknown; run overpkg undo 12 to reconcile"
        in res.stdout
    )

    res_json = runner.invoke(app, ["journal", "--json"])
    assert res_json.exit_code == 0
    data = json.loads(res_json.stdout)
    assert data["journal"][0]["pending"]["op"] == "remove"
    assert data["journal"][0]["pending"]["name"] == "ripgrep"
    assert data["journal"][0]["pending"]["manager"] == "apt"
    assert data["journal"][0]["created_target"] is True
