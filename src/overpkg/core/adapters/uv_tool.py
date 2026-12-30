"""uv tool adapter.

Lists installed tools via `uv tool list --show-paths` and checks updates via
`uv tool list --outdated`.
"""

from __future__ import annotations

import re
import tomllib
from collections.abc import Sequence
from pathlib import Path
from typing import Any, ClassVar, cast

from overpkg.core.adapter import Runner
from overpkg.core.adapters import CommandAdapter, _steps
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}")

_LIST_ARGV: tuple[str, ...] = ("uv", "tool", "list", "--show-paths")
_OUTDATED_ARGV: tuple[str, ...] = ("uv", "tool", "list", "--outdated")

_NO_TOOLS_SENTINEL = "No tools installed"

# Example: `graphifyy v0.9.76 (/home/user/.local/share/uv/tools/graphifyy)`
# Optional annotations such as `[extras: ollama]`, `[required: >=0.6]`, `[CPython 3.13.5]`,
# or `name[extra]` / `(>=0.6)` are allowed before the trailing environment path.
_LIST_HEADER_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?"
    r"\s+v(?P<version>[0-9]\S*)"
    r"(?:\s+(?:\[[^\]]+\]|\([^)]+\)))*"
    r"\s+\((?P<env_path>[^)]+)\)$"
)

# Example: `- graphify (/home/user/.local/bin/graphify)`
_LIST_ENTRY_RE = re.compile(r"^-\s+(?P<entry>\S+)\s+\((?P<path>[^)]+)\)$")

# Example: `graphifyy v0.9.76 [latest: 0.9.129]`
_OUTDATED_HEADER_RE = re.compile(
    r"^(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]+\])?"
    r"\s+v(?P<version>[0-9]\S*)"
    r"(?P<tags>(?:\s+(?:\[[^\]]+\]|\([^)]+\)))*)$"
)

# Example: `- graphify` (or `- graphify (/home/user/.local/bin/graphify)`)
_OUTDATED_ENTRY_RE = re.compile(r"^-\s+(?P<entry>\S+)(?:\s+\([^)]+\))?$")

_LATEST_TAG_RE = re.compile(r"\[latest:\s*v?(?P<latest>[0-9][^\s\]]*)\]")
_PEP503_SEP_RE = re.compile(r"[-_.]+")


def _normalize_name(name: str) -> str:
    """Normalize a Python distribution name per PEP 503."""
    return _PEP503_SEP_RE.sub("-", name).lower()


def _is_warning_line(stripped: str) -> bool:
    return stripped.lower().startswith("warning:")


def _parse_list_output(stdout: str, manager_id: str) -> list[Installed]:
    """Parse `uv tool list --show-paths` stdout into `Installed` records."""
    packages: list[Installed] = []
    current_name: str | None = None
    current_version: str | None = None
    current_binaries: list[Path] = []

    def flush() -> None:
        if current_name is not None and current_version is not None:
            packages.append(
                Installed(
                    manager=manager_id,
                    name=current_name,
                    version=current_version,
                    scope=Scope.USER,
                    binaries=tuple(current_binaries),
                    explicit=True,
                )
            )

    for lineno, raw_line in enumerate(stdout.splitlines(), start=1):
        line = raw_line.strip()
        if not line or _is_warning_line(line):
            continue
        if line == _NO_TOOLS_SENTINEL:
            if packages or current_name is not None:
                raise ValueError(
                    f"uv tool list: unexpected '{_NO_TOOLS_SENTINEL}' "
                    f"after tool entries on line {lineno}"
                )
            continue

        if line.startswith("-"):
            if current_name is None:
                raise ValueError(
                    f"uv tool list: entry point before tool header on line {lineno}: {raw_line!r}"
                )
            entry_match = _LIST_ENTRY_RE.match(line)
            if entry_match is None:
                raise ValueError(
                    f"uv tool list: unparseable entry point on line {lineno}: {raw_line!r}"
                )
            current_binaries.append(Path(entry_match.group("path")))
            continue

        header_match = _LIST_HEADER_RE.match(line)
        if header_match is None:
            raise ValueError(f"uv tool list: unparseable line {lineno}: {raw_line!r}")

        flush()
        current_name = header_match.group("name")
        current_version = header_match.group("version")
        current_binaries = []

    flush()
    return packages


