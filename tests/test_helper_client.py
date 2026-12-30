"""Unit tests for overpkg.helper.client using an in-memory fake HelperProcess."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import sys
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

import pytest

from overpkg.core.adapter import FileInstall, RootExecutor, RootInstaller
from overpkg.core.binaryinfo import file_identity
from overpkg.core.models import Op, Scope, Step, StepResult
from overpkg.helper import client as client_mod
from overpkg.helper import wire
from overpkg.helper.client import (
    HelperClient,
    HelperProcess,
    HelperProtocolError,
    Launcher,
    _SubprocessHelper,
    helper_argv,
    spawn_script,
    spawn_subprocess,
)
from overpkg.helper.trust import UntrustedHelperError


@pytest.fixture(autouse=True)
def _trust_this_checkout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The test venv is user-owned; trust is tested separately (test_helper_trust.py)."""
    monkeypatch.setattr(client_mod, "verify_helper_trust", lambda _python: None)


async def test_untrusted_install_refuses_before_spawning() -> None:
    """Regression: a user-writable overpkg install must never be launched as root."""
    spawned: list[Sequence[str]] = []

    async def spawn(argv: Sequence[str]) -> HelperProcess:
        spawned.append(argv)
        raise AssertionError("must not spawn")

    def refuse(python: str) -> None:
        raise UntrustedHelperError(f"{python}: owned by uid 1000, not root")

    client = HelperClient("sudo", spawn=spawn, python="/home/user/venv/bin/python", verify=refuse)
    with pytest.raises(UntrustedHelperError, match="uid 1000"):
        await client.execute([_step("curl")])
    assert spawned == []


def _step(name: str, *, op: Op = "install", version: str | None = None) -> Step:
    return Step(
        manager="apt",
        op=op,
        name=name,
        version=version,
        scope=Scope.SYSTEM,
        needs_root=True,
    )


def _line(kind: wire.EventKind, **fields: object) -> str:
    """Build one decoded stdout line (without trailing newline) via `wire.encode_event`."""
    return wire.encode_event(kind, **fields).rstrip("\n")


@dataclass
class FakeHelperProcess:
    """In-memory `HelperProcess` for unit tests; never spawns a real process."""

    stdout_lines: list[str]
    returncode: int = 0
    sent: bytes | None = None
    waited: bool = False
    killed: int = 0

    async def send(self, data: bytes) -> None:
        self.sent = data

    async def lines(self) -> AsyncIterator[str]:
        for line in self.stdout_lines:
            yield line

    async def wait(self) -> int:
        self.waited = True
        return self.returncode

    async def kill(self) -> None:
        self.killed += 1


@dataclass
class FakeSpawner:
    """Records spawn calls and hands back a canned `FakeHelperProcess`."""

    proc: FakeHelperProcess
    argvs: list[list[str]] = field(default_factory=list)

    async def __call__(self, argv: Sequence[str]) -> HelperProcess:
        self.argvs.append(list(argv))
        return self.proc


# --- helper_argv ---------------------------------------------------------------------


def test_helper_argv_explicit_launchers() -> None:
    assert helper_argv("pkexec", python="/usr/bin/python3") == [
        "pkexec",
        "/usr/bin/python3",
        "-I",
        "-m",
        "overpkg.helper",
    ]
    assert helper_argv("sudo", python="/usr/bin/python3") == [
        "sudo",
        "/usr/bin/python3",
        "-I",
        "-m",
        "overpkg.helper",
    ]


def test_helper_argv_auto_uses_isatty() -> None:
    assert helper_argv("auto", python="/usr/bin/python3", isatty=lambda: True)[0] == "sudo"
    assert helper_argv("auto", python="/usr/bin/python3", isatty=lambda: False)[0] == "pkexec"


def test_helper_argv_rejects_relative_python() -> None:
    with pytest.raises(ValueError, match="absolute"):
        helper_argv("sudo", python="python3")
    with pytest.raises(ValueError, match="absolute"):
        helper_argv("pkexec", python="./venv/bin/python")
    with pytest.raises(ValueError, match="absolute"):
        helper_argv("auto", python="", isatty=lambda: True)


def test_helper_argv_rejects_unknown_launcher() -> None:
    bad = cast(Launcher, "doas")
    with pytest.raises(ValueError, match="launcher"):
        helper_argv(bad, python="/usr/bin/python3")


# --- HelperClient.execute ------------------------------------------------------------


