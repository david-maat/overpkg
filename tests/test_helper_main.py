"""Tests for the privileged root helper entry point (`overpkg.helper.__main__`)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

import pytest

from overpkg.core.adapter import Adapter, CommandResult, Runner, Unsupported
from overpkg.core.adapters.apt import AptAdapter
from overpkg.core.adapters.flatpak import FlatpakAdapter
from overpkg.core.adapters.snap import SnapAdapter
from overpkg.core.models import Op, Scope, Step, StepResult
from overpkg.core.runner import SubprocessRunner
from overpkg.helper import __main__ as helper_main
from overpkg.helper import wire
from tests.fakes import MutatingFakeAdapter, RecordingRunner


def _apt_step(
    name: str = "ripgrep",
    *,
    op: Op = "install",
    version: str | None = None,
    scope: Scope = Scope.SYSTEM,
    needs_root: bool = True,
    manager: str = "apt",
    reversible: bool = True,
) -> Step:
    return Step(
        manager=manager,
        op=op,
        name=name,
        version=version,
        scope=scope,
        needs_root=needs_root,
        reversible=reversible,
    )


def _decode_events(stdout: io.StringIO) -> list[dict[str, Any]]:
    lines = stdout.getvalue().splitlines()
    return [wire.decode_event(line) for line in lines]


def _run_main(
    monkeypatch: pytest.MonkeyPatch,
    raw_in: bytes,
    *,
    adapters: dict[str, Adapter] | None = None,
    geteuid: int = 0,
    isolated: bool = True,
    runner: Runner | None = None,
) -> tuple[int, list[dict[str, Any]], bool]:
    """Invoke `helper_main.main` safely with monkeypatched hardening."""
    monkeypatch.setattr(helper_main, "_harden", lambda: None)
    called_adapters = False

    def adapters_factory() -> dict[str, Adapter]:
        nonlocal called_adapters
        called_adapters = True
        if adapters is not None:
            return adapters
        return {"apt": MutatingFakeAdapter("apt", needs_root=True)}

    out = io.StringIO()
    code = helper_main.main(
        stdin=io.BytesIO(raw_in),
        stdout=out,
        geteuid=lambda: geteuid,
        isolated=lambda: isolated,
        adapters_factory=adapters_factory,
        runner_factory=lambda: runner if runner is not None else RecordingRunner(),
    )
    return code, _decode_events(out), called_adapters


def test_non_root_refused_before_hardening_or_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    hardened = False

    def record_harden() -> None:
        nonlocal hardened
        hardened = True

    monkeypatch.setattr(helper_main, "_harden", record_harden)
    adapters_called = False

    def adapters_factory() -> dict[str, Adapter]:
        nonlocal adapters_called
        adapters_called = True
        return {}

    out = io.StringIO()
    code = helper_main.main(
        stdin=io.BytesIO(wire.encode_request([_apt_step()])),
        stdout=out,
        geteuid=lambda: 1000,
        isolated=lambda: True,
        adapters_factory=adapters_factory,
        runner_factory=RecordingRunner,
    )

    events = _decode_events(out)
    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "root" in events[0]["message"]
    assert not adapters_called
    assert not hardened


def test_not_isolated_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    code, events, called_adapters = _run_main(
        monkeypatch,
        wire.encode_request([_apt_step()]),
        geteuid=0,
        isolated=False,
    )
    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "-I" in events[0]["message"]
    assert not called_adapters


def test_harden_runs_umask_and_chdir_after_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, object]] = []
    monkeypatch.setattr(os, "umask", lambda mode: calls.append(("umask", mode)) or 0o022)
    monkeypatch.setattr(os, "chdir", lambda path: calls.append(("chdir", path)))

    out = io.StringIO()
    adapter = MutatingFakeAdapter("apt", needs_root=True)
    code = helper_main.main(
        stdin=io.BytesIO(wire.encode_request([_apt_step()])),
        stdout=out,
        geteuid=lambda: 0,
        isolated=lambda: True,
        adapters_factory=lambda: {"apt": adapter},
        runner_factory=RecordingRunner,
    )

    assert code == 0
    assert calls == [("umask", 0o022), ("chdir", "/")]


def test_valid_apt_request_streams_events_and_executes(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step("ripgrep", version="14.1.0-1")

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": adapter},
    )

    assert code == 0
    assert [e["event"] for e in events] == ["step-start", "result", "done"]
    assert wire.step_from_dict(events[0]["step"]) == step
    result = wire.result_from_dict(events[1]["result"])
    assert result.step == step
    assert result.ok is True
    assert result.returncode == 0
    assert adapter.executed == [step]


def test_rejects_disallowed_manager_even_if_in_adapters(monkeypatch: pytest.MonkeyPatch) -> None:
    pipx = MutatingFakeAdapter("pipx", needs_root=True)
    step = _apt_step("ruff", manager="pipx")

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"pipx": pipx},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "pipx" in events[0]["message"]
    assert pipx.executed == []


def test_rejects_unknown_manager(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step("curl", manager="evil")

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


def test_rejects_missing_allowed_adapter(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step("firefox", manager="snap")

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


def test_rejects_needs_root_false(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=False)
    step = _apt_step("ripgrep", needs_root=False, scope=Scope.SYSTEM)

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


def test_rejects_user_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step("ripgrep", scope=Scope.USER, needs_root=True)

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


@pytest.mark.parametrize(
    "bad_name",
    ["-rf", "a b", "x;rm", "", "../x", "a" * 300, "foo\n"],
)
def test_rejects_bad_package_names(monkeypatch: pytest.MonkeyPatch, bad_name: str) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step(bad_name)

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


@pytest.mark.parametrize("bad_version", ["1.0 ; x", "-1", ""])
def test_rejects_bad_versions(monkeypatch: pytest.MonkeyPatch, bad_version: str) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    step = _apt_step("ripgrep", version=bad_version)

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


def test_rejects_step_adapter_would_not_plan(monkeypatch: pytest.MonkeyPatch) -> None:
    class DifferentPlanAdapter(MutatingFakeAdapter):
        def plan(
            self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
        ) -> list[Step]:
            return [Step(self.id, op, name, "9.9.9", Scope.SYSTEM, True)]

    apt = DifferentPlanAdapter("apt", needs_root=True)
    step = _apt_step("ripgrep", version=None)

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "refused" in events[0]["message"]
    assert apt.executed == []


def test_rejects_when_adapter_plan_raises_unsupported(monkeypatch: pytest.MonkeyPatch) -> None:
    class RefusingAdapter(MutatingFakeAdapter):
        def plan(
            self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
        ) -> list[Step]:
            raise Unsupported(self.id, op)

    apt = RefusingAdapter("apt", needs_root=True)
    step = _apt_step("ripgrep")

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([step]),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "refused" in events[0]["message"]
    assert apt.executed == []


def test_validate_rejects_bad_op_directly() -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    bad_step = _apt_step("ripgrep", op=cast(Op, "purge"))
    with pytest.raises(ValueError, match="operation"):
        helper_main.validate(bad_step, {"apt": apt})


def test_empty_step_list_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request([]),
        adapters={"apt": apt},
    )
    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert apt.executed == []


def test_second_step_invalid_runs_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True)
    steps = [_apt_step("ripgrep"), _apt_step("-rf")]

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request(steps),
        adapters={"apt": apt},
    )

    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert "step 1" in events[0]["message"]
    assert apt.executed == []


def test_stops_at_first_failed_step(monkeypatch: pytest.MonkeyPatch) -> None:
    apt = MutatingFakeAdapter("apt", needs_root=True, fail=frozenset({"badpkg"}))
    steps = [_apt_step("one"), _apt_step("badpkg"), _apt_step("three")]

    code, events, _ = _run_main(
        monkeypatch,
        wire.encode_request(steps),
        adapters={"apt": apt},
    )

    assert code == 1
    assert [e["event"] for e in events] == [
        "step-start",
        "result",
        "step-start",
        "result",
        "done",
    ]
    r0 = wire.result_from_dict(events[1]["result"])
    r1 = wire.result_from_dict(events[3]["result"])
    assert r0.ok is True and r0.step.name == "one"
    assert r1.ok is False and r1.step.name == "badpkg"
    assert [s.name for s in apt.executed] == ["one", "badpkg"]


async def test_execute_runtime_error_becomes_failed_result() -> None:
    class ExplodingAdapter(MutatingFakeAdapter):
        async def execute(self, step: Step, runner: Runner) -> StepResult:
            self.executed.append(step)
            raise RuntimeError("dpkg lock held")

    apt = ExplodingAdapter("apt", needs_root=True)
    steps = [_apt_step("one"), _apt_step("two")]
    lines: list[str] = []

    code = await helper_main.serve(steps, {"apt": apt}, RecordingRunner(), lines.append)

    events = [wire.decode_event(line) for line in lines]
    assert code == 1
    assert [e["event"] for e in events] == ["step-start", "result", "done"]
    res = wire.result_from_dict(events[1]["result"])
    assert res.ok is False
    assert res.returncode == -1
    assert res.stderr == "dpkg lock held"
    assert [s.name for s in apt.executed] == ["one"]


async def test_execute_empty_exception_uses_type_name() -> None:
    class SilentErrorAdapter(MutatingFakeAdapter):
        async def execute(self, step: Step, runner: Runner) -> StepResult:
            raise RuntimeError()

    apt = SilentErrorAdapter("apt", needs_root=True)
    lines: list[str] = []

    code = await helper_main.serve(
        [_apt_step("one")], {"apt": apt}, RecordingRunner(), lines.append
    )

    events = [wire.decode_event(line) for line in lines]
    assert code == 1
    res = wire.result_from_dict(events[1]["result"])
    assert res.ok is False
    assert res.returncode == -1
    assert res.stderr == "RuntimeError"


async def test_execute_keyboard_interrupt_propagates() -> None:
    class InterruptAdapter(MutatingFakeAdapter):
        async def execute(self, step: Step, runner: Runner) -> StepResult:
            raise KeyboardInterrupt

    apt = InterruptAdapter("apt", needs_root=True)
    lines: list[str] = []

    with pytest.raises(KeyboardInterrupt):
        await helper_main.serve([_apt_step("one")], {"apt": apt}, RecordingRunner(), lines.append)


@pytest.mark.parametrize(
    "bad_input",
    [
        b"not json at all",
        json.dumps({"version": 99, "steps": []}).encode(),
        json.dumps({"version": 1, "steps": [], "extra": 1}).encode(),
        b"x" * (wire.MAX_REQUEST_BYTES + 10),
    ],
)
def test_malformed_stdin_returns_error_exit_2(
    monkeypatch: pytest.MonkeyPatch, bad_input: bytes
) -> None:
    code, events, called_adapters = _run_main(monkeypatch, bad_input)
    assert code == 2
    assert len(events) == 1
    assert events[0]["event"] == "error"
    assert not called_adapters


def test_builtin_adapters_exact_set_and_types() -> None:
    adapters = helper_main.builtin_adapters()
    assert set(adapters) == {"apt", "snap", "flatpak"}
    assert isinstance(adapters["apt"], AptAdapter)
    assert isinstance(adapters["snap"], SnapAdapter)
    assert isinstance(adapters["flatpak"], FlatpakAdapter)


def test_helper_env_is_fixed_and_clean() -> None:
    env = helper_main.HELPER_ENV
    assert "HOME" not in env
    assert "PYTHONPATH" not in env
    assert not any(k.startswith("PYTHON") for k in env)
    assert env["PATH"].split(":") == [
        "/usr/sbin",
        "/usr/bin",
        "/sbin",
        "/bin",
        "/run/current-system/sw/bin",
        "/run/current-system/sw/sbin",
    ]
    assert env["LC_ALL"] == "C.UTF-8"
    assert env["LANG"] == "C.UTF-8"
    assert env["DEBIAN_FRONTEND"] == "noninteractive"
    assert env["NO_COLOR"] == "1"


def test_validate_accepts_debian_epoch_version():
    from overpkg.core.adapters.apt import AptAdapter
    from overpkg.helper.__main__ import validate

    adapter = AptAdapter()
    step = adapter.plan("install", "vim", "2:9.1.0016-1")[0]
    validate(step, {"apt": adapter})  # pyright: ignore[reportArgumentType]


async def test_serve_truncates_large_step_output() -> None:
    class VerboseAdapter(MutatingFakeAdapter):
        async def execute(self, step: Step, runner: Runner) -> StepResult:
            self.executed.append(step)
            big = "x" * (100_000 - 4) + "TAIL"
            return StepResult(step=step, ok=True, returncode=0, stdout=big, stderr="")

    apt = VerboseAdapter("apt", needs_root=True)
    lines: list[str] = []

    code = await helper_main.serve(
        [_apt_step("ripgrep")], {"apt": apt}, RecordingRunner(), lines.append
    )

    assert code == 0
    result_lines = [line for line in lines if wire.decode_event(line)["event"] == "result"]
    assert len(result_lines) == 1
    assert len(result_lines[0].encode()) < wire.MAX_EVENT_LINE_BYTES

    result = wire.result_from_dict(wire.decode_event(result_lines[0])["result"])
    expected_marker = (
        f"[overpkg: output truncated, showing last {wire.MAX_OUTPUT_CHARS} of 100000 characters]\n"
    )
    assert result.stdout.startswith(expected_marker)
    assert result.stdout.endswith("TAIL")
    assert len(result.stdout) == len(expected_marker) + wire.MAX_OUTPUT_CHARS


# --- review fixes: exact apt names, per-manager validation, step-named refusals --------

_RESOLVE_FMT = "${Package}\t${Architecture}\t${db:Status-Abbrev}\n"


def _sys_step(manager: str, op: Op, name: str, version: str | None = None) -> Step:
    return Step(manager, op, name, version, Scope.SYSTEM, needs_root=True)


@pytest.mark.parametrize(
    ("op", "name", "probe", "stdout", "rc"),
    [
        ("remove", "nan.", ("dpkg-query", "-W", "-f", _RESOLVE_FMT, "--", "nan."), "", 1),
        ("upgrade", "libc.", ("dpkg-query", "-W", "-f", _RESOLVE_FMT, "--", "libc."), "", 1),
        ("install", "nano-", ("apt-cache", "pkgnames", "nano-"), "nano-tiny\n", 0),
        ("remove", "cowsay+", ("dpkg-query", "-W", "-f", _RESOLVE_FMT, "--", "cowsay+"), "", 1),
    ],
)
def test_helper_refuses_apt_names_without_exact_package(
    monkeypatch: pytest.MonkeyPatch, op: Op, name: str, probe: tuple[str, ...], stdout: str, rc: int
) -> None:
    """Regression: apt-get regex/suffix fallback (`nan.` -> nano) must never reach apt-get."""
    runner = RecordingRunner()
    runner.add(probe, stdout=stdout, returncode=rc)
    step = _sys_step("apt", op, name)

    code, events, _ = _run_main(
        monkeypatch, wire.encode_request([step]), adapters={"apt": AptAdapter()}, runner=runner
    )

    assert code == 2
    assert [e["event"] for e in events] == ["error"]
    assert f"step 0 (apt {op} {name!r})" in events[0]["message"]
    assert all(argv[0] != "apt-get" for argv, _ in runner.calls)


def test_helper_runs_apt_with_arch_qualified_exact_name(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = RecordingRunner()
    probe = ("dpkg-query", "-W", "-f", _RESOLVE_FMT, "--", "g++")
    runner.add(probe, stdout="g++\tamd64\tii \n")
    runner.add(("apt-get", "install", "--only-upgrade", "-y", "g++:amd64"))
    step = _sys_step("apt", "upgrade", "g++")

    code, events, _ = _run_main(
        monkeypatch, wire.encode_request([step]), adapters={"apt": AptAdapter()}, runner=runner
    )

    assert code == 0, events
    assert ((("apt-get", "install", "--only-upgrade", "-y", "g++:amd64"), True)) in runner.calls


def test_helper_accepts_snap_install_channel(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: `latest/stable` was rejected by the old global version regex."""
    snap = SnapAdapter()
    step = snap.plan("install", "firefox", "latest/stable")[0]
    runner = RecordingRunner()
    runner.add(("snap", "install", "firefox", "--channel=latest/stable"))

    code, events, _ = _run_main(
        monkeypatch, wire.encode_request([step]), adapters={"snap": snap}, runner=runner
    )

    assert code == 0, events