def _parse_outdated_output(stdout: str) -> dict[str, str]:
    """Parse `uv tool list --outdated` stdout into `{normalized_name: latest_version}`."""
    latest_by_name: dict[str, str] = {}
    seen_header = False

    for lineno, raw_line in enumerate(stdout.splitlines(), start=1):
        line = raw_line.strip()
        if not line or _is_warning_line(line):
            continue
        if line == _NO_TOOLS_SENTINEL:
            if seen_header:
                raise ValueError(
                    f"uv tool list --outdated: unexpected '{_NO_TOOLS_SENTINEL}' "
                    f"after tool entries on line {lineno}"
                )
            continue

        if line.startswith("-"):
            if not seen_header:
                raise ValueError(
                    f"uv tool list --outdated: entry point before tool header "
                    f"on line {lineno}: {raw_line!r}"
                )
            if _OUTDATED_ENTRY_RE.match(line) is None:
                raise ValueError(
                    f"uv tool list --outdated: unparseable entry point "
                    f"on line {lineno}: {raw_line!r}"
                )
            continue

        header_match = _OUTDATED_HEADER_RE.match(line)
        if header_match is None:
            raise ValueError(f"uv tool list --outdated: unparseable line {lineno}: {raw_line!r}")

        seen_header = True
        tags = header_match.group("tags")
        latest_match = _LATEST_TAG_RE.search(tags)
        if latest_match is not None:
            latest_by_name[_normalize_name(header_match.group("name"))] = latest_match.group(
                "latest"
            )
        elif "[latest:" in tags:
            raise ValueError(
                f"uv tool list --outdated: unparseable latest tag on line {lineno}: {raw_line!r}"
            )

    return latest_by_name


def _argv(step: Step) -> list[str]:
    """Validate `step` and build the fixed `uv tool` argv template."""
    if step.manager != UvToolAdapter.id:
        raise ValueError(f"{UvToolAdapter.id}: cannot build argv for {step.manager!r}")
    op = _steps.check_op(UvToolAdapter.id, step.op)
    name = _steps.check_name(UvToolAdapter.id, NAME_RE, step.name)
    version = _steps.check_version(UvToolAdapter.id, step.version, VERSION_RE)
    match op:
        case "install":
            spec = f"{name}=={version}" if version is not None else name
            return ["uv", "tool", "install", spec]
        case "upgrade":
            return ["uv", "tool", "upgrade", name]
        case "remove":
            return ["uv", "tool", "uninstall", name]


def receipt(pkg: Installed) -> dict[str, Any]:
    """The [tool] table uv keeps at the root of each tool environment, {} if unreadable."""
    for binary in pkg.binaries:
        try:
            path = binary.resolve().parent.parent / "uv-receipt.toml"
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        return cast(dict[str, Any], data.get("tool", {}))
    return {}


class UvToolAdapter(CommandAdapter):
    """Adapter for tools installed via `uv tool`."""

    id: str = "uv-tool"
    command: ClassVar[str] = "uv"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE

    async def list_installed(self, runner: Runner) -> list[Installed]:
        result = await runner.run(_LIST_ARGV)
        if result.returncode != 0:
            raise CommandFailed(result)
        return _parse_list_output(result.stdout, self.id)

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        mine = [p for p in pkgs if p.manager == self.id]
        if not mine:
            return []

        result = await runner.run(_OUTDATED_ARGV)
        if result.returncode != 0:
            raise CommandFailed(result)

        latest_by_name = _parse_outdated_output(result.stdout)
        updates: list[Update] = []
        for pkg in mine:
            latest = latest_by_name.get(_normalize_name(pkg.name))
            if latest is not None and latest != pkg.version:
                updates.append(Update(package=pkg, latest=latest))
        return updates

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Validate inputs and plan a single user-level `uv tool` mutation."""
        checked_op = _steps.check_op(self.id, op)
        checked_name = _steps.check_name(self.id, NAME_RE, name)
        checked_version = _steps.check_version(self.id, version, VERSION_RE)
        return [
            Step(
                manager=self.id,
                op=checked_op,
                name=checked_name,
                version=checked_version,
                scope=Scope.USER,
                needs_root=False,
            )
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute a single user-level `uv tool` mutation step."""
        if step.manager != self.id:
            raise ValueError(f"{self.id}: cannot execute step for {step.manager!r}")
        if step.needs_root:
            raise ValueError(f"{self.id}: steps never require root")
        return await _steps.run_step(step, _argv(step), runner)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Build rollback steps for a completed `uv tool` step."""
        return _steps.default_inverse(step, before)