def test_helper_client_implements_root_executor() -> None:
    executor: RootExecutor = HelperClient()
    assert executor is not None


async def test_execute_empty_steps_does_not_spawn() -> None:
    called = False

    async def fail_spawn(argv: Sequence[str]) -> HelperProcess:
        nonlocal called
        called = True
        raise AssertionError("spawn must not be called for empty steps")

    client = HelperClient("sudo", spawn=fail_spawn, python="/usr/bin/python3")
    assert await client.execute([]) == []
    assert not called


async def test_execute_happy_path_two_steps() -> None:
    s1 = _step("ripgrep")
    s2 = _step("fd-find", op="upgrade", version="9.0")
    r1 = StepResult(s1, ok=True, returncode=0, stdout="installed ripgrep\n")
    r2 = StepResult(s2, ok=True, returncode=0, stdout="upgraded fd-find\n")

    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
            _line("step-start", step=wire.step_to_dict(s2)),
            _line("result", result=wire.result_to_dict(r2)),
            _line("done"),
        ],
        returncode=0,
    )
    spawner = FakeSpawner(proc)
    client = HelperClient("pkexec", spawn=spawner, python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert results == [r1, r2]
    assert proc.waited
    assert proc.sent == wire.encode_request([s1, s2])
    assert spawner.argvs == [["pkexec", "/usr/bin/python3", "-I", "-m", "overpkg.helper"]]


async def test_execute_stops_at_failed_result() -> None:
    s1, s2, s3 = _step("a"), _step("b"), _step("c")
    r1 = StepResult(s1, ok=True, returncode=0)
    r2 = StepResult(s2, ok=False, returncode=100, stderr="dpkg error")

    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
            _line("step-start", step=wire.step_to_dict(s2)),
            _line("result", result=wire.result_to_dict(r2)),
            # Even if the helper sent anything after the failure, client stops collecting.
            _line("done"),
        ],
        returncode=1,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2, s3])

    assert results == [r1, r2]
    assert proc.waited


async def test_execute_error_event_fails_current_step() -> None:
    s1, s2 = _step("a"), _step("b")
    r1 = StepResult(s1, ok=True, returncode=0)
    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
            _line("error", message="apt: rejected package name"),
        ],
        returncode=2,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 2
    assert results[0] == r1
    assert results[1] == StepResult(
        step=s2, ok=False, returncode=2, stderr="apt: rejected package name"
    )
    assert proc.waited


