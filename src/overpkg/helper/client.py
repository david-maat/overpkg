"""Unprivileged side of the root helper: spawns it with pkexec or sudo and talks JSON lines."""

from __future__ import annotations

import asyncio
import contextlib
import sys
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from pathlib import Path
from typing import Literal, Protocol, cast

from overpkg.core.adapter import CommandResult, FileInstall
from overpkg.core.models import Step, StepResult
from overpkg.core.runner import TERMINATE_GRACE_SECONDS
from overpkg.helper import install, wire
from overpkg.helper.trust import verify_helper_trust

type Launcher = Literal["auto", "pkexec", "sudo"]


class HelperProtocolError(Exception):
    """Raised when the helper output stream violates framing or line-length limits."""


class HelperProcess(Protocol):
    """Minimal process handle for talking to the root helper (fakeable in tests)."""

    async def send(self, data: bytes) -> None: ...
    def lines(self) -> AsyncIterator[str]: ...
    async def wait(self) -> int: ...
    async def kill(self) -> None: ...


type Spawn = Callable[[Sequence[str]], Awaitable[HelperProcess]]

_PKEXEC_AUTH_CODES = frozenset({126, 127})
_DRAIN_CHUNK_BYTES = 65536


async def _drain_stream(stream: asyncio.StreamReader) -> None:
    """Read and discard bytes from `stream` until EOF so the transport can finish cleanly."""
    with contextlib.suppress(OSError):
        while await stream.read(_DRAIN_CHUNK_BYTES):
            pass


def helper_argv(
    launcher: Launcher,
    *,
    python: str = sys.executable,
    isatty: Callable[[], bool] = sys.stdin.isatty,
    noninteractive: bool = False,
) -> list[str]:
    """Build the command line that launches `overpkg.helper` as root.

    `"pkexec"` uses pkexec, `"sudo"` uses sudo, and `"auto"` picks sudo when `isatty()`
    is true and pkexec otherwise. Raises ValueError for an unknown launcher or a
    non-absolute `python` path. `noninteractive` makes sudo fail instead of prompting
    (`sudo -n`), for callers like the TUI that authenticate beforehand with `sudo -v`.
    """
    if not Path(python).is_absolute():
        raise ValueError(f"python path must be absolute: {python!r}")
    prefix = launch_prefix(launcher, isatty=isatty, noninteractive=noninteractive)
    return [*prefix, python, "-I", "-m", "overpkg.helper"]


def launch_prefix(
    launcher: Launcher, *, isatty: Callable[[], bool], noninteractive: bool
) -> list[str]:
    """The sudo or pkexec command that a root command is appended to."""
    if launcher == "auto":
        prog = "sudo" if isatty() else "pkexec"
    elif launcher in ("pkexec", "sudo"):
        prog = launcher
    else:
        raise ValueError(f"unknown launcher: {launcher!r}")
    flags = ["-n"] if noninteractive and prog == "sudo" else []
    return [prog, *flags]


def helper_stop_seconds() -> float:
    """How long to give a signalled helper to stop its own child group before SIGKILL."""
    return TERMINATE_GRACE_SECONDS * 2 + 1.0


class _SubprocessHelper:
    """`HelperProcess` backed by an `asyncio.subprocess.Process`."""

    def __init__(
        self,
        proc: asyncio.subprocess.Process,
        transport: asyncio.SubprocessTransport,
    ) -> None:
        self._proc = proc
        self._transport = transport

    async def send(self, data: bytes) -> None:
        """Write all of `data` to the helper's stdin and close it to signal EOF."""
        assert self._proc.stdin is not None
        try:
            self._proc.stdin.write(data)
            await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            self._proc.stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError, TimeoutError):
                await asyncio.wait_for(
                    self._proc.stdin.wait_closed(), timeout=TERMINATE_GRACE_SECONDS
                )

    async def lines(self) -> AsyncIterator[str]:
        """Yield decoded stdout lines without trailing newlines."""
        assert self._proc.stdout is not None
        while True:
            try:
                raw = await self._proc.stdout.readline()
            except (ValueError, asyncio.LimitOverrunError, asyncio.IncompleteReadError) as exc:
                raise HelperProtocolError("helper output line too long") from exc
            if not raw:
                break
            yield raw.decode(errors="replace").rstrip("\r\n")

    async def wait(self) -> int:
        """Wait for the helper process to exit and return its exit code."""
        return await self._proc.wait()

    async def kill(self) -> None:
        """Best-effort termination: SIGTERM, wait up to grace period, then SIGKILL and wait.

        Signals only the launcher process (not its process group, which is shared with the
        caller so sudo can prompt on the tty). Suppresses PermissionError because setuid
        launchers such as pkexec may refuse signals from an unprivileged caller. Unlike
        sudo, pkexec does not forward signals to the helper, so with pkexec the helper
        notices cancellation only via the broken stdout pipe on its next write.

        Drains stdout until EOF or the cleanup deadline rather than calling `feed_eof()` on
        a live reader, then closes the subprocess transport before abandoning the reader if
        the deadline passes.
        """
        if self._proc.stdin is not None and not self._proc.stdin.is_closing():
            self._proc.stdin.close()

        drain_task: asyncio.Task[None] | None = None
        if self._proc.stdout is not None and not self._proc.stdout.at_eof():
            drain_task = asyncio.create_task(_drain_stream(self._proc.stdout))

        loop = asyncio.get_running_loop()
        grace = TERMINATE_GRACE_SECONDS
        # The helper needs its own full escalation (SIGTERM, grace, SIGKILL, reap) to stop
        # the package command's process group; killing the launcher sooner would orphan it.
        deadline = loop.time() + helper_stop_seconds()
        try:
            if self._proc.returncode is None:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    self._proc.terminate()
                try:
                    await asyncio.wait_for(
                        self._proc.wait(), timeout=max(0.0, deadline - loop.time())
                    )
                except TimeoutError:
                    try:
                        self._proc.kill()
                    except (ProcessLookupError, PermissionError):
                        pass
                    else:
                        with contextlib.suppress(TimeoutError):
                            await asyncio.wait_for(self._proc.wait(), timeout=grace)

            if drain_task is not None and not drain_task.done():
                remaining = max(0.0, deadline - loop.time())
                if self._proc.returncode is not None:
                    remaining = max(remaining, min(0.05, grace))
                try:
                    await asyncio.wait_for(drain_task, timeout=remaining)
                except TimeoutError:
                    self._transport.close()
        finally:
            if drain_task is not None and not drain_task.done():
                self._transport.close()
                drain_task.cancel()
                await asyncio.gather(drain_task, return_exceptions=True)


