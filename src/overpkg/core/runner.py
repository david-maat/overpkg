"""Runners execute argv lists. The core never runs as root itself.

The only process that may run root commands is the root helper (`overpkg.helper`),
which constructs a `SubprocessRunner(allow_root=True, env=...)` after checking its euid.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import os
import signal
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace

from overpkg.core.adapter import CommandResult

# Stable, parseable output from every tool we call.
_CLEAN_ENV = {"LC_ALL": "C.UTF-8", "LANG": "C.UTF-8", "NO_COLOR": "1"}

# Read chunk size for streaming mode and threshold for flushing partial lines without a newline.
_STREAM_CHUNK_BYTES = 65536

# Grace period between SIGTERM and SIGKILL when aborting a child process group.
TERMINATE_GRACE_SECONDS: float = 2.0
_PGID_POLL_INTERVAL_SECONDS: float = 0.02

type LineSink = Callable[[str], None]


class CommandFailed(Exception):
    def __init__(self, result: CommandResult) -> None:
        super().__init__(f"{' '.join(result.argv)} exited {result.returncode}: {result.stderr}")
        self.result = result


class RootNotAllowed(PermissionError):
    """A root command was asked of a runner that is not the root helper's."""


@dataclass(frozen=True, slots=True)
class SubprocessRunner:
    """Runs commands directly, never through a shell.

    - `allow_root`: only for the root helper; requires euid 0 at construction. Without it,
      `run(..., root=True)` raises `RootNotAllowed` (root steps go through the helper).
    - `env`: when given, the exact environment of every child (nothing is inherited).
      Otherwise the caller's environment plus a fixed C.UTF-8 locale.
    - `on_line`: called with each line of stdout and stderr (no trailing newline) as it
      arrives; partial lines exceeding 64 KiB are flushed as pieces so arbitrarily long
      lines never fail, and the full output is still collected in the `CommandResult`.
    - Cancellation or any error while collecting output terminates and reaps the child's
      process group (`start_new_session=True`, SIGTERM with a grace period then SIGKILL)
      before re-raising, so neither the child nor its descendants are left running or
      holding output pipes open.
    """

    allow_root: bool = False
    env: Mapping[str, str] | None = None
    on_line: LineSink | None = None
    geteuid: Callable[[], int] = field(default=os.geteuid, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.allow_root and self.geteuid() != 0:
            raise RootNotAllowed("allow_root requires running as root (euid 0)")

    def streaming(self, on_line: LineSink | None) -> SubprocessRunner:
        """The same runner, reporting output lines to `on_line`."""
        return replace(self, on_line=on_line)

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        if root and not self.allow_root:
            raise RootNotAllowed("root steps go through overpkg.helper, not the user runner")
        env = dict(self.env) if self.env is not None else {**os.environ, **_CLEAN_ENV}
        proc, transport = await _spawn_subprocess(argv, env=env)
        assert proc.stdout is not None and proc.stderr is not None
        stdout_task = asyncio.create_task(_collect(proc.stdout, self.on_line))
        stderr_task = asyncio.create_task(_collect(proc.stderr, self.on_line))
        try:
            out, err = await asyncio.gather(stdout_task, stderr_task)
            returncode = await proc.wait()
        except BaseException:
            await _kill_and_reap(proc, transport, stdout_task, stderr_task)
            raise
        result = CommandResult(tuple(argv), returncode, out, err)
        if check and result.returncode != 0:
            raise CommandFailed(result)
        return result


async def _spawn_subprocess(
    argv: Sequence[str],
    *,
    env: dict[str, str],
) -> tuple[asyncio.subprocess.Process, asyncio.SubprocessTransport]:
    """Spawn `argv` in its own session, returning both the Process and its SubprocessTransport.

    Uses `loop.subprocess_exec` directly so cancellation cleanup can close the
    `SubprocessTransport` through its public API if a pipe remains open past the grace
    deadline, without touching private `Process._transport`.
    """
    if not argv:
        raise ValueError("argv must not be empty")
    loop = asyncio.get_running_loop()
    transport, protocol = await loop.subprocess_exec(
        lambda: asyncio.subprocess.SubprocessStreamProtocol(limit=_STREAM_CHUNK_BYTES, loop=loop),
        argv[0],
        *argv[1:],
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        start_new_session=True,
    )
    return asyncio.subprocess.Process(transport, protocol, loop), transport


def _signal_process_group(proc: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    """Send `sig` to `proc`'s process group, falling back to `proc` itself on EPERM."""
    try:
        os.killpg(proc.pid, sig)
    except ProcessLookupError:
        pass
    except PermissionError:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            proc.send_signal(sig)


def _pgid_exists(pgid: int) -> bool:
    """Return True if any signalable process remains in process group `pgid`."""
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    return True


async def _drain_stream(stream: asyncio.StreamReader) -> None:
    """Read and discard bytes from `stream` until EOF so the transport can finish cleanly."""
    with contextlib.suppress(OSError):
        while await stream.read(_STREAM_CHUNK_BYTES):
            pass


async def _terminate_process_group(proc: asyncio.subprocess.Process, *, deadline: float) -> None:
    """SIGTERM `proc`'s process group, wait up to `deadline`, then SIGKILL."""
    loop = asyncio.get_running_loop()

    _signal_process_group(proc, signal.SIGTERM)

    if proc.returncode is None:
        remaining = max(0.0, deadline - loop.time())
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(proc.wait(), timeout=remaining)

    while proc.returncode is not None and _pgid_exists(proc.pid):
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        await asyncio.sleep(min(_PGID_POLL_INTERVAL_SECONDS, remaining))

    if proc.returncode is None or _pgid_exists(proc.pid):
        _signal_process_group(proc, signal.SIGKILL)
        if proc.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(proc.wait(), timeout=TERMINATE_GRACE_SECONDS)


async def _cleanup_process(
    proc: asyncio.subprocess.Process,
    transport: asyncio.SubprocessTransport,
    stdout_task: asyncio.Task[str],
    stderr_task: asyncio.Task[str],
) -> None:
    """Stop collectors, drain pipes while terminating the process group, and close on timeout."""
    for task in (stdout_task, stderr_task):
        if not task.done():
            task.cancel()
    await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)

    drain_tasks: list[asyncio.Task[None]] = []
    for stream in (proc.stdout, proc.stderr):
        if stream is not None and not stream.at_eof():
            drain_tasks.append(asyncio.create_task(_drain_stream(stream)))

    loop = asyncio.get_running_loop()
    grace = TERMINATE_GRACE_SECONDS
    deadline = loop.time() + grace
    try:
        await _terminate_process_group(proc, deadline=deadline)
        if drain_tasks:
            remaining = max(0.0, deadline - loop.time())
            if proc.returncode is not None:
                remaining = max(remaining, min(0.05, grace))
            try:
                await asyncio.wait_for(
                    asyncio.gather(*drain_tasks, return_exceptions=True),
                    timeout=remaining,
                )
            except TimeoutError:
                transport.close()
    finally:
        pending = [task for task in drain_tasks if not task.done()]
        if pending:
            transport.close()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)


