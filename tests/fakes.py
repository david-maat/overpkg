"""Fake adapters and runners. Tests never touch real package managers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from overpkg.core.adapter import AdapterBase, CommandResult, Runner
from overpkg.core.models import Cap, Installed, Scope, Update


@dataclass
class RecordingRunner:
    """Returns canned output per argv and records every call. Unknown argv raises KeyError."""

    outputs: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    calls: list[tuple[tuple[str, ...], bool]] = field(default_factory=list)

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        key = tuple(argv)
        self.calls.append((key, root))
        if key not in self.outputs:
            raise KeyError(f"RecordingRunner has no output for {key!r}")
        return self.outputs[key]

    def add(
        self, argv: Sequence[str], stdout: str = "", returncode: int = 0, stderr: str = ""
    ) -> None:
        self.outputs[tuple(argv)] = CommandResult(tuple(argv), returncode, stdout, stderr)


class FakeAdapter(AdapterBase):
    caps = Cap.LIST

    def __init__(self, id: str, pkgs: list[Installed], *, available: bool = True) -> None:
        self.id = id  # pyright: ignore[reportAttributeAccessIssue]
        self._pkgs = pkgs
        self._available = available

    async def available(self) -> bool:
        return self._available

    async def list_installed(self, runner: Runner) -> list[Installed]:
        return self._pkgs


class OutdatedFakeAdapter(FakeAdapter):
    caps = Cap.LIST | Cap.OUTDATED

    def __init__(self, id: str, pkgs: list[Installed], latest: dict[str, str]) -> None:
        super().__init__(id, pkgs)
        self.latest = latest
        self.asked: list[str] = []

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        self.asked.extend(p.name for p in pkgs)
        return [Update(p, self.latest[p.name]) for p in pkgs if p.name in self.latest]


class BrokenOutdatedAdapter(OutdatedFakeAdapter):
    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        raise RuntimeError("registry down")


class BrokenAdapter(FakeAdapter):
    async def list_installed(self, runner: Runner) -> list[Installed]:
        raise RuntimeError("parser exploded")


def pkg(name: str, manager: str = "fake", version: str = "1.0") -> Installed:
    return Installed(manager=manager, name=name, version=version, scope=Scope.USER)


FIXTURES = Path(__file__).parent / "fixtures"


def fixture(relpath: str) -> str:
    """Read a recorded command output, e.g. fixture("npm/ls-g.json")."""
    return (FIXTURES / relpath).read_text(encoding="utf-8")