async def spawn_subprocess(argv: Sequence[str]) -> HelperProcess:
    """Spawn the helper with piped stdin/stdout and inherited stderr so sudo/pkexec can prompt.

    Does not pass `start_new_session=True` because `sudo` needs the controlling terminal
    for interactive password prompts; cleanup therefore signals only the launcher process.
    Uses `loop.subprocess_exec` directly so `_SubprocessHelper.kill()` can close the
    `SubprocessTransport` through its public API if stdout remains open past the grace
    deadline.
    """
    return await _spawn(argv, stdin=asyncio.subprocess.PIPE, stderr=None)


async def _spawn(argv: Sequence[str], *, stdin: int, stderr: int | None) -> HelperProcess:
    if not argv:
        raise ValueError("argv must not be empty")
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.subprocess_exec(
        lambda: asyncio.subprocess.SubprocessStreamProtocol(
            limit=wire.MAX_EVENT_LINE_BYTES, loop=loop
        ),
        argv[0],
        *argv[1:],
        stdin=stdin,
        stdout=asyncio.subprocess.PIPE,
        stderr=stderr,
    )
    proc = asyncio.subprocess.Process(transport, protocol, loop)
    return _SubprocessHelper(proc, transport)


async def spawn_script(argv: Sequence[str]) -> HelperProcess:
    """Like `spawn_subprocess`, but without input and with stderr as part of the output.

    sudo still prompts: it uses the terminal itself, not stdin or stderr.
    """
    return await _spawn(argv, stdin=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.STDOUT)


async def _drain_lines(lines: AsyncIterator[str]) -> None:
    """Consume remaining lines from `lines` until EOF."""
    async for _ in lines:
        pass


async def _kill_and_wait(proc: HelperProcess) -> int:
    """Terminate and reap `proc` with bounded waits, shielding cleanup from cancellation."""

    async def _cleanup() -> int:
        kill_timeout = max(TERMINATE_GRACE_SECONDS * 2.5, TERMINATE_GRACE_SECONDS * 2 + 0.1)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.kill(), timeout=kill_timeout)
        try:
            return await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_SECONDS)
        except TimeoutError:
            return -1

    task = asyncio.create_task(_cleanup())
    cancelled = False
    while True:
        try:
            rc = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return rc