async def test_execute_error_event_at_first_step_with_zero_exit() -> None:
    s1, s2 = _step("a"), _step("b")
    proc = FakeHelperProcess(
        stdout_lines=[_line("error", message="refused")],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert results == [StepResult(step=s1, ok=False, returncode=-1, stderr="refused")]
    assert proc.waited


async def test_execute_malformed_json_line() -> None:
    s1, s2 = _step("a"), _step("b")
    proc = FakeHelperProcess(
        stdout_lines=["not valid json{"],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == -1
    assert "root helper:" in results[0].stderr
    assert proc.waited


async def test_execute_result_for_wrong_step() -> None:
    s1, s2 = _step("a"), _step("b")
    wrong_result = StepResult(s2, ok=True, returncode=0)
    proc = FakeHelperProcess(
        stdout_lines=[_line("result", result=wire.result_to_dict(wrong_result))],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == -1
    assert "root helper:" in results[0].stderr
    assert proc.waited


async def test_execute_step_start_for_wrong_step() -> None:
    s1, s2 = _step("a"), _step("b")
    proc = FakeHelperProcess(
        stdout_lines=[_line("step-start", step=wire.step_to_dict(s2))],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == -1
    assert "root helper:" in results[0].stderr
    assert proc.waited


async def test_execute_eof_without_done() -> None:
    s1, s2 = _step("a"), _step("b")
    r1 = StepResult(s1, ok=True, returncode=0)
    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
        ],
        returncode=137,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 2
    assert results[0] == r1
    assert results[1].step == s2
    assert not results[1].ok
    assert results[1].returncode == 137
    assert "root helper:" in results[1].stderr
    assert proc.waited


async def test_execute_exit_126_before_output_reports_authorization() -> None:
    s1, s2 = _step("a"), _step("b")
    proc = FakeHelperProcess(stdout_lines=[], returncode=126)
    client = HelperClient("pkexec", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == 126
    assert "authorization" in results[0].stderr.lower()
    assert proc.waited


async def test_execute_exit_127_before_output_reports_authorization() -> None:
    s1 = _step("a")
    proc = FakeHelperProcess(stdout_lines=[], returncode=127)
    client = HelperClient("pkexec", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == 127
    assert "authorization" in results[0].stderr.lower()
    assert proc.waited


async def test_execute_eof_with_zero_exit_uses_minus_one() -> None:
    s1 = _step("a")
    proc = FakeHelperProcess(stdout_lines=[], returncode=0)
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == -1
    assert "root helper:" in results[0].stderr
    assert proc.waited


async def test_execute_done_before_all_steps_completed() -> None:
    s1, s2 = _step("a"), _step("b")
    r1 = StepResult(s1, ok=True, returncode=0)
    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
            _line("done"),
        ],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1, s2])

    assert len(results) == 2
    assert results[0] == r1
    assert results[1].step == s2
    assert not results[1].ok
    assert results[1].returncode == -1
    assert "root helper:" in results[1].stderr
    assert proc.waited


async def test_execute_invalid_result_payload_is_protocol_error() -> None:
    s1 = _step("a")
    proc = FakeHelperProcess(
        stdout_lines=[_line("result", result={"not": "a result"})],
        returncode=0,
    )
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")

    results = await client.execute([s1])

    assert len(results) == 1
    assert results[0].step == s1
    assert not results[0].ok
    assert results[0].returncode == -1
    assert "root helper:" in results[0].stderr
    assert proc.waited


async def test_execute_drains_output_after_normal_stop_before_waiting() -> None:
    """A helper still writing trailing output after a normal stop is drained before wait()."""
    consumed: list[str] = []
    s1 = _step("a")
    r1 = StepResult(s1, ok=False, returncode=1, stderr="failed")

    class TrackingProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            for line in self.stdout_lines:
                consumed.append(line)
                yield line

        async def wait(self) -> int:
            assert len(consumed) == len(self.stdout_lines), "wait() before output drained"
            return await super().wait()

    proc = TrackingProcess(
        [
            _line("step-start", step=wire.step_to_dict(s1)),
            _line("result", result=wire.result_to_dict(r1)),
            _line("done"),
            "trailing",
        ],
        returncode=1,
    )
    results = await HelperClient(
        "sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3"
    ).execute([s1])
    assert results == [r1]
    assert proc.waited
    assert proc.killed == 0


async def test_execute_protocol_error_kills_instead_of_draining() -> None:
    """On a protocol error, stop draining and terminate the helper instead."""
    consumed: list[str] = []

    class TrackingProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            for line in self.stdout_lines:
                consumed.append(line)
                yield line

    proc = TrackingProcess(["not json", _line("done"), "trailing"], returncode=0)
    results = await HelperClient(
        "sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3"
    ).execute([_step("a")])
    assert [r.ok for r in results] == [False]
    assert "protocol error" in results[0].stderr
    assert consumed == ["not json"]
    assert proc.killed == 1
    assert proc.waited


async def test_execute_protocol_error_mid_step_keeps_prior_results_and_kills() -> None:
    """HelperProtocolError after step-start keeps prior results, marks in-flight indeterminate."""
    s0, s1 = _step("a"), _step("b")
    r0 = StepResult(s0, ok=True, returncode=0, stdout="ok\n")

    class FailingStreamProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            yield _line("step-start", step=wire.step_to_dict(s0))
            yield _line("result", result=wire.result_to_dict(r0))
            yield _line("step-start", step=wire.step_to_dict(s1))
            raise HelperProtocolError("helper output line too long")

    proc = FailingStreamProcess(stdout_lines=[], returncode=-15)
    results = await HelperClient(
        "sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3"
    ).execute([s0, s1])

    assert len(results) == 2
    assert results[0] == r0
    assert results[1].step == s1
    assert results[1].ok is False
    assert results[1].returncode == -1
    assert results[1].stderr.startswith(
        "indeterminate: helper connection lost while this step was running; its outcome is unknown"
    )
    assert "helper output line too long" in results[1].stderr
    assert proc.killed == 1
    assert proc.waited


async def test_execute_eof_mid_step_reports_indeterminate() -> None:
    """EOF after step-start marks the in-flight step indeterminate with returncode -1."""
    s0, s1 = _step("a"), _step("b")
    r0 = StepResult(s0, ok=True, returncode=0)
    proc = FakeHelperProcess(
        stdout_lines=[
            _line("step-start", step=wire.step_to_dict(s0)),
            _line("result", result=wire.result_to_dict(r0)),
            _line("step-start", step=wire.step_to_dict(s1)),
        ],
        returncode=137,
    )
    results = await HelperClient(
        "sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3"
    ).execute([s0, s1])

    assert len(results) == 2
    assert results[0] == r0
    assert results[1].step == s1
    assert results[1].ok is False
    assert results[1].returncode == -1
    assert results[1].stderr.startswith(
        "indeterminate: helper connection lost while this step was running; its outcome is unknown"
    )
    assert "137" in results[1].stderr
    assert proc.waited


async def test_execute_cancellation_kills_helper_and_reraises() -> None:
    """Cancelling execute() terminates and reaps the helper before re-raising CancelledError."""
    reading = asyncio.Event()

    class HangingProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            reading.set()
            await asyncio.Event().wait()
            yield ""  # pragma: no cover

    proc = HangingProcess(stdout_lines=[], returncode=-15)
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")
    task = asyncio.create_task(client.execute([_step("a")]))
    await reading.wait()
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert proc.killed == 1
    assert proc.waited


async def test_spawn_subprocess_handles_lines_above_64kib_and_rejects_above_1mib() -> None:
    """Real subprocess reads valid JSON lines >64 KiB (<1 MiB) and rejects lines >1 MiB."""
    # > 64 KiB and < 1 MiB: must succeed intact.
    ok_script = (
        "import json, sys; "
        "sys.stdout.write(json.dumps({'event': 'error', 'message': 'x' * 100_000}) + '\\n'); "
        "sys.stdout.flush()"
    )
    proc = await spawn_subprocess([sys.executable, "-c", ok_script])
    try:
        collected = [line async for line in proc.lines()]
    finally:
        await proc.kill()
        rc = await proc.wait()

    assert rc == 0
    assert len(collected) == 1
    decoded = json.loads(collected[0])
    assert decoded == {"event": "error", "message": "x" * 100_000}

    # > 1 MiB: must raise HelperProtocolError.
    too_big_script = (
        f"import sys; sys.stdout.write('y' * ({wire.MAX_EVENT_LINE_BYTES} + 1024) + '\\n'); "
        "sys.stdout.flush()"
    )
    big_proc = await spawn_subprocess([sys.executable, "-c", too_big_script])
    try:
        with pytest.raises(HelperProtocolError, match="too long"):
            async for _ in big_proc.lines():
                pass
    finally:
        await big_proc.kill()
        await big_proc.wait()


async def test_subprocess_helper_kill_terminates_running_child() -> None:
    """_SubprocessHelper.kill() terminates a running child and sets its returncode."""
    proc = await spawn_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])
    assert isinstance(proc, _SubprocessHelper)
    try:
        await asyncio.wait_for(proc.kill(), timeout=5.0)
        assert proc._proc.returncode is not None
        assert await proc.wait() != 0
    finally:
        await proc.kill()


