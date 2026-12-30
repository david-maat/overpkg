"""Privileged root helper entry point (`python3 -I -m overpkg.helper`).

Run as root via `pkexec` or `sudo` with `python -I` (isolated mode: no user
site-packages, no `PYTHON*` environment variables, and no current working directory on
`sys.path`). Child processes execute under a fixed, clean environment (`HELPER_ENV`)
using built-in adapters only (never entry points or user plugins).

Reads one versioned JSON request from stdin, re-validates every step before executing
anything, executes steps sequentially, and writes JSON-line events to stdout.
The release install subcommands use the same entry point and stream installer output.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import signal
import sys
from collections.abc import Callable, Mapping, Sequence
from typing import Any, BinaryIO, TextIO

from overpkg.core.adapter import Adapter, Runner
from overpkg.core.adapters._steps import OPS
from overpkg.core.adapters.apt import AptAdapter, resolve_target
from overpkg.core.adapters.flatpak import FlatpakAdapter
from overpkg.core.adapters.snap import SnapAdapter
from overpkg.core.models import Scope, Step, StepResult
from overpkg.core.runner import CommandFailed, SubprocessRunner
from overpkg.helper import install, wire

HELPER_ENV: dict[str, str] = {
    "PATH": "/usr/sbin:/usr/bin:/sbin:/bin:/run/current-system/sw/bin:/run/current-system/sw/sbin",
    "LC_ALL": "C.UTF-8",
    "LANG": "C.UTF-8",
    "DEBIAN_FRONTEND": "noninteractive",
    "NO_COLOR": "1",
}
ALLOWED_MANAGERS: frozenset[str] = frozenset({"apt", "snap", "flatpak"})
# Safety floor for every name/version before any adapter sees it: a short run of package
# name characters (apt `+.:~`, flatpak refs and snap channels `/`), never starting with
# "-" or ".", no whitespace or shell metacharacters. Each adapter's own plan() round-trip is
# the authority on what is valid for its manager and operation.
SAFE_ARG_RE: re.Pattern[str] = re.compile(r"[A-Za-z0-9][A-Za-z0-9+._:~/-]{0,254}")


def builtin_adapters() -> dict[str, Adapter]:
    """Return built-in privileged adapters directly; never use registry or entry points."""
    return {
        "apt": AptAdapter(),
        "snap": SnapAdapter(),
        "flatpak": FlatpakAdapter(),
    }


def validate(step: Step, adapters: Mapping[str, Adapter]) -> None:
    """Validate that `step` is safe and matches what the built-in adapter would plan."""
    if step.manager not in ALLOWED_MANAGERS:
        raise ValueError(f"manager {step.manager!r} is not allowed")
    if step.manager not in adapters:
        raise ValueError(f"manager {step.manager!r} is not available")
    if step.needs_root is not True:
        raise ValueError("step must require root")
    if step.scope != Scope.SYSTEM:
        raise ValueError(f"step scope must be {Scope.SYSTEM.value!r}, got {step.scope!r}")
    if step.op not in OPS:
        raise ValueError(f"operation {step.op!r} is not allowed")
    if SAFE_ARG_RE.fullmatch(step.name) is None:
        raise ValueError(f"invalid package name {step.name!r}")
    if step.version is not None and SAFE_ARG_RE.fullmatch(step.version) is None:
        raise ValueError(f"invalid version {step.version!r}")

    adapter = adapters[step.manager]
    try:
        planned = adapter.plan(step.op, step.name, step.version, scope=step.scope)
    except Exception as exc:
        detail = str(exc) or type(exc).__name__
        raise ValueError(f"{step.manager} refused: {detail}") from exc
    if step not in planned:
        raise ValueError(f"{step.manager} refused: step does not match adapter plan")


_CANCEL_SIGNALS: tuple[signal.Signals, ...] = (
    signal.SIGTERM,
    signal.SIGHUP,
    signal.SIGINT,
)


def _try_write(write: Callable[[str], None], line: str) -> None:
    """Write `line` if stdout is still writable, suppressing broken-pipe/OS errors."""
    with contextlib.suppress(BrokenPipeError, OSError):
        write(line)


async def _serve_steps(
    steps: Sequence[Step],
    adapters: Mapping[str, Adapter],
    runner: Runner,
    write: Callable[[str], None],
) -> int:
    """Validate all steps, then execute them in order, streaming JSON-line events."""
    if not steps:
        write(wire.encode_event("error", message="request contains no steps"))
        return 2

    for index, step in enumerate(steps):
        try:
            validate(step, adapters)
            await _resolve_exact(step, adapters[step.manager], runner)
        except (ValueError, CommandFailed) as exc:
            write(wire.encode_event("error", message=f"{_describe_step(index, step)}: {exc}"))
            return 2

    all_ok = True
    for step in steps:
        write(wire.encode_event("step-start", step=wire.step_to_dict(step)))
        try:
            result = await adapters[step.manager].execute(step, runner)
        except Exception as exc:
            result = StepResult(
                step=step,
                ok=False,
                returncode=-1,
                stderr=str(exc) or type(exc).__name__,
            )
        write(wire.encode_event("result", result=wire.result_to_dict(wire.truncate_result(result))))
        if not result.ok:
            all_ok = False
            break

    write(wire.encode_event("done"))
    return 0 if all_ok else 1


async def serve(
    steps: Sequence[Step],
    adapters: Mapping[str, Adapter],
    runner: Runner,
    write: Callable[[str], None],
) -> int:
    """Run `_serve_steps` with SIGTERM/SIGHUP/SIGINT and broken-pipe cancellation handling.

    Installs loop signal handlers so forwarded termination signals cancel the running
    task, allowing `SubprocessRunner.run` to terminate and reap its child's process group
    before the helper emits a cancelled error event (if stdout is writable) and exits
    non-zero. A broken stdout pipe is likewise treated as cancellation.
    """
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    received_signal: signal.Signals | None = None

    def _on_signal(sig: signal.Signals) -> None:
        nonlocal received_signal
        if received_signal is None:
            received_signal = sig
            if task is not None:
                task.cancel()

    installed: list[tuple[signal.Signals, Any]] = []
    for sig in _CANCEL_SIGNALS:
        prev = signal.getsignal(sig)
        try:
            loop.add_signal_handler(sig, _on_signal, sig)
        except (NotImplementedError, RuntimeError, ValueError):
            continue
        installed.append((sig, prev))

    try:
        return await _serve_steps(steps, adapters, runner, write)
    except asyncio.CancelledError:
        if received_signal is not None:
            if task is not None and task.uncancel() > 0:
                raise
            _try_write(write, wire.encode_event("error", message="cancelled"))
            return 128 + int(received_signal)
        raise
    except BrokenPipeError:
        return 128 + int(signal.SIGPIPE)
    finally:
        for sig, prev in installed:
            loop.remove_signal_handler(sig)
            if prev is not None:
                with contextlib.suppress(OSError, RuntimeError, ValueError):
                    signal.signal(sig, prev)


async def _resolve_exact(step: Step, adapter: Adapter, runner: Runner) -> None:
    """Refuse apt steps whose package does not exist under exactly that name.

    apt-get falls back to regex matching and reads a trailing `+`/`-` as install/remove
    when no package has the literal name; `resolve_target` checks with dpkg-query or
    `apt-cache pkgnames` (neither pattern-matches) before anything runs.
    """
    if isinstance(adapter, AptAdapter):
        await resolve_target(step, runner)


def _describe_step(index: int, step: Step) -> str:
    """Name the offending step in a refusal: index, manager, op and target."""
    return f"step {index} ({step.manager} {step.op} {step.name!r})"


def _harden() -> None:
    """Restrict umask and move to `/` before handling untrusted input or running tools."""
    os.umask(0o022)
    os.chdir("/")


def _is_isolated() -> bool:
    """Return True when the interpreter was started with `python -I`."""
    return bool(sys.flags.isolated)


def _default_runner() -> Runner:
    """Build the privileged runner with the fixed helper environment."""
    return SubprocessRunner(allow_root=True, env=HELPER_ENV)


def _read_bounded(stream: BinaryIO, limit: int) -> bytes:
    """Read up to `limit` bytes from `stream`, stopping at EOF or `limit`."""
    chunks: list[bytes] = []
    remaining = limit
    while remaining > 0:
        chunk = stream.read(remaining)
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def main(
    *,
    args: Sequence[str] = (),
    stdin: BinaryIO | None = None,
    stdout: TextIO | None = None,
    geteuid: Callable[[], int] = os.geteuid,
    isolated: Callable[[], bool] = _is_isolated,
    adapters_factory: Callable[[], dict[str, Adapter]] = builtin_adapters,
    runner_factory: Callable[[], Runner] = _default_runner,
) -> int:
    """Run one privileged helper session from stdin to stdout and return an exit code."""
    in_stream: BinaryIO = sys.stdin.buffer if stdin is None else stdin
    out_stream: TextIO = sys.stdout if stdout is None else stdout

    def write(line: str) -> None:
        out_stream.write(line)
        out_stream.flush()

    if geteuid() != 0:
        _try_write(write, wire.encode_event("error", message="must run as root"))
        return 2
    if not isolated():
        _try_write(write, wire.encode_event("error", message="run with python -I"))
        return 2

    _harden()
    if args:
        return install.run(args, HELPER_ENV)

    raw = _read_bounded(in_stream, wire.MAX_REQUEST_BYTES + 1)
    try:
        steps = wire.decode_request(raw)
    except ValueError as exc:
        _try_write(write, wire.encode_event("error", message=str(exc)))
        return 2

    return asyncio.run(serve(steps, adapters_factory(), runner_factory(), write))


if __name__ == "__main__":
    raise SystemExit(main(args=sys.argv[1:]))
