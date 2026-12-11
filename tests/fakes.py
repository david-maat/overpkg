"""Fake adapters and runners. Tests never touch real package managers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from overpkg.core.adapter import AdapterBase, CommandResult, Runner
from overpkg.core.models import Cap, Installed, Scope


@dataclass
class RecordingRunner:
    """Returns canned output per argv and records every call."""

    outputs: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    calls: list[tuple[tuple[str, ...], bool]] = field(default_factory=list)

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        key = tuple(argv)
        self.calls.append((key, root))
        return self.outputs.get(key, CommandResult(key, 0, "", ""))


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


class BrokenAdapter(FakeAdapter):
    async def list_installed(self, runner: Runner) -> list[Installed]:
        raise RuntimeError("parser exploded")


def pkg(name: str, manager: str = "fake", version: str = "1.0") -> Installed:
    return Installed(manager=manager, name=name, version=version, scope=Scope.USER)