def test_helper_argv_noninteractive_sudo_never_prompts() -> None:
    argv = helper_argv("sudo", python="/usr/bin/python3", noninteractive=True)
    assert argv[:2] == ["sudo", "-n"]
    # pkexec has no such flag; noninteractive does not change it.
    assert helper_argv("pkexec", python="/usr/bin/python3", noninteractive=True)[1] == (
        "/usr/bin/python3"
    )


async def test_execute_cancellation_with_hanging_stdout_and_wait_bounds_cleanup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancelling execute() completes within timeout and calls kill() even if stdout/wait hang."""
    monkeypatch.setattr(client_mod, "TERMINATE_GRACE_SECONDS", 0.15)
    reading = asyncio.Event()

    class StuckProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            reading.set()
            await asyncio.Event().wait()
            yield ""  # pragma: no cover

        async def wait(self) -> int:
            self.waited = True
            await asyncio.Event().wait()
            return 0  # pragma: no cover

    proc = StuckProcess(stdout_lines=[])
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")
    task = asyncio.create_task(client.execute([_step("a")]))
    await asyncio.wait_for(reading.wait(), timeout=2.0)

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=1.0)

    assert proc.killed == 1
    assert proc.waited


async def test_execute_trailing_drain_timeout_kills_helper_and_returns_results(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If stdout never reaches EOF after done, bounded drain times out and kills the helper."""
    monkeypatch.setattr(client_mod, "TERMINATE_GRACE_SECONDS", 0.15)
    s1 = _step("a")
    r1 = StepResult(s1, ok=True, returncode=0, stdout="ok\n")

    class OpenPipeAfterDoneProcess(FakeHelperProcess):
        async def lines(self) -> AsyncIterator[str]:
            yield _line("step-start", step=wire.step_to_dict(s1))
            yield _line("result", result=wire.result_to_dict(r1))
            yield _line("done")
            await asyncio.Event().wait()

    proc = OpenPipeAfterDoneProcess(stdout_lines=[], returncode=-15)
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")
    results = await asyncio.wait_for(client.execute([s1]), timeout=1.0)

    assert results == [r1]
    assert proc.killed == 1
    assert proc.waited


