from overpkg.core.events import Event
from overpkg.core.models import (
    ExecutionReport,
    Installed,
    Plan,
    Scope,
    SimResult,
    Step,
    StepResult,
    Update,
)
from overpkg.views.plans import (
    OperationGuard,
    PlanRow,
    StepRow,
    UpdateChoice,
    event_line,
    plan_text,
    report_summary,
    result_rows,
    upgrade_review_text,
)
from overpkg.views.service import ServiceAPI
from tests.fakes import FakeService, step


def test_step_row_label_and_root_marker():
    row = StepRow.from_step(step("curl", "apt", root=True), 1)
    assert row.label == "upgrade curl -> 2.0 (apt, system)"
    assert row.root_marker == "#"
    remove = StepRow.from_step(step("bat", "cargo", "remove"), 2)
    assert remove.label == "remove bat (cargo, user)"
    assert remove.root_marker == ""


def test_plan_row_summary_counts_root_steps_and_managers():
    plan = Plan(
        (step("curl", "apt", root=True), step("bat", "cargo"), step("jq", "apt", root=True))
    )
    row = PlanRow.from_plan(plan)
    assert [s.index for s in row.steps] == [1, 2, 3]
    assert row.managers == ("apt", "cargo")
    assert row.summary == "3 steps (2 needs root) across apt, cargo"
    assert row.needs_root and row.can_execute


def test_empty_plan_cannot_execute():
    row = PlanRow.from_plan(Plan(()))
    assert row.summary == "Nothing to do"
    assert not row.can_execute


def test_failed_simulation_blocks_execution_and_is_rendered():
    plan = Plan(
        (step("curl", "apt", root=True),),
        simulations=(("apt", SimResult(False, "conflict", ("libssl3",))),),
        warnings=("pipx lacks upgrade",),
    )
    row = PlanRow.from_plan(plan)
    assert not row.ok and not row.can_execute
    assert row.simulations[0].status == "FAILED"
    text = plan_text(row)
    assert "  1. # upgrade curl -> 2.0 (apt, system)" in text
    assert "simulation apt: FAILED - conflict" in text
    assert "also: libssl3" in text
    assert "warning: pipx lacks upgrade" in text


def test_result_rows_number_executed_then_skipped():
    a, b, c = step("a"), step("b"), step("c")
    report = ExecutionReport(
        (StepResult(a, True, 0), StepResult(b, False, 100, stderr="E: boom\nE: broken\n\n")),
        skipped=(c,),
    )
    rows = result_rows(report)
    assert [(r.index, r.name, r.status) for r in rows] == [
        (1, "a", "ok"),
        (2, "b", "failed"),
        (3, "c", "skipped"),
    ]
    assert rows[1].detail == "E: broken"
    assert rows[2].returncode is None
    assert report_summary(report) == "1 of 3 steps failed, 1 skipped"


def test_report_summary_all_ok():
    report = ExecutionReport((StepResult(step("a"), True, 0),))
    assert report_summary(report) == "All 1 step succeeded"


def test_event_line():
    assert event_line(Event("step-done", "apt", "ok")) == "[apt] step-done: ok"
    assert event_line(Event("adapter-start", "npm")) == "[npm] adapter-start"


def test_fake_service_matches_protocol():
    svc: ServiceAPI = FakeService()
    assert svc is not None


def test_real_service_matches_protocol():
    from overpkg.core.service import Service

    svc: ServiceAPI = Service([])  # pyright verifies the structural match
    assert svc is not None


def test_describe_error_never_empty():
    from overpkg.views.plans import describe_error

    assert describe_error(NotImplementedError()) == "NotImplementedError"
    assert describe_error(ValueError("bad tool")) == "bad tool"


def _flatpak_pair() -> tuple[Update, Update]:
    user = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.USER, arch="x86_64")
    system = Installed("flatpak", "org.gimp.GIMP", "2.10.36", Scope.SYSTEM, arch="x86_64")
    return Update(user, "2.10.38"), Update(system, "2.10.38")


def test_update_choices_keep_scope_and_identity():
    user, system = _flatpak_pair()
    a, b = UpdateChoice(user), UpdateChoice(system)
    assert a != b
    assert a.update is user and b.update is system
    assert a.where == "flatpak, user, x86_64"
    assert b.label == "org.gimp.GIMP 2.10.36 -> 2.10.38 (flatpak, system, x86_64)"
    plain = UpdateChoice(Update(Installed("cargo", "bat", "0.24.0", Scope.USER), "0.25.0"))
    assert plain.arch == ""
    assert plain.where == "cargo, user"


def test_upgrade_review_text_shows_target_from_update_not_step():
    user, _system = _flatpak_pair()
    # flatpak upgrade steps carry no version: the target must come from the Update.
    plan = Plan((Step("flatpak", "upgrade", "org.gimp.GIMP", None, Scope.USER, False),))
    text = upgrade_review_text([user], PlanRow.from_plan(plan))
    assert "  - org.gimp.GIMP 2.10.36 -> 2.10.38 (flatpak, user, x86_64)" in text
    assert "upgrade org.gimp.GIMP (flatpak, user)" in text
    assert "None" not in text


def test_operation_guard_is_exclusive_and_ignores_stale_tokens():
    guard = OperationGuard()
    changes: list[str | None] = []
    guard.subscribe(lambda: changes.append(guard.active))
    first = guard.acquire("upgrade")
    assert first is not None and guard.busy and guard.token == first
    assert guard.acquire("migrate") is None
    assert guard.reason == "Wait: upgrade is still running"
    guard.release(first)
    assert not guard.busy and guard.reason == "" and guard.token is None
    second = guard.acquire("migrate")
    guard.release(first)  # stale: must not release the newer operation
    assert guard.active == "migrate"
    guard.release(second)
    guard.release(second)  # idempotent
    assert changes == ["upgrade", None, "migrate", None]
