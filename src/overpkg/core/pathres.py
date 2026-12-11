"""Which copy of a command wins on PATH, and which copies it shadows.

Planned: shell hook for live resolution, opt-in login-shell PATH, shim expansion
for mise/asdf/pyenv by asking the tool.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from overpkg.core.models import Executable, Installed, PathResolution


def search_path(env: Mapping[str, str] | None = None) -> list[str]:
    """PATH entries of the invoking environment, in order, de-duplicated.

    Empty components mean the current directory, as in the shell. An unset PATH falls
    back to `os.defpath`, like execvp does.
    """
    raw = (env if env is not None else os.environ).get("PATH")
    if raw is None:
        raw = os.defpath
    seen: set[str] = set()
    out: list[str] = []
    for entry in raw.split(os.pathsep):
        entry = entry or "."
        if entry not in seen:
            seen.add(entry)
            out.append(entry)
    return out


def _iter_path_dirs(path_entries: Sequence[str]) -> Iterator[Path]:
    """Yield existing PATH directories in order, skipping duplicate targets.

    Relative entries (including "" and ".") resolve against the current directory, which
    is what the shell the CLI was started from would do.
    """
    seen_resolved: set[Path] = set()
    cwd = Path.cwd()
    for raw in path_entries:
        dir_path = Path(raw or ".")
        if not dir_path.is_absolute():
            dir_path = cwd / dir_path
        try:
            resolved = dir_path.resolve(strict=True)
        except OSError:
            continue
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        yield dir_path


def _dir_resolved(p: Path) -> Path:
    """Resolve the directory but not the file itself: /bin/sh -> /usr/bin/sh on merged-/usr."""
    try:
        return p.parent.resolve(strict=False) / p.name
    except OSError:
        return p


@dataclass(frozen=True, slots=True)
class _OwnerIndex:
    """Claims by strength: the exact path, the path with its directory resolved, then the
    fully resolved target. A weaker claim never overrides a stronger one."""

    exact: dict[Path, Installed]
    in_dir: dict[Path, Installed]
    target: dict[Path, Installed]

    def owner(self, path: Path, target: Path) -> Installed | None:
        return (
            self.exact.get(path)
            or self.in_dir.get(_dir_resolved(path))
            or self.exact.get(target)
            or self.in_dir.get(target)
            or self.target.get(target)
        )


def _build_owner_index(packages: Iterable[Installed]) -> _OwnerIndex:
    """Index each package's binaries; the first package to claim a path wins."""
    index = _OwnerIndex({}, {}, {})
    for pkg in packages:
        for binary in pkg.binaries:
            index.exact.setdefault(binary, pkg)
            index.in_dir.setdefault(_dir_resolved(binary), pkg)
            try:
                index.target.setdefault(binary.resolve(strict=False), pkg)
            except OSError:
                continue
    return index


def _make_resolution(
    command: str,
    candidates: Sequence[tuple[Path, Path]],
    owner_index: _OwnerIndex,
) -> PathResolution:
    executables = [
        Executable(
            path=path,
            target=target,
            owner=owner_index.owner(path, target),
        )
        for path, target in candidates
    ]
    return PathResolution(
        command=command,
        winner=executables[0],
        shadowed=tuple(executables[1:]),
    )


def resolve(
    command: str,
    packages: Iterable[Installed],
    path_entries: Sequence[str] | None = None,
) -> PathResolution | None:
    """Resolve one command across PATH, even when only a single copy exists."""
    if (
        not command
        or command in {".", ".."}
        or "\x00" in command
        or os.sep in command
        or (os.altsep is not None and os.altsep in command)
    ):
        return None

    entries = search_path() if path_entries is None else path_entries
    candidates: list[tuple[Path, Path]] = []
    seen_targets: set[Path] = set()

    for dir_path in _iter_path_dirs(entries):
        path = dir_path / command
        try:
            if not path.is_file():
                continue
        except OSError:
            continue
        if not os.access(path, os.X_OK):
            continue
        try:
            target = path.resolve(strict=True)
        except OSError:
            continue
        if target in seen_targets:
            continue
        seen_targets.add(target)
        candidates.append((path, target))

    if not candidates:
        return None

    owner_index = _build_owner_index(packages)
    return _make_resolution(command, candidates, owner_index)


def resolve_all(
    packages: Iterable[Installed],
    path_entries: Sequence[str] | None = None,
) -> list[PathResolution]:
    """Return all commands shadowed on PATH (2+ distinct targets), sorted by command name."""
    entries = search_path() if path_entries is None else path_entries
    by_name: dict[str, list[str]] = {}

    for dir_path in _iter_path_dirs(entries):
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    try:
                        if not entry.is_file(follow_symlinks=True):
                            continue
                    except OSError:
                        continue
                    by_name.setdefault(entry.name, []).append(entry.path)
        except OSError:
            continue

    resolved_by_name: list[tuple[str, list[tuple[Path, Path]]]] = []
    for name in sorted(by_name):
        raw_paths = by_name[name]
        if len(raw_paths) < 2:
            continue
        candidates: list[tuple[Path, Path]] = []
        seen_targets: set[Path] = set()
        for raw_path in raw_paths:
            if not os.access(raw_path, os.X_OK):
                continue
            path = Path(raw_path)
            try:
                target = path.resolve(strict=True)
            except OSError:
                continue
            if target in seen_targets:
                continue
            seen_targets.add(target)
            candidates.append((path, target))
        if len(candidates) >= 2:
            resolved_by_name.append((name, candidates))

    if not resolved_by_name:
        return []

    owner_index = _build_owner_index(packages)
    return [
        _make_resolution(name, candidates, owner_index) for name, candidates in resolved_by_name
    ]
