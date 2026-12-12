"""Migration fakes whose packages own real executable files, so the smoke test (which runs
the new copy by absolute path) and the PATH checks see what a real install would leave."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from overpkg.core.adapter import Runner
from overpkg.core.models import Installed, Scope, SimResult, Step, StepResult
from tests.fakes import MutableFakeAdapter

# Package name -> command it installs.
COMMANDS = {"ripgrep": "rg", "fd-find": "fd"}


def exe(path: Path) -> Path:
    """Create an executable shell script at `path`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def installed(manager: str, name: str, version: str, bin_dir: Path) -> Installed:
    """An installed package whose command exists in `bin_dir`."""
    binary = exe(bin_dir / COMMANDS.get(name, name))
    return Installed(manager, name, version, Scope.USER, binaries=(binary,))


class BinFakeAdapter(MutableFakeAdapter):
    """MutableFakeAdapter whose installs create the command in `bin_dir` and whose removes
    delete it. `extra` is reported by simulate as extra_changes."""

    def __init__(
        self,
        id: str,
        pkgs: list[Installed],
        log: list[tuple[str, ...]],
        bin_dir: Path,
        *,
        fail: set[tuple[str, str]] | None = None,
        sim_ok: bool = True,
        needs_root: bool = False,
        extra: tuple[str, ...] = (),
    ) -> None:
        super().__init__(id, pkgs, log, fail=fail, sim_ok=sim_ok, needs_root=needs_root)
        self.bin_dir = bin_dir
        self.extra = extra
        self.list_error: str | None = None

    async def list_installed(self, runner: Runner) -> list[Installed]:
        if self.list_error is not None:
            raise RuntimeError(self.list_error)
        return list(self._pkgs)

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult:
        return SimResult(self.sim_ok, "ok" if self.sim_ok else "conflicts", self.extra)

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        self.log.append((self.id, step.op, step.name))
        if (step.op, step.name) in self.fail:
            return StepResult(step, False, 1, stderr="boom")
        self.apply(step)
        return StepResult(step, True, 0)

    def apply(self, step: Step) -> None:
        """The effect of a successful step, without logging it."""
        if step.op == "install":
            self._pkgs.append(installed(self.id, step.name, step.version or "9.9", self.bin_dir))
        elif step.op == "remove":
            for p in [p for p in self._pkgs if p.name == step.name]:
                for b in p.binaries:
                    b.unlink(missing_ok=True)
            self._pkgs[:] = [p for p in self._pkgs if p.name != step.name]