def test_helper_refusal_names_the_offending_step(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regression: a bad later step used to be reported as `step 0`."""
    ok = _apt_step("ripgrep")
    bad = _apt_step("x;rm")

    code, events, _ = _run_main(monkeypatch, wire.encode_request([ok, bad]))

    assert code == 2
    assert events[0]["message"].startswith("step 1 (apt install 'x;rm'):")


def test_planned_flatpak_upgrades_pass_helper_validation() -> None:
    """Regression: `3.0.4 (new build)` as Step.version made the helper refuse the whole
    root batch; stable and beta of one app must stay two distinct, valid steps."""
    from dataclasses import replace

    from overpkg.core.models import Installed, Update
    from overpkg.core.service import Service

    base = Installed("flatpak", "org.gimp.GIMP", "3.0.4", Scope.SYSTEM, arch="x86_64")
    stable = replace(base, branch="stable")
    beta = replace(base, branch="beta")
    flatpak = FlatpakAdapter()
    svc = Service([flatpak], RecordingRunner())
    plan = svc.plan_upgrades([Update(stable, "3.0.4 (new build)"), Update(beta, "3.1.0")])

    assert sorted(s.name for s in plan.steps) == [
        "org.gimp.GIMP/x86_64/beta",
        "org.gimp.GIMP/x86_64/stable",
    ]
    for step in plan.steps:
        assert step.version is None
        helper_main.validate(step, {"flatpak": flatpak})


# --- cancellation: signals and broken stdout pipe ------------------------------------


class _BlockingRunner:
    """Fake runner whose `run()` awaits forever and records cancellation cleanup."""

    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.cancelled = False

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        self.started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        raise AssertionError("unreachable")  # pragma: no cover


class _RunnerDelegatingAdapter(MutatingFakeAdapter):
    """Fake adapter whose `execute()` delegates directly to `runner.run(...)`."""

    def __init__(self, argv: Sequence[str] = ("true",)) -> None:
        super().__init__("apt", needs_root=True)
        self._argv = tuple(argv)

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        self.executed.append(step)
        res = await runner.run(self._argv, root=step.needs_root)
        return StepResult(step, res.returncode == 0, res.returncode, res.stdout, res.stderr)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP, signal.SIGINT])
async def test_serve_signal_handler_cancels_runner_and_writes_error_event(
    monkeypatch: pytest.MonkeyPatch, sig: signal.Signals
) -> None:
    """SIGTERM/SIGHUP/SIGINT handlers cancel the active runner, emit error, and exit non-zero."""
    loop = asyncio.get_running_loop()
    installed: dict[int, tuple[Callable[..., Any], tuple[Any, ...]]] = {}
    removed: list[int] = []

    real_add = loop.add_signal_handler
    real_remove = loop.remove_signal_handler

    def spy_add(signum: int, callback: Callable[..., Any], *args: Any) -> None:
        installed[signum] = (callback, args)
        real_add(signum, callback, *args)

    def spy_remove(signum: int) -> bool:
        removed.append(signum)
        return real_remove(signum)

    monkeypatch.setattr(loop, "add_signal_handler", spy_add)
    monkeypatch.setattr(loop, "remove_signal_handler", spy_remove)

    runner = _BlockingRunner()
    adapter = _RunnerDelegatingAdapter()
    lines: list[str] = []

    task = asyncio.create_task(
        helper_main.serve([_apt_step("ripgrep")], {"apt": adapter}, runner, lines.append)
    )
    await asyncio.wait_for(runner.started.wait(), timeout=5.0)

    assert {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}.issubset(installed)
    callback, args = installed[sig]
    callback(*args)

    code = await asyncio.wait_for(task, timeout=5.0)

    assert runner.cancelled is True
    assert code == 128 + int(sig)
    events = [wire.decode_event(line) for line in lines]
    assert events[-1] == {"event": "error", "message": "cancelled"}
    assert {signal.SIGTERM, signal.SIGHUP, signal.SIGINT}.issubset(removed)


def test_serve_real_sigterm_in_isolated_subprocess_cancels_runner_and_writes_error(
    tmp_path: Path,
) -> None:
    """Real SIGTERM delivered to the helper cancels the runner and emits a cancelled error."""
    marker = tmp_path / "runner_cancelled"
    script = f"""
import asyncio, os, signal, sys
from pathlib import Path
from overpkg.core.models import Scope, Step, StepResult
from overpkg.helper import __main__ as helper_main
from tests.fakes import MutatingFakeAdapter

class BlockingRunner:
    async def run(self, argv, *, root=False, check=False):
        os.kill(os.getpid(), signal.SIGTERM)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            Path({str(marker)!r}).write_text("cleaned-up", encoding="utf-8")
            raise

class DelegatingAdapter(MutatingFakeAdapter):
    async def execute(self, step, runner):
        await runner.run(("sleep", "30"), root=True)
        return StepResult(step, True, 0)

step = Step("apt", "install", "ripgrep", None, Scope.SYSTEM, needs_root=True)
def write(line):
    sys.stdout.write(line)
    sys.stdout.flush()

adapters = {{"apt": DelegatingAdapter("apt", needs_root=True)}}
rc = asyncio.run(helper_main.serve([step], adapters, BlockingRunner(), write))
raise SystemExit(rc)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )

    assert proc.returncode == 128 + int(signal.SIGTERM), proc.stderr
    assert marker.read_text(encoding="utf-8") == "cleaned-up"
    events = [wire.decode_event(line) for line in proc.stdout.splitlines()]
    assert events[-1] == {"event": "error", "message": "cancelled"}


