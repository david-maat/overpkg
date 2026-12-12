"""Unit tests for overpkg.core.runner.SubprocessRunner."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import sys
from pathlib import Path

import pytest

from overpkg.core import runner as runner_mod
from overpkg.core.runner import CommandFailed, RootNotAllowed, SubprocessRunner


async def test_collects_stdout_stderr_and_returncode() -> None:
    runner = SubprocessRunner()
    argv = [
        sys.executable,
        "-c",
        "import sys; print('out-1'); print('err-1', file=sys.stderr); sys.exit(7)",
    ]
    res = await runner.run(argv)
    assert res.argv == tuple(argv)
    assert res.returncode == 7
    assert res.stdout == "out-1\n"
    assert res.stderr == "err-1\n"


async def test_check_true_raises_command_failed() -> None:
    runner = SubprocessRunner()
    ok_res = await runner.run([sys.executable, "-c", "print('ok')"], check=True)
    assert ok_res.returncode == 0
    assert ok_res.stdout == "ok\n"

    with pytest.raises(CommandFailed) as exc_info:
        await runner.run(
            [sys.executable, "-c", "import sys; print('nope', file=sys.stderr); sys.exit(3)"],
            check=True,
        )
    assert exc_info.value.result.returncode == 3
    assert "nope" in exc_info.value.result.stderr


async def test_root_true_on_default_runner_raises_and_spawns_nothing(tmp_path) -> None:
    marker = tmp_path / "should_not_exist"
    runner = SubprocessRunner()
    with pytest.raises(RootNotAllowed):
        await runner.run(
            [sys.executable, "-c", f"from pathlib import Path; Path({str(marker)!r}).touch()"],
            root=True,
        )
    assert not marker.exists()


def test_allow_root_rejects_non_root_euid() -> None:
    with pytest.raises(RootNotAllowed):
        SubprocessRunner(allow_root=True, geteuid=lambda: 1000)


async def test_allow_root_constructs_for_euid_zero() -> None:
    runner = SubprocessRunner(allow_root=True, geteuid=lambda: 0)
    assert runner.allow_root is True
    res = await runner.run([sys.executable, "-c", "print('hi')"], root=False)
    assert res.returncode == 0
    assert res.stdout == "hi\n"


async def test_env_override_is_exact() -> None:
    given_env = {"PATH": os.environ["PATH"], "X": "1"}
    runner = SubprocessRunner(env=given_env)
    res = await runner.run(
        [sys.executable, "-c", "import json, os; print(json.dumps(dict(os.environ)))"],
        check=True,
    )
    child_env = json.loads(res.stdout)
    assert "HOME" not in child_env
    assert "LC_ALL" not in child_env
    assert "NO_COLOR" not in child_env
    assert child_env["PATH"] == os.environ["PATH"]
    assert child_env["X"] == "1"
    # Python's PEP 538 C-locale coercion may inject LC_CTYPE when no locale is set.
    assert set(child_env) - {"LC_CTYPE"} == set(given_env)


async def test_on_line_receives_stdout_and_stderr_in_stream_order() -> None:
    seen: list[str] = []
    runner = SubprocessRunner(on_line=seen.append)
    code = (
        "import sys\n"
        "for i in range(3): print(f'out-{i}', flush=True)\n"
        "for i in range(3): print(f'err-{i}', file=sys.stderr, flush=True)\n"
    )
    res = await runner.run([sys.executable, "-c", code], check=True)
    assert res.stdout == "out-0\nout-1\nout-2\n"
    assert res.stderr == "err-0\nerr-1\nerr-2\n"
    assert [line for line in seen if line.startswith("out-")] == ["out-0", "out-1", "out-2"]
    assert [line for line in seen if line.startswith("err-")] == ["err-0", "err-1", "err-2"]
    assert len(seen) == 6


def test_streaming_sets_on_line_and_preserves_other_fields() -> None:
    def fake_euid() -> int:
        return 0

    env = {"PATH": "/usr/bin"}
    base = SubprocessRunner(allow_root=True, env=env, on_line=None, geteuid=fake_euid)
    lines: list[str] = []
    sink = lines.append
    streamed = base.streaming(sink)

    assert streamed.on_line is sink
    assert streamed.allow_root is True
    assert streamed.env == env
    assert streamed.geteuid is fake_euid
    assert base.on_line is None


async def test_streaming_long_line_over_64kib() -> None:
    seen: list[str] = []
    runner = SubprocessRunner(on_line=seen.append)
    res = await runner.run([sys.executable, "-c", "print('x' * 200000)"], check=True)
    expected = "x" * 200000
    assert res.stdout == f"{expected}\n"
    assert "".join(seen) == expected
    assert len(seen) >= 2


@pytest.mark.parametrize("prefix", ["", "a"])
async def test_streaming_multibyte_utf8_no_replacement(prefix: str) -> None:
    seen: list[str] = []
    runner = SubprocessRunner(on_line=seen.append)
    res = await runner.run(
        [sys.executable, "-c", f"print({prefix!r} + 'é' * 100000)"],
        check=True,
    )
    expected = prefix + "é" * 100000
    assert res.stdout == f"{expected}\n"
    assert "\ufffd" not in res.stdout
    assert "".join(seen) == expected
    assert all("\ufffd" not in piece for piece in seen)


async def test_streaming_multiple_lines_crlf_and_eof_without_newline() -> None:
    seen: list[str] = []
    runner = SubprocessRunner(on_line=seen.append)
    code = "import sys; sys.stdout.write('first\\n\\nsecond\\r\\nlast')"
    res = await runner.run([sys.executable, "-c", code], check=True)
    assert res.stdout == "first\n\nsecond\r\nlast"
    assert seen == ["first", "", "second", "last"]


def _assert_process_reaped(pid: int) -> None:
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not Path(f"/proc/{pid}").exists()


async def test_cancel_streaming_kills_and_reaps_child() -> None:
    pid_ready = asyncio.Event()
    captured: list[int] = []

    def on_line(line: str) -> None:
        if not captured:
            captured.append(int(line))
            pid_ready.set()

    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(
        runner.run(
            [
                sys.executable,
                "-c",
                "import time,os,sys; print(os.getpid(), flush=True); time.sleep(30)",
            ]
        )
    )
    await asyncio.wait_for(pid_ready.wait(), timeout=5.0)
    pid = captured[0]

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_process_reaped(pid)


async def test_cancel_non_streaming_kills_and_reaps_child(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    tmp_file = tmp_path / "child.pid.tmp"
    code = (
        "import os, pathlib, time; "
        f"p = pathlib.Path({str(tmp_file)!r}); "
        "p.write_text(str(os.getpid())); "
        f"p.replace({str(pid_file)!r}); "
        "time.sleep(30)"
    )
    runner = SubprocessRunner()
    task = asyncio.create_task(runner.run([sys.executable, "-c", code]))
    deadline = asyncio.get_running_loop().time() + 5.0
    while not pid_file.exists():
        assert asyncio.get_running_loop().time() < deadline, "child did not write pid file"
        await asyncio.sleep(0.01)
    pid = int(pid_file.read_text())

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    _assert_process_reaped(pid)


async def test_on_line_exception_kills_and_reaps_child() -> None:
    captured: list[int] = []

    def failing_sink(line: str) -> None:
        captured.append(int(line))
        raise RuntimeError("sink exploded")

    runner = SubprocessRunner(on_line=failing_sink)
    with pytest.raises(RuntimeError, match="sink exploded"):
        await runner.run(
            [
                sys.executable,
                "-c",
                "import time,os,sys; print(os.getpid(), flush=True); time.sleep(30)",
            ]
        )
    assert len(captured) == 1
    _assert_process_reaped(captured[0])


async def _wait_for_pgid_gone(pgid: int) -> None:
    """Poll briefly until `os.killpg(pgid, 0)` raises ProcessLookupError."""
    async with asyncio.timeout(1.0):
        while True:
            try:
                os.killpg(pgid, 0)
            except ProcessLookupError:
                return
            await asyncio.sleep(0.02)


async def test_cancel_kills_background_descendant_process_group() -> None:
    """Cancelling a child that spawned a background sleep terminates the whole process group."""
    started = asyncio.Event()
    pids: list[tuple[int, int]] = []

    def on_line(line: str) -> None:
        if line.startswith("started "):
            _, sh_pid_s, sleep_pid_s = line.split()
            pids.append((int(sh_pid_s), int(sleep_pid_s)))
            started.set()

    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(runner.run(["sh", "-c", "sleep 30 & echo started $$ $!; wait"]))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    sh_pid, sleep_pid = pids[0]
    pgid = os.getpgid(sh_pid)
    assert pgid == sh_pid
    assert os.getpgid(sleep_pid) == pgid

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3.0)
        elapsed = loop.time() - t0
        assert elapsed < 3.0
        await _wait_for_pgid_gone(pgid)
        with pytest.raises(ProcessLookupError):
            os.kill(sleep_pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(sleep_pid, signal.SIGKILL)


async def test_cancel_escalates_to_sigkill_after_grace_period(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A process group ignoring SIGTERM is SIGKILLed after TERMINATE_GRACE_SECONDS."""
    monkeypatch.setattr(runner_mod, "TERMINATE_GRACE_SECONDS", 0.2)
    started = asyncio.Event()
    pids: list[tuple[int, int]] = []

    def on_line(line: str) -> None:
        if line.startswith("started "):
            _, sh_pid_s, sleep_pid_s = line.split()
            pids.append((int(sh_pid_s), int(sleep_pid_s)))
            started.set()

    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(
        runner.run(["sh", "-c", "trap '' TERM; sleep 30 & echo started $$ $!; wait"])
    )
    await asyncio.wait_for(started.wait(), timeout=5.0)
    sh_pid, sleep_pid = pids[0]
    pgid = os.getpgid(sh_pid)
    assert pgid == sh_pid

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3.0)
        elapsed = loop.time() - t0
        assert 0.15 <= elapsed < 3.0
        await _wait_for_pgid_gone(pgid)
        with pytest.raises(ProcessLookupError):
            os.kill(sleep_pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(sleep_pid, signal.SIGKILL)


async def test_cancel_kills_descendant_holding_stdout_after_leader_exits() -> None:
    """Cancelling when the direct child already exited still kills descendants holding stdout."""
    started = asyncio.Event()
    pids: list[tuple[int, int]] = []

    def on_line(line: str) -> None:
        if line.startswith("started "):
            _, sh_pid_s, sleep_pid_s = line.split()
            pids.append((int(sh_pid_s), int(sleep_pid_s)))
            started.set()

    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(runner.run(["sh", "-c", "sleep 30 & echo started $$ $!"]))
    await asyncio.wait_for(started.wait(), timeout=5.0)
    sh_pid, sleep_pid = pids[0]
    pgid = os.getpgid(sleep_pid)
    assert pgid == sh_pid
    # Give `sh` a moment to exit while `sleep 30` keeps stdout open.
    await asyncio.sleep(0.05)

    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3.0)
        assert loop.time() - t0 < 3.0
        await _wait_for_pgid_gone(pgid)
        with pytest.raises(ProcessLookupError):
            os.kill(sleep_pid, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(sleep_pid, signal.SIGKILL)


async def test_normal_run_reads_all_output_from_background_child() -> None:
    """Non-cancelled runs still drain all output from children and their descendants."""
    seen: list[str] = []
    runner = SubprocessRunner(on_line=seen.append)
    res = await runner.run(
        ["sh", "-c", "(sleep 0.05; echo from-bg) & echo from-fg; wait"],
        check=True,
    )
    assert res.returncode == 0
    assert set(res.stdout.splitlines()) == {"from-fg", "from-bg"}
    assert set(seen) == {"from-fg", "from-bg"}


async def test_cancel_late_output_during_sigterm_no_feed_data_assertion_error() -> None:
    """Late stdout emitted during a SIGTERM trap is drained without feed_data-after-feed_eof."""
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

    started = asyncio.Event()

    def on_line(line: str) -> None:
        if line == "started":
            started.set()

    cmd = [
        "sh",
        "-c",
        'trap "echo late; sleep 0.2; echo later; exit 0" TERM; '
        "echo started; while :; do sleep 0.05; done",
    ]
    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(runner.run(cmd))
    try:
        await asyncio.wait_for(started.wait(), timeout=5.0)
        t0 = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=runner_mod.TERMINATE_GRACE_SECONDS + 1.0)
        elapsed = loop.time() - t0
        assert elapsed < runner_mod.TERMINATE_GRACE_SECONDS
        await asyncio.sleep(0.05)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(prev_handler)


