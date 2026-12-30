from dataclasses import replace

from overpkg.core.models import (
    ExecutionReport,
    Installed,
    MigrationPlan,
    MigrationResult,
    Plan,
    Scope,
    SimResult,
    Step,
)
from overpkg.views.migration import (
    JournalRow,
    MigrateCandidate,
    MigrationPlanRow,
    migration_candidates,
    migration_result_summary,
    migration_review_text,
    undo_review_text,
)
from tests.fakes import FakeService, journal_entry

CURATED = {
    "ripgrep": {
        "binaries": ["rg"],
        "smoke": ["rg", "--version"],
        "apt": "ripgrep",
        "cargo": "ripgrep",
    },
    "fd": {"binaries": ["fd"], "apt": "fd-find", "cargo": "fd-find", "npm": "fd-find"},
    "bat": {"apt": "bat", "cargo": "bat"},
}


def _p(manager: str, name: str, version: str = "1.0") -> Installed:
    return Installed(manager, name, version, Scope.USER)


def test_candidates_need_exactly_one_instance_and_a_target():
    pkgs = [
        _p("apt", "ripgrep", "13.0.0"),
        _p("apt", "fd-find"),
        _p("apt", "bat"),
        _p("cargo", "bat"),  # installed twice: ambiguous, skipped
        _p("npm", "ripgrep"),  # name does not match the curated npm name (none)
    ]
    got = migration_candidates(pkgs, CURATED)
    assert got == [
        MigrateCandidate("fd", "apt", "fd-find", "1.0", ("cargo", "npm")),
        MigrateCandidate("ripgrep", "apt", "ripgrep", "13.0.0", ("cargo",)),
    ]
    assert got[1].label == "ripgrep (apt ripgrep 13.0.0)"


def test_candidates_respect_available_managers():
    got = migration_candidates(
        [_p("apt", "fd-find"), _p("apt", "ripgrep")], CURATED, {"apt", "npm"}
    )
    assert [(c.tool, c.targets) for c in got] == [("fd", ("npm",))]


def test_candidates_default_to_packaged_curated_map():
    got = migration_candidates([_p("apt", "ripgrep")])
    assert [c.tool for c in got] == ["ripgrep"]


async def test_migration_plan_row():
    svc = FakeService()
    mp = await svc.plan_migration("ripgrep", "cargo")
    row = MigrationPlanRow.from_plan(mp)
    assert row.summary == "Move ripgrep: apt ripgrep 13.0.0 -> cargo ripgrep"
    assert row.smoke == "ripgrep --version"
    assert row.needs_root  # removing the apt package needs root
    assert row.ok
    assert [s.op for s in row.rollback] == ["remove", "install"]


def test_journal_row_undo_for_states_rollback_accepts():
    done = JournalRow.from_entry(journal_entry(2, "fd", "apt", "cargo", "done"))
    assert done.source == "apt fd 1.0" and done.target == "cargo fd"
    undoable = {
        state: JournalRow.from_entry(journal_entry(1, "fd", "apt", "cargo", state)).can_undo
        for state in ("planned", "running", "done", "failed", "rolled-back")
    }
    assert undoable == {
        "planned": False,
        "running": True,
        "done": True,
        "failed": True,
        "rolled-back": False,
    }


def test_undo_review_text_lists_inverse_steps_newest_first():
    install = Step("cargo", "install", "fd-find", None, Scope.USER, False)
    remove = Step("apt", "remove", "fd-find", None, Scope.SYSTEM, True)
    entry = replace(
        journal_entry(5, "fd", "apt", "cargo", "failed"),
        from_name="fd-find",
        from_version="8.7.0",
        steps_done=(install, remove),
        error="smoke test failed",
    )
    text = undo_review_text(entry)
    assert text.splitlines()[:3] == [
        "Undo migration #5 of fd (failed):",
        "  - reinstall fd-find 8.7.0 (apt, system)",
        "  - remove fd-find (cargo, user)",
    ]
    assert "Original error: smoke test failed" in text


def test_undo_review_text_for_entry_without_steps():
    text = undo_review_text(journal_entry(6, "fd", "apt", "cargo", "running"))
    assert "nothing was changed" in text


def test_migration_review_text_shows_extra_changes_and_warnings():
    install = Plan((Step("cargo", "install", "fd", None, Scope.USER, False),))
    remove = Plan(
        (Step("apt", "remove", "fd", None, Scope.SYSTEM, True),),
        simulations=(("apt", SimResult(True, "1 to remove", ("libfoo", "fd-extras"))),),
        warnings=("apt would also remove fd-extras",),
    )
    source = Installed("apt", "fd", "8.7.0", Scope.SYSTEM)
    mp = MigrationPlan("fd", source, "cargo", "fd", install, remove, ("fd", "-V"), ())
    text = migration_review_text(MigrationPlanRow.from_plan(mp))
    assert "also: libfoo" in text and "also: fd-extras" in text
    assert "warning: apt would also remove fd-extras" in text


def test_migration_result_summary():
    entry = journal_entry(3, "fd", "apt", "cargo", "rolled-back")
    result = MigrationResult(entry, ExecutionReport(()), smoke_ok=False)
    assert migration_result_summary(result) == (
        "fd: rolled-back (All 0 steps succeeded, smoke test FAILED)"
    )


def test_migration_result_summary_lists_warnings_on_their_own_lines():
    entry = journal_entry(4, "fd", "apt", "cargo", "done")
    warning = "/home/user/.cargo/bin is not on PATH; the new fd will not be found first"
    result = MigrationResult(entry, ExecutionReport(()), True, (warning,))
    assert migration_result_summary(result).splitlines() == [
        "fd: done (All 0 steps succeeded, smoke test passed)",
        f"warning: {warning}",
    ]


def test_metadata_keys_are_not_migration_targets() -> None:
    curated = {"x": {"binaries": ["x"], "smoke_by": {}, "github": "o/x", "apt": "x", "cargo": "x"}}
    [candidate] = migration_candidates([Installed("apt", "x", "1", Scope.SYSTEM)], curated)
    assert candidate.targets == ("cargo",)