async def test_serve_signal_cancellation_terminates_subprocess_runner_process_group(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Signal cancellation propagates into SubprocessRunner.run and reaps its process group."""
    loop = asyncio.get_running_loop()
    installed: dict[int, tuple[Callable[..., Any], tuple[Any, ...]]] = {}
    real_add = loop.add_signal_handler

    def spy_add(signum: int, callback: Callable[..., Any], *args: Any) -> None:
        installed[signum] = (callback, args)
        real_add(signum, callback, *args)

    monkeypatch.setattr(loop, "add_signal_handler", spy_add)

    started = asyncio.Event()
    pids: list[tuple[int, int]] = []

    def on_line(line: str) -> None:
        if line.startswith("started "):
            _, sh_pid_s, sleep_pid_s = line.split()
            pids.append((int(sh_pid_s), int(sleep_pid_s)))
            started.set()

    runner = SubprocessRunner(allow_root=True, geteuid=lambda: 0, on_line=on_line)
    adapter = _RunnerDelegatingAdapter(("sh", "-c", "sleep 30 & echo started $$ $!; wait"))
    lines: list[str] = []

    task = asyncio.create_task(
        helper_main.serve([_apt_step("ripgrep")], {"apt": adapter}, runner, lines.append)
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    sh_pid, sleep_pid = pids[0]
    pgid = os.getpgid(sh_pid)
    assert pgid == sh_pid
    assert os.getpgid(sleep_pid) == pgid

    try:
        callback, args = installed[signal.SIGTERM]
        callback(*args)
        code = await asyncio.wait_for(task, timeout=5.0)
        assert code == 128 + int(signal.SIGTERM)
        events = [wire.decode_event(line) for line in lines]
        assert events[-1] == {"event": "error", "message": "cancelled"}
        with pytest.raises(ProcessLookupError):
            os.killpg(pgid, 0)
        with pytest.raises(ProcessLookupError):
            os.kill(sleep_pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(sleep_pid, signal.SIGKILL)


async def test_serve_broken_stdout_pipe_stops_execution_and_returns_nonzero() -> None:
    """When stdout breaks mid-session, remaining steps are skipped and serve exits non-zero."""
    adapter = MutatingFakeAdapter("apt", needs_root=True)
    steps = [_apt_step("one"), _apt_step("two")]
    writes: list[str] = []

    def broken_after_first(line: str) -> None:
        if len(writes) >= 1:
            raise BrokenPipeError(32, "Broken pipe")
        writes.append(line)

    code = await helper_main.serve(steps, {"apt": adapter}, RecordingRunner(), broken_after_first)

    assert code != 0
    assert [s.name for s in adapter.executed] == ["one"]


async def test_serve_signal_with_broken_stdout_still_cleans_up_and_exits_nonzero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If stdout is already broken when a signal arrives, cleanup still runs and exit is clean."""
    loop = asyncio.get_running_loop()
    installed: dict[int, tuple[Callable[..., Any], tuple[Any, ...]]] = {}
    real_add = loop.add_signal_handler

    def spy_add(signum: int, callback: Callable[..., Any], *args: Any) -> None:
        installed[signum] = (callback, args)
        real_add(signum, callback, *args)

    monkeypatch.setattr(loop, "add_signal_handler", spy_add)

    runner = _BlockingRunner()
    adapter = _RunnerDelegatingAdapter()
    writes: list[str] = []

    def broken_on_cancel(line: str) -> None:
        if len(writes) >= 1:
            raise BrokenPipeError(32, "Broken pipe")
        writes.append(line)

    task = asyncio.create_task(
        helper_main.serve([_apt_step("ripgrep")], {"apt": adapter}, runner, broken_on_cancel)
    )
    await asyncio.wait_for(runner.started.wait(), timeout=5.0)
    callback, args = installed[signal.SIGTERM]
    callback(*args)

    code = await asyncio.wait_for(task, timeout=5.0)

    assert runner.cancelled is True
    assert code == 128 + int(signal.SIGTERM)