async def test_cancel_closes_transport_when_pipe_outlives_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If an out-of-session process holds stdout past the grace deadline, transport is closed."""
    monkeypatch.setattr(runner_mod, "TERMINATE_GRACE_SECONDS", 0.15)
    loop = asyncio.get_running_loop()
    loop_errors: list[dict[str, object]] = []
    prev_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))

    started = asyncio.Event()
    detached_pids: list[int] = []

    def on_line(line: str) -> None:
        if line.startswith("detached "):
            detached_pids.append(int(line.split()[1]))
            started.set()

    # Spawn a detached grandchild in a new session inheriting stdout so the pipe remains
    # open after the direct child's process group is killed.
    script = (
        "import subprocess, sys, time; "
        "p = subprocess.Popen("
        "[sys.executable, '-c', \"import time; time.sleep(0.25); print('late', flush=True); "
        'time.sleep(30)"], start_new_session=True); '
        "print(f'detached {p.pid}', flush=True); "
        "time.sleep(30)"
    )
    runner = SubprocessRunner(on_line=on_line)
    task = asyncio.create_task(runner.run([sys.executable, "-c", script]))
    try:
        await asyncio.wait_for(started.wait(), timeout=5.0)
        t0 = loop.time()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1.5)
        assert loop.time() - t0 < 1.0
        # Wait past the detached grandchild's delayed print to ensure no loop errors fire.
        await asyncio.sleep(0.3)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(prev_handler)
        for pid in detached_pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