async def test_execute_eof_mid_step_with_hanging_wait_preserves_indeterminate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hanging wait() after mid-step EOF is bounded, kills the helper, and stays indeterminate."""
    monkeypatch.setattr(client_mod, "TERMINATE_GRACE_SECONDS", 0.15)
    s1 = _step("a")

    class HangingWaitProcess(FakeHelperProcess):
        async def wait(self) -> int:
            self.waited = True
            await asyncio.Event().wait()
            return 0  # pragma: no cover

    proc = HangingWaitProcess(stdout_lines=[_line("step-start", step=wire.step_to_dict(s1))])
    client = HelperClient("sudo", spawn=FakeSpawner(proc), python="/usr/bin/python3")
    results = await asyncio.wait_for(client.execute([s1]), timeout=1.0)

    assert len(results) == 1
    assert results[0].step == s1
    assert results[0].ok is False
    assert results[0].returncode == -1
    assert results[0].stderr.startswith(
        "indeterminate: helper connection lost while this step was running; its outcome is unknown"
    )
    assert proc.killed == 1
    assert proc.waited


async def test_subprocess_helper_kill_escalates_to_sigkill_after_grace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_SubprocessHelper.kill() escalates from SIGTERM to SIGKILL after TERMINATE_GRACE_SECONDS."""
    monkeypatch.setattr(client_mod, "TERMINATE_GRACE_SECONDS", 0.15)
    script = (
        "import signal, time; "
        "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        "print('ready', flush=True); "
        "time.sleep(30)"
    )
    proc = await spawn_subprocess([sys.executable, "-c", script])
    assert isinstance(proc, _SubprocessHelper)
    try:
        lines = proc.lines()
        first = await asyncio.wait_for(anext(lines), timeout=5.0)
        assert first == "ready"
        await asyncio.wait_for(proc.kill(), timeout=1.5)
        assert proc._proc.returncode == -9
    finally:
        await proc.kill()


async def test_subprocess_helper_kill_handles_permission_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Setuid launchers that refuse signals with PermissionError do not crash or hang kill()."""
    monkeypatch.setattr(client_mod, "TERMINATE_GRACE_SECONDS", 0.1)
    proc = await spawn_subprocess([sys.executable, "-c", "import time; time.sleep(30)"])
    assert isinstance(proc, _SubprocessHelper)
    real_kill = proc._proc.kill

    def refuse() -> None:
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(proc._proc, "terminate", refuse)
    monkeypatch.setattr(proc._proc, "kill", refuse)
    try:
        await asyncio.wait_for(proc.kill(), timeout=3.0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            real_kill()
        await proc._proc.wait()


async def test_subprocess_helper_kill_late_output_during_sigterm_no_assertion_error() -> None:
    """Late stdout emitted during a SIGTERM trap does not trigger feed_data after feed_eof."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

    cmd = [
        "sh",
        "-c",
        'trap "echo late; sleep 0.2; echo later; exit 0" TERM; '
        "echo started; while :; do sleep 0.05; done",
    ]
    proc = await spawn_subprocess(cmd)
    try:
        lines = proc.lines()
        first = await asyncio.wait_for(anext(lines), timeout=5.0)
        assert first == "started"
        t0 = loop.time()
        await asyncio.wait_for(proc.kill(), timeout=client_mod.TERMINATE_GRACE_SECONDS + 1.0)
        elapsed = loop.time() - t0
        assert elapsed < client_mod.TERMINATE_GRACE_SECONDS
        assert await proc.wait() == 0
        await asyncio.sleep(0.05)
        assert loop_errors == []
    finally:
        await proc.kill()
        loop.set_exception_handler(prev_handler)


