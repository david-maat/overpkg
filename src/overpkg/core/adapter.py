"""The adapter and runner protocols.

Adapters never render UI, ask for confirmation, or call sudo. A `Runner` decides how
a command runs (directly, through the root helper, or recorded for tests).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import ClassVar, Protocol, runtime_checkable

from overpkg.core.models import Cap, Installed, Op, SimResult, Step, StepResult, Update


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


@runtime_checkable
class Adapter(Protocol):
    @property
    def id(self) -> str: ...

    @property
    def caps(self) -> Cap: ...

    async def available(self) -> bool: ...

    async def list_installed(self, runner: Runner) -> list[Installed]: ...

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]: ...

    def plan(self, op: Op, name: str, version: str | None = None) -> list[Step]: ...

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult: ...

    async def execute(self, step: Step, runner: Runner) -> StepResult: ...

    def inverse(self, step: Step, before: Installed | None) -> list[Step]: ...


class AdapterBase:
    """Convenience base: unsupported operations raise `Unsupported`.

    Subclasses set `id`, `caps` and override what they declare in `caps`.
    """

    id: ClassVar[str]
    caps: ClassVar[Cap] = Cap.NONE

    async def available(self) -> bool:
        raise NotImplementedError

    async def list_installed(self, runner: Runner) -> list[Installed]:
        raise Unsupported(self.id, "list")

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        raise Unsupported(self.id, "outdated")

    def plan(self, op: Op, name: str, version: str | None = None) -> list[Step]:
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
