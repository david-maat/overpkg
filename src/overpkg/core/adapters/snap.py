"""Snap adapter.

Lists installed snaps via `snap list` (matching exposed binaries in `/snap/bin`), checks
available refreshes via `snap refresh --list`, and mutates system-wide snaps via
`snap install`, `snap refresh`, and `snap remove` because snapd manages all snaps as
system-scoped packages requiring root privileges.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from overpkg.core.adapter import Runner, Unsupported
from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

_LIST_ARGV: tuple[str, ...] = ("snap", "list")
_REFRESH_LIST_ARGV: tuple[str, ...] = ("snap", "refresh", "--list")

_LIST_HEADER: tuple[str, ...] = ("Name", "Version", "Rev", "Tracking", "Publisher", "Notes")
_REFRESH_HEADER: tuple[str, ...] = ("Name", "Version", "Rev", "Size", "Publisher", "Notes")
_UP_TO_DATE_SENTINEL = "All snaps up to date."

_MAX_NAME_LEN = 40
_NAME_RE = re.compile(r"^[a-z0-9](?:-?[a-z0-9])*$")
_CHANNEL_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*(/[a-z0-9][a-z0-9._-]*){0,2}$")

_IMPLICIT_NOTES: frozenset[str] = frozenset({"base", "core", "snapd", "kernel", "gadget"})
_IMPLICIT_NAME_RE = re.compile(r"^(?:core\d*|bare|snapd)$")


@dataclass(frozen=True, slots=True)
class _SnapRow:
    """One parsed row from `snap list`."""

    name: str
    version: str
    source: str | None
    explicit: bool


def validate_name(name: str) -> str:
    """Validate a snap package name or raise ValueError."""
    if (
        not name
        or len(name) > _MAX_NAME_LEN
        or _NAME_RE.fullmatch(name) is None
        or not any("a" <= ch <= "z" for ch in name)
    ):
        raise ValueError(f"snap: invalid package name: {name!r}")
    return name


def validate_channel(channel: str) -> str:
    """Validate a snap channel specification or raise ValueError."""
    if _CHANNEL_RE.fullmatch(channel) is None:
        raise ValueError(f"snap: invalid channel: {channel!r}")
    return channel


def _is_explicit(name: str, notes: str) -> bool:
    """Return False for system/infrastructure snaps identified by notes or name."""
    if _IMPLICIT_NAME_RE.fullmatch(name) is not None:
        return False
    note_tokens = {token.strip() for token in notes.split(",")}
    return not (note_tokens & _IMPLICIT_NOTES)


def _parse_list(stdout: str) -> list[_SnapRow]:
    """Parse `snap list` stdout into snap rows; empty stdout means no snaps installed."""
    if not stdout.strip():
        return []
    lines = stdout.splitlines()
    header = lines[0]
    if not header.startswith("Name") or tuple(header.split()) != _LIST_HEADER:
        raise ValueError(f"snap: unexpected `snap list` header: {header!r}")

    rows: list[_SnapRow] = []
    for raw_line in lines[1:]:
        if not raw_line.strip():
            continue
        fields = raw_line.split()
        if len(fields) != len(_LIST_HEADER):
            raise ValueError(f"snap: unexpected `snap list` row: {raw_line!r}")
        name, version, _rev, tracking, _publisher, notes = fields
        source = None if tracking == "-" else tracking
        rows.append(
            _SnapRow(
                name=name,
                version=version,
                source=source,
                explicit=_is_explicit(name, notes),
            )
        )
    return rows


def _parse_refresh_list(stdout: str) -> dict[str, str]:
    """Parse `snap refresh --list` stdout into a mapping of snap name to latest version."""
    stripped = stdout.strip()
    if not stripped or stripped == _UP_TO_DATE_SENTINEL:
        return {}
    lines = stdout.splitlines()
    header = lines[0]
    if not header.startswith("Name") or tuple(header.split()) != _REFRESH_HEADER:
        raise ValueError(f"snap: unexpected `snap refresh --list` header: {header!r}")

    updates: dict[str, str] = {}
    for raw_line in lines[1:]:
        if not raw_line.strip():
            continue
        fields = raw_line.split()
        if len(fields) != len(_REFRESH_HEADER):
            raise ValueError(f"snap: unexpected `snap refresh --list` row: {raw_line!r}")
        name, version, _rev, _size, _publisher, _notes = fields
        updates[name] = version
    return updates


def _channel_from_source(source: str | None) -> str | None:
    """Normalize a tracking string into a valid channel, or None if invalid/absent."""
    if source is None:
        return None
    candidate = source.removesuffix("/\u2026").removesuffix("\u2026")
    if _CHANNEL_RE.fullmatch(candidate) is None:
        return None
    return candidate


def _list_bin_entries(bin_dir: Path) -> list[Path]:
    """List sorted entries in `bin_dir`, returning an empty list if it does not exist."""
    try:
        return sorted(bin_dir.iterdir(), key=lambda p: p.name)
    except (FileNotFoundError, NotADirectoryError):
        return []


def _match_binaries(name: str, entries: Sequence[Path]) -> tuple[Path, ...]:
    """Select `/snap/bin/<name>` and `/snap/bin/<name>.<app>` entries for a snap."""
    prefix = f"{name}."
    return tuple(entry for entry in entries if entry.name == name or entry.name.startswith(prefix))


def argv_for(step: Step) -> tuple[str, ...]:
    """Build the validated argv tuple for a snap mutation step."""
    if step.manager != "snap":
        raise ValueError(f"snap: unexpected manager in step: {step.manager!r}")
    if step.scope is not Scope.SYSTEM:
        raise ValueError(f"snap: unsupported scope in step: {step.scope!r}")
    if not step.needs_root:
        raise ValueError("snap: step must have needs_root=True")

    name = validate_name(step.name)
    match step.op:
        case "install":
            # TODO: classic-confinement snaps need --classic; never added automatically,
            # the user must opt in (future plan flag).
            if step.version is not None:
                channel = validate_channel(step.version)
                return ("snap", "install", name, f"--channel={channel}")
            return ("snap", "install", name)
        case "upgrade":
            if step.version is not None:
                raise ValueError(f"snap: upgrade steps carry no version: {step.version!r}")
            return ("snap", "refresh", name)
        case "remove":
            if step.version is not None:
                raise ValueError(f"snap: remove step must not specify version: {step.version!r}")
            return ("snap", "remove", name)
        case _:
            raise ValueError(f"snap: unsupported op in step: {step.op!r}")


class SnapAdapter(CommandAdapter):
    """Package adapter for Snap (`snap`)."""

    id: str = "snap"
    command: ClassVar[str] = "snap"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE

    def __init__(self, *, bin_dir: Path = Path("/snap/bin")) -> None:
        self._bin_dir = bin_dir

    async def list_installed(self, runner: Runner) -> list[Installed]:
        """List installed snaps and resolve their exposed binaries from `bin_dir`."""
        res = await runner.run(_LIST_ARGV)
        if res.returncode != 0:
            raise CommandFailed(res)
        rows = _parse_list(res.stdout)
        if not rows:
            return []
        entries = await asyncio.to_thread(_list_bin_entries, self._bin_dir)
        return [
            Installed(
                manager=self.id,
                name=row.name,
                version=row.version,
                scope=Scope.SYSTEM,
                binaries=_match_binaries(row.name, entries),
                explicit=row.explicit,
                source=row.source,
            )
            for row in rows
        ]

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        """Check for available snap refreshes via `snap refresh --list`."""
        mine = [p for p in pkgs if p.manager == self.id]
        if not mine:
            return []
        res = await runner.run(_REFRESH_LIST_ARGV)
        if res.returncode != 0:
            raise CommandFailed(res)
        available = _parse_refresh_list(res.stdout)
        return [
            Update(package=pkg, latest=available[pkg.name]) for pkg in mine if pkg.name in available
        ]

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Plan one system-scoped root mutation step for snap.

        For `install`, `version` is an optional snap channel (e.g. `latest/stable`).
        For `upgrade` and `remove`, `version` is informational only and ignored; upgrade
        steps always carry `version=None`.
        """
        match op:
            case "install":
                validated_name = validate_name(name)
                channel = validate_channel(version) if version is not None else None
                return [
                    Step(
                        manager=self.id,
                        op="install",
                        name=validated_name,
                        version=channel,
                        scope=Scope.SYSTEM,
                        needs_root=True,
                        reversible=True,
                    )
                ]
            case "remove":
                validated_name = validate_name(name)
                return [
                    Step(
                        manager=self.id,
                        op="remove",
                        name=validated_name,
                        version=None,
                        scope=Scope.SYSTEM,
                        needs_root=True,
                        reversible=True,
                    )
                ]
            case "upgrade":
                validated_name = validate_name(name)
                return [
                    Step(
                        manager=self.id,
                        op="upgrade",
                        name=validated_name,
                        version=None,
                        scope=Scope.SYSTEM,
                        needs_root=True,
                        reversible=False,
                    )
                ]
            case _:
                raise Unsupported(self.id, op)

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute a snap mutation step and return its result without raising on non-zero exit."""
        res = await runner.run(argv_for(step), root=step.needs_root)
        return StepResult(
            step=step,
            ok=res.returncode == 0,
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
        )

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Compute the rollback step(s) for a snap mutation.

        `snap revert <name>` would undo an upgrade, but the Step op contract has only
        install/remove/upgrade, so upgrades are planned with `reversible=False` and
        return `[]` here (snapd itself keeps the previous revision, so `snap revert`
        can be run by hand).
        """
        if step.manager != self.id:
            raise ValueError(f"snap: unexpected manager in step: {step.manager!r}")
        match step.op:
            case "install":
                if before is None:
                    return self.plan("remove", step.name)
                return []
            case "remove":
                if before is None:
                    return []
                return self.plan("install", before.name, _channel_from_source(before.source))
            case "upgrade":
                return []
            case _:
                return []
