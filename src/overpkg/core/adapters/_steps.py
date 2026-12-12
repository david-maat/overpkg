"""Shared building blocks for adapter mutations: name checks, step results, inverses.

Every mutating adapter runs fixed argv templates (never a shell) and validates package
names and versions against a strict per-manager pattern before they reach an argv.
"""

from __future__ import annotations

import re

from overpkg.core.adapter import CommandResult, Runner
from overpkg.core.models import Installed, Op, Scope, Step, StepResult

OPS: tuple[Op, ...] = ("install", "remove", "upgrade")

# Conservative default for versions: starts alphanumeric, no spaces or shell/option chars.
# ":" allows Debian epochs (1:2.3-4).
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+~:_-]{0,127}")


def check_name(manager: str, pattern: re.Pattern[str], name: str) -> str:
    """Return `name` if it fully matches `pattern`, else raise ValueError."""
    if not pattern.fullmatch(name):
        raise ValueError(f"{manager}: invalid package name {name!r}")
    return name


def check_version(
    manager: str, version: str | None, pattern: re.Pattern[str] = VERSION_RE
) -> str | None:
    if version is not None and not pattern.fullmatch(version):
        raise ValueError(f"{manager}: invalid version {version!r}")
    return version


def check_op(manager: str, op: str) -> Op:
    if op not in OPS:
        raise ValueError(f"{manager}: unknown operation {op!r}")
    return op  # pyright: ignore[reportReturnType]  # narrowed by the membership test


def step_result(step: Step, result: CommandResult) -> StepResult:
    return StepResult(
        step=step,
        ok=result.returncode == 0,
        returncode=result.returncode,
        stdout=result.stdout,
        stderr=result.stderr,
    )


async def run_step(step: Step, argv: list[str], runner: Runner) -> StepResult:
    """Run one fixed argv for `step` (as root iff the step needs it)."""
    return step_result(step, await runner.run(argv, root=step.needs_root))


def default_inverse(step: Step, before: Installed | None) -> list[Step]:
    """install <-> remove; upgrade -> install of the previous version.

    An upgrade without a known previous version cannot be undone (returns []).
    """
    match step.op:
        case "install":
            return [_like(step, "remove", None)]
        case "remove":
            return [_like(step, "install", before.version if before else step.version)]
        case "upgrade":
            if before is None or not before.version:
                return []
            return [_like(step, "install", before.version)]


def _like(step: Step, op: Op, version: str | None) -> Step:
    return Step(
        manager=step.manager,
        op=op,
        name=step.name,
        version=version,
        scope=step.scope,
        needs_root=step.needs_root,
        reversible=True,
    )


def make_step(
    manager: str, op: Op, name: str, version: str | None, *, scope: Scope, needs_root: bool
) -> Step:
    return Step(manager, op, name, version, scope, needs_root)