async def _kill_and_reap(
    proc: asyncio.subprocess.Process,
    transport: asyncio.SubprocessTransport,
    stdout_task: asyncio.Task[str],
    stderr_task: asyncio.Task[str],
) -> None:
    """Terminate and reap `proc`'s process group, surviving repeated cancellations."""
    cleanup_task = asyncio.create_task(_cleanup_process(proc, transport, stdout_task, stderr_task))
    while not cleanup_task.done():
        with contextlib.suppress(asyncio.CancelledError):
            await asyncio.shield(cleanup_task)


async def _collect(stream: asyncio.StreamReader, on_line: LineSink | None) -> str:
    """Read a stream to EOF, reporting each decoded line to `on_line` if set.

    Reads in fixed-size chunks instead of `readline()` so arbitrarily long lines cannot
    exceed `StreamReader`'s internal buffer limit; partial lines over 64 KiB are flushed.
    """
    if on_line is None:
        return (await stream.read()).decode(errors="replace")
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    collected: list[str] = []
    pending = b""
    while chunk := await stream.read(_STREAM_CHUNK_BYTES):
        pending += chunk
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line_bytes in lines:
            text = decoder.decode(line_bytes + b"\n")
            collected.append(text)
            on_line(text.rstrip("\r\n"))
        if len(pending) > _STREAM_CHUNK_BYTES:
            text = decoder.decode(pending)
            pending = b""
            if text:
                collected.append(text)
                on_line(text.rstrip("\r\n"))
    tail = decoder.decode(pending, final=True)
    if tail:
        collected.append(tail)
        on_line(tail.rstrip("\r\n"))
    return "".join(collected)