async def test_helper_client_cancel_late_output_no_assertion_error() -> None:
    """Cancelling HelperClient.execute() while the helper prints on SIGTERM raises no loop error."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

    step = _step("ripgrep")
    step_start = _line("step-start", step=wire.step_to_dict(step))
    started = asyncio.Event()

    cmd = [
        "sh",
        "-c",
        f'trap "echo late; sleep 0.2; echo later; exit 0" TERM; '
        f"printf '%s\\n' '{step_start}'; "
        "while :; do sleep 0.05; done",
    ]

    class NotifyingHelper:
        def __init__(self, inner: HelperProcess) -> None:
            self._inner = inner

        async def send(self, data: bytes) -> None:
            await self._inner.send(data)

        async def lines(self) -> AsyncIterator[str]:
            async for line in self._inner.lines():
                started.set()
                yield line

        async def wait(self) -> int:
            return await self._inner.wait()

        async def kill(self) -> None:
            await self._inner.kill()

    async def spawn(_argv: Sequence[str]) -> HelperProcess:
        return NotifyingHelper(await spawn_subprocess(cmd))

    client = HelperClient("sudo", spawn=spawn, python="/usr/bin/python3")
    task = asyncio.create_task(client.execute([step]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5.0)
        t0 = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=client_mod.TERMINATE_GRACE_SECONDS + 1.0)
        assert loop.time() - t0 < client_mod.TERMINATE_GRACE_SECONDS
        await asyncio.sleep(0.05)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(prev_handler)


def test_client_gives_the_helper_time_to_stop_its_own_children() -> None:
    """The helper escalates SIGTERM -> grace -> SIGKILL on its child group; the client must
    wait longer than that before killing the launcher, or the child group is orphaned."""
    from overpkg.core.runner import TERMINATE_GRACE_SECONDS
    from overpkg.helper.client import helper_stop_seconds

    assert helper_stop_seconds() > 2 * TERMINATE_GRACE_SECONDS


async def test_release_install_uses_isolated_helper(tmp_path: Path) -> None:
    assert isinstance(HelperClient(), RootInstaller)
    spawned: list[list[str]] = []
    verified: list[str] = []

    async def spawn(argv: Sequence[str]) -> HelperProcess:
        spawned.append(list(argv))
        # Exercise the install subcommand without sudo, using a local test fixture only.
        return await spawn_script(
            [
                sys.executable,
                "-c",
                "import sys; from overpkg.helper import install; "
                "raise SystemExit(install.run(sys.argv[1:], {}))",
                *argv[6:],
            ]
        )

    client = HelperClient("sudo", noninteractive=True, spawn_script=spawn, verify=verified.append)
    old, new = tmp_path / "tool", tmp_path / "new"
    old.write_text("old")
    old.chmod(0o755)
    new.write_text("new")
    lines: list[str] = []
    sha256 = hashlib.sha256(b"new").hexdigest()
    identity = file_identity(old.stat())
    result = await client.install_files(
        [FileInstall(new, "0" * 64, old, old, identity)], lines.append
    )
    assert result.returncode == 1 and "nothing was installed" in lines[0]
    assert result.stderr == lines[0] and old.read_text() == "old"
    result = await client.install_files(
        [FileInstall(new, sha256, old, old, identity)], lines.append
    )
    assert result.returncode == 0 and old.read_text() == "new"
    assert verified == [sys.executable, sys.executable]
    assert spawned[0][:7] == [
        "sudo",
        "-n",
        sys.executable,
        "-I",
        "-m",
        "overpkg.helper",
        "install-files",
    ]


async def test_release_installs_refuse_untrusted_helper(tmp_path: Path) -> None:
    async def spawn(_argv: Sequence[str]) -> HelperProcess:
        pytest.fail("untrusted helper must not spawn")

    def refuse(_python: str) -> None:
        raise UntrustedHelperError("untrusted test install")

    client = HelperClient("pkexec", spawn_script=spawn, verify=refuse)
    path = tmp_path / "file"
    with pytest.raises(UntrustedHelperError):
        await client.install_deb(path, "0" * 64, lambda _l: None)
    with pytest.raises(UntrustedHelperError):
        await client.install_files(
            [FileInstall(path, "0" * 64, path, path, "1:2:3")], lambda _l: None
        )


async def test_cancelled_authorization_of_an_install_script(tmp_path: Path) -> None:
    async def spawn(_argv: Sequence[str]) -> HelperProcess:
        return await spawn_script(["/bin/sh", "-c", "exit 126"])

    client = HelperClient("pkexec", spawn_script=spawn)
    result = await client.install_deb(tmp_path / "x.deb", "0" * 64, lambda _l: None)
    assert (result.returncode, result.stderr) == (126, "authorization failed or was cancelled")