class HelperClient:
    """`RootExecutor` that launches `python -I -m overpkg.helper` as root.

    `launcher` is "pkexec" (GUI), "sudo" (terminal) or "auto" (sudo when stdin is a tty).
    """

    def __init__(
        self,
        launcher: Launcher = "auto",
        *,
        spawn: Spawn = spawn_subprocess,
        spawn_script: Spawn = spawn_script,
        isatty: Callable[[], bool] = sys.stdin.isatty,
        python: str = sys.executable,
        noninteractive: bool = False,
        verify: Callable[[str], None] | None = None,
    ) -> None:
        self.launcher: Launcher = launcher
        self._verify = verify  # None: overpkg.helper.trust.verify_helper_trust
        self.noninteractive = noninteractive
        self._spawn = spawn
        self._spawn_script = spawn_script
        self._isatty = isatty
        self._python = python

    async def execute(self, steps: Sequence[Step]) -> list[StepResult]:
        """Execute `steps` in a single privileged helper session, stopping at first failure."""
        step_list = list(steps)
        if not step_list:
            return []

        # Before any password prompt: refuse if a non-root user could change the code that
        # root is about to import (raises UntrustedHelperError; see overpkg.helper.trust).
        (self._verify or verify_helper_trust)(self._python)
        argv = helper_argv(
            self.launcher,
            python=self._python,
            isatty=self._isatty,
            noninteractive=self.noninteractive,
        )
        proc = await self._spawn(argv)
        results: list[StepResult] = []
        saw_done = False
        in_flight = False
        error_message: str | None = None
        protocol_error: str | None = None
        returncode: int | None = None

        try:
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await proc.send(wire.encode_request(step_list))

            lines = proc.lines()
            drain_timed_out = False
            try:
                async for line in lines:
                    try:
                        event = wire.decode_event(line)
                    except ValueError as exc:
                        protocol_error = str(exc)
                        break

                    kind = event["event"]
                    if kind == "done":
                        saw_done = True
                        break
                    if kind == "error":
                        error_message = cast(str, event["message"])
                        break
                    if len(results) >= len(step_list):
                        protocol_error = f"unexpected {kind} after all steps completed"
                        break

                    expected = step_list[len(results)]
                    if kind == "step-start":
                        try:
                            step = wire.step_from_dict(event["step"])
                        except ValueError as exc:
                            protocol_error = str(exc)
                            break
                        if step != expected:
                            protocol_error = f"unexpected step in step-start: {step.name!r}"
                            break
                        in_flight = True
                    elif kind == "result":
                        try:
                            result = wire.result_from_dict(event["result"])
                        except ValueError as exc:
                            protocol_error = str(exc)
                            break
                        if result.step != expected:
                            protocol_error = f"unexpected step in result: {result.step.name!r}"
                            break
                        in_flight = False
                        results.append(result)
                        if not result.ok:
                            break

                # Keep reading after a normal stop: a helper blocked on a full stdout pipe
                # would otherwise never exit and wait() would hang. On protocol error, stop
                # draining so the finally block kills the helper instead. Bound the drain so
                # a descendant keeping stdout open cannot hang cleanup.
                if protocol_error is None:
                    try:
                        await asyncio.wait_for(_drain_lines(lines), timeout=TERMINATE_GRACE_SECONDS)
                    except TimeoutError:
                        drain_timed_out = True
            except HelperProtocolError as exc:
                protocol_error = str(exc)

            if protocol_error is None and not drain_timed_out:
                with contextlib.suppress(TimeoutError):
                    returncode = await asyncio.wait_for(
                        proc.wait(), timeout=TERMINATE_GRACE_SECONDS
                    )
        finally:
            if returncode is None:
                returncode = await _kill_and_wait(proc)

        if results and not results[-1].ok:
            return results
        if len(results) == len(step_list):
            return results

        next_step = step_list[len(results)]
        detail = _failure_stderr(error_message, protocol_error, saw_done, returncode)
        if in_flight:
            rc = -1
            stderr = (
                "indeterminate: helper connection lost while this step was running; "
                f"its outcome is unknown ({detail})"
            )
        else:
            rc = returncode if returncode != 0 else -1
            stderr = detail
        results.append(StepResult(step=next_step, ok=False, returncode=rc, stderr=stderr))
        return results

    # Downloaded releases (`RootInstaller`). No overpkg code runs as root for these, only the
    # fixed scripts in `overpkg.helper.install`, so the helper's trust check does not apply.

    async def install_deb(
        self, path: Path, sha256: str, on_line: Callable[[str], None]
    ) -> CommandResult:
        return await self._run_script(install.deb_argv(path, sha256), on_line)

    async def install_files(
        self, files: Sequence[FileInstall], on_line: Callable[[str], None]
    ) -> CommandResult:
        return await self._run_script(install.files_argv(files), on_line)

    async def _run_script(
        self, script: Sequence[str], on_line: Callable[[str], None]
    ) -> CommandResult:
        prefix = launch_prefix(
            self.launcher, isatty=self._isatty, noninteractive=self.noninteractive
        )
        proc = await self._spawn_script([*prefix, *script])
        output: list[str] = []
        returncode: int | None = None
        try:
            async for raw in proc.lines():
                line = raw.rpartition("\r")[2]  # dpkg redraws its progress on one line
                output.append(line)
                on_line(line)
            returncode = await proc.wait()
        finally:
            if returncode is None:
                returncode = await _kill_and_wait(proc)
        if returncode in _PKEXEC_AUTH_CODES and not output:
            output.append("authorization failed or was cancelled")
        return CommandResult((*prefix, *script), returncode, "", "\n".join(output))


def _failure_stderr(
    error_message: str | None,
    protocol_error: str | None,
    saw_done: bool,
    returncode: int,
) -> str:
    """Format the stderr message for a synthetic failure result."""
    if error_message is not None:
        return error_message
    if protocol_error is not None:
        return f"root helper: protocol error: {protocol_error}"
    if returncode in _PKEXEC_AUTH_CODES:
        return "root helper: authorization failed or was cancelled"
    if not saw_done:
        if returncode != 0:
            return f"root helper: exited with code {returncode} before finishing"
        return "root helper: unexpected EOF before done"
    return "root helper: finished without running all steps"
