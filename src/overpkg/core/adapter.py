"""The adapter and runner protocols.

Adapters never render UI, ask for confirmation, or call sudo. A `Runner` decides how
a command runs (directly, through the root helper, or recorded for tests).
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from overpkg.core.models import Cap, Installed, Op, Scope, SimResult, Step, StepResult, Update


@dataclass(frozen=True, slots=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult: ...


class RootExecutor(Protocol):
    """Runs steps that need root, in one privileged session (one password prompt).

    Implemented by `overpkg.helper.client.HelperClient` (pkexec or sudo). The helper on
    the other side re-validates every step and runs it with a built-in adapter only.
    Stops at the first failing step and returns results for the steps it ran.
    """

    async def execute(self, steps: Sequence[Step]) -> list[StepResult]: ...


@dataclass(frozen=True, slots=True)
class FileInstall:
    """Put the file `source` in place of `old`, as `target` (usually the same path)."""

    source: Path
    sha256: str
    old: Path
    target: Path
    old_id: str


@runtime_checkable
class RootInstaller(Protocol):
    """Installs downloaded files as root, each call with its own password prompt.

    `sha256` is checked by root on its own copy, so changing the download after it was
    verified has no effect. `on_line` receives the output.
    """

    async def install_deb(
        self, path: Path, sha256: str, on_line: Callable[[str], None]
    ) -> CommandResult: ...
    async def install_files(
        self, files: Sequence[FileInstall], on_line: Callable[[str], None]
    ) -> CommandResult: ...


@runtime_checkable
class Adapter(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def caps(self) -> Cap: ...

    async def available(self) -> bool: ...

    async def list_installed(self, runner: Runner) -> list[Installed]: ...

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]: ...

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Steps for one operation. `scope` picks the installation for managers that have
        more than one (flatpak --user/--system); others ignore it. None means the default."""
        ...

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult: ...

    async def execute(self, step: Step, runner: Runner) -> StepResult: ...

    def inverse(self, step: Step, before: Installed | None) -> list[Step]: ...


class AdapterBase:
    """Convenience base: unsupported operations raise `Unsupported`.

    Subclasses set `id`, `caps` and override what they declare in `caps`.
    """

    id: str
    caps: Cap = Cap.NONE

    async def available(self) -> bool:
        raise NotImplementedError

    async def list_installed(self, runner: Runner) -> list[Installed]:
        raise Unsupported(self.id, "list")

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        raise Unsupported(self.id, "outdated")

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        raise Unsupported(self.id, op)

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult:
        raise Unsupported(self.id, "simulate")

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        raise Unsupported(self.id, step.op)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        return []


class Unsupported(Exception):
    def __init__(self, manager: str, op: str) -> None:
        super().__init__(f"{manager}: {op} is not supported (yet)")
        self.manager = manager
        self.op = op


class PartialFailure(Exception):
    """Raised by an adapter that got some results but not all of them.

    The service keeps `packages`/`updates` and reports each of `errors` as a failure.
    """

    def __init__(
        self,
        errors: Sequence[str],
        *,
        packages: Sequence[Installed] = (),
        updates: Sequence[Update] = (),
    ) -> None:
        super().__init__("; ".join(errors))
        self.errors = tuple(errors)
        self.packages = tuple(packages)
        self.updates = tuple(updates)


async def gather_partial[T](
    label: str, items: Sequence[T], check: Callable[[T], Awaitable[Update | None]]
) -> list[Update]:
    """Run `check` for every item; raise PartialFailure if some fail, keeping the rest."""
    results = await asyncio.gather(*(check(i) for i in items), return_exceptions=True)
    updates: list[Update] = []
    errors: list[str] = []
    for res in results:
        if isinstance(res, BaseException):
            if not isinstance(res, Exception):
                raise res
            errors.append(str(res) or f"{label}: {type(res).__name__}")
        elif res is not None:
            updates.append(res)
    if errors:
        raise PartialFailure(errors, updates=updates)
    return updates
