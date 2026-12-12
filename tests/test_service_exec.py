"""Service.plan / plan_upgrades / simulate / execute against fake adapters and root executor."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

import pytest

from overpkg.core.adapter import Runner, Unsupported
from overpkg.core.events import Event
from overpkg.core.models import Installed, Plan, Scope, SimResult, Step, StepResult, Update
from overpkg.core.runner import SubprocessRunner
from overpkg.core.service import Service
from tests.fakes import (
    FakeAdapter,
    FakeRootExecutor,
    MutatingFakeAdapter,
    RecordingRunner,
    pkg,
)


class _Fatal(BaseException):
    """Stands in for KeyboardInterrupt/SystemExit (a real one would abort pytest)."""


def _svc(*adapters, root=None, events=None) -> Service:
    sink = events.append if events is not None else (lambda _e: None)
    return Service(list(adapters), RecordingRunner(), on_event=sink, root=root)


def _upd(name: str, manager: str, latest: str = "2.0") -> Update:
    return Update(pkg(name, manager), latest)


def test_plan_delegates_to_adapter():
    svc = _svc(MutatingFakeAdapter("pipx"))
    plan = svc.plan("install", "pipx", "black", "24.1")
    assert plan.steps == (Step("pipx", "install", "black", "24.1", Scope.USER, False),)
    assert plan.simulations == () and plan.warnings == ()


def test_plan_unknown_manager_and_missing_cap():
    svc = _svc(FakeAdapter("ro", []))
    with pytest.raises(KeyError):
        svc.plan("install", "nope", "x")
    with pytest.raises(Unsupported):
        svc.plan("remove", "ro", "x")


def test_plan_upgrades_orders_root_first_grouped_and_warns():
    svc = _svc(
        MutatingFakeAdapter("pipx"),
        MutatingFakeAdapter("apt", needs_root=True),
        MutatingFakeAdapter("cargo"),
        FakeAdapter("ro", []),
    )
    plan = svc.plan_upgrades(
        [
            _upd("zz", "pipx"),
            _upd("rg", "cargo"),
            _upd("curl", "apt"),
            _upd("aa", "pipx"),
            _upd("bash", "apt"),
            _upd("x", "ro"),
            _upd("y", "gone"),
        ]
    )
    assert [(s.manager, s.name) for s in plan.steps] == [
        ("apt", "bash"),
        ("apt", "curl"),
        ("cargo", "rg"),
        ("pipx", "aa"),
        ("pipx", "zz"),
    ]
    assert all(s.op == "upgrade" and s.version == "2.0" for s in plan.steps)
    assert len(plan.warnings) == 2
    assert any("ro" in w and "x" in w for w in plan.warnings)
    assert any("gone" in w for w in plan.warnings)


class _RefusingAdapter(MutatingFakeAdapter):
    def plan(self, op, name, version=None, *, scope=None):
        raise Unsupported(self.id, "global prefix not writable")


class _ArchAdapter(MutatingFakeAdapter):
    """Names instances like apt does: `name:arch`."""

    def target_for(self, pkg: Installed) -> str:
        return f"{pkg.name}:{pkg.arch}" if pkg.arch else pkg.name


def test_plan_upgrades_keeps_instances_apart_via_target_for():
    """Regression: libfoo amd64 and i386 used to become two identical `libfoo` steps."""
    adapter = _ArchAdapter("apt", needs_root=True)
    amd64 = replace(pkg("libfoo", "apt"), arch="amd64")
    i386 = replace(pkg("libfoo", "apt"), arch="i386")
    plan = _svc(adapter).plan_upgrades([Update(amd64, "2.0"), Update(i386, "2.0")])
    assert sorted(s.name for s in plan.steps) == ["libfoo:amd64", "libfoo:i386"]


def test_plan_upgrades_without_target_for_uses_plain_name():
    plan = _svc(MutatingFakeAdapter("pipx")).plan_upgrades([_upd("black", "pipx")])
    assert [s.name for s in plan.steps] == ["black"]


def test_plan_upgrades_turns_plan_errors_into_warnings():
    plan = _svc(_RefusingAdapter("npm")).plan_upgrades([_upd("tsc", "npm")])
    assert plan.steps == ()
    assert "not writable" in plan.warnings[0]


async def test_simulate_only_simulating_managers_get_their_own_steps():
    apt = MutatingFakeAdapter("apt", needs_root=True, sim=SimResult(True, "1 upgraded", ("x",)))
    ro = FakeAdapter("plain", [])
    pipx = MutatingFakeAdapter("pipx")
    pipx.caps = pipx.caps & ~pipx.caps.SIMULATE  # pyright: ignore[reportAttributeAccessIssue]
    svc = _svc(apt, pipx, ro)
    plan = svc.plan_upgrades([_upd("curl", "apt"), _upd("black", "pipx")])
    simulated = await svc.simulate(plan)
    assert simulated.steps == plan.steps
    assert simulated.simulations == (("apt", SimResult(True, "1 upgraded", ("x",))),)
    assert apt.simulated == [(plan.steps[0],)]
    assert pipx.simulated == []
    assert simulated.ok


class _SimExplodes(MutatingFakeAdapter):
    async def simulate(self, steps, runner):
        raise RuntimeError("apt locked")


class _SimInterrupted(MutatingFakeAdapter):
    async def simulate(self, steps, runner):
        raise _Fatal


async def test_simulate_failure_becomes_failed_simresult():
    svc = _svc(_SimExplodes("apt", needs_root=True))
    plan = await svc.simulate(svc.plan_upgrades([_upd("curl", "apt")]))
    assert plan.simulations == (("apt", SimResult(False, "apt locked")),)
    assert not plan.ok


async def test_simulate_never_swallows_fatal_exceptions():
    svc = _svc(_SimInterrupted("apt", needs_root=True))
    with pytest.raises(_Fatal):
        await svc.simulate(svc.plan_upgrades([_upd("curl", "apt")]))


def _steps(*specs: tuple[str, str, bool]) -> tuple[Step, ...]:
    return tuple(
        Step(m, "upgrade", n, None, Scope.SYSTEM if r else Scope.USER, r) for m, n, r in specs
    )


async def test_execute_batches_consecutive_root_steps_and_routes_user_steps():
    root = FakeRootExecutor()
    apt = MutatingFakeAdapter("apt", needs_root=True)
    pipx = MutatingFakeAdapter("pipx")
    events: list[Event] = []
    svc = _svc(apt, pipx, root=root, events=events)
    steps = _steps(("apt", "a", True), ("apt", "b", True), ("pipx", "c", False), ("apt", "d", True))
    report = await svc.execute(Plan(steps))
    assert report.ok
    assert [r.step for r in report.results] == list(steps)
    assert root.batches == [steps[:2], steps[3:]]
    assert pipx.executed == [steps[2]]
    assert apt.executed == []  # root steps never run in-process
    assert [(e.kind, e.detail) for e in events] == [
        ("step-start", "upgrade a"),
        ("step-done", "ok"),
        ("step-start", "upgrade b"),
        ("step-done", "ok"),
        ("step-start", "upgrade c"),
        ("step-done", "ok"),
        ("step-start", "upgrade d"),
        ("step-done", "ok"),
    ]


async def test_execute_stops_at_first_failed_user_step():
    pipx = MutatingFakeAdapter("pipx", fail=frozenset({"b"}))
    events: list[Event] = []
    svc = _svc(pipx, root=FakeRootExecutor(), events=events)
    steps = _steps(("pipx", "a", False), ("pipx", "b", False), ("pipx", "c", False))
    report = await svc.execute(Plan(steps))
    assert not report.ok
    assert [r.ok for r in report.results] == [True, False]
    assert report.skipped == steps[2:]
    assert events[-1] == Event("step-done", "pipx", "failed: boom")


async def test_execute_stops_at_failed_root_step_inside_batch():
    root = FakeRootExecutor(fail=frozenset({"b"}))
    pipx = MutatingFakeAdapter("pipx")
    svc = _svc(MutatingFakeAdapter("apt", needs_root=True), pipx, root=root)
    steps = _steps(("apt", "a", True), ("apt", "b", True), ("apt", "c", True), ("pipx", "d", False))
    report = await svc.execute(Plan(steps))
    assert [r.ok for r in report.results] == [True, False]
    assert report.skipped == steps[2:]
    assert pipx.executed == []


class _ShortRoot:
    """Claims success but drops the last result: a misbehaving helper."""

    async def execute(self, steps: Sequence[Step]) -> list[StepResult]:
        return [StepResult(s, True, 0) for s in steps[:-1]]


class _CrashingRoot:
    async def execute(self, steps: Sequence[Step]) -> list[StepResult]:
        raise OSError("pkexec not found")


class _WrongStepRoot:
    async def execute(self, steps: Sequence[Step]) -> list[StepResult]:
        return [StepResult(_steps(("apt", "other", True))[0], True, 0)]


async def test_missing_root_result_is_a_failure():
    svc = _svc(MutatingFakeAdapter("apt", needs_root=True), root=_ShortRoot())
    steps = _steps(("apt", "a", True), ("apt", "b", True))
    report = await svc.execute(Plan(steps))
    assert [r.ok for r in report.results] == [True, False]
    assert "no result" in report.results[1].stderr


async def test_root_executor_exception_fails_first_step_and_skips_rest():
    svc = _svc(MutatingFakeAdapter("apt", needs_root=True), root=_CrashingRoot())
    steps = _steps(("apt", "a", True), ("apt", "b", True))
    report = await svc.execute(Plan(steps))
    assert len(report.results) == 1 and not report.results[0].ok
    assert "pkexec not found" in report.results[0].stderr
    assert report.skipped == steps[1:]


async def test_root_result_for_wrong_step_is_a_failure():
    svc = _svc(MutatingFakeAdapter("apt", needs_root=True), root=_WrongStepRoot())
    report = await svc.execute(Plan(_steps(("apt", "a", True))))
    assert not report.ok
    assert report.results[0].step.name == "a"


class _ExplodingExecute(MutatingFakeAdapter):
    async def execute(self, step, runner):
        raise RuntimeError("venv gone")


class _InterruptedExecute(MutatingFakeAdapter):
    async def execute(self, step, runner):
        raise _Fatal


async def test_adapter_exception_is_failed_step_but_fatal_propagates():
    report = await _svc(_ExplodingExecute("pipx")).execute(Plan(_steps(("pipx", "a", False))))
    assert not report.ok and report.results[0].stderr == "venv gone"
    with pytest.raises(_Fatal):
        await _svc(_InterruptedExecute("pipx")).execute(Plan(_steps(("pipx", "a", False))))


async def test_unknown_manager_in_plan_is_failed_step():
    report = await _svc().execute(Plan(_steps(("ghost", "a", False))))
    assert not report.ok


async def test_root_executor_created_lazily(monkeypatch):
    import overpkg.helper.client as client

    created: list[FakeRootExecutor] = []

    def factory(*_a, **_k):
        created.append(FakeRootExecutor())
        return created[-1]

    monkeypatch.setattr(client, "HelperClient", factory)
    svc = _svc(MutatingFakeAdapter("apt", needs_root=True), MutatingFakeAdapter("pipx"))
    await svc.execute(Plan(_steps(("pipx", "a", False))))
    assert created == []
    report = await svc.execute(Plan(_steps(("apt", "a", True))))
    assert report.ok and len(created) == 1


class _EchoAdapter(MutatingFakeAdapter):
    async def execute(self, step: Step, runner: Runner) -> StepResult:
        import sys

        res = await runner.run([sys.executable, "-c", "print('one'); print('two')"])
        return StepResult(step, res.returncode == 0, res.returncode, res.stdout)


async def test_user_steps_stream_output_events_through_subprocess_runner():
    events: list[Event] = []
    svc = Service([_EchoAdapter("pipx")], SubprocessRunner(), on_event=events.append)
    report = await svc.execute(Plan(_steps(("pipx", "a", False))))
    assert report.ok
    assert [e.detail for e in events if e.kind == "step-output"] == ["one", "two"]
