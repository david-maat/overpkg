"""npm -g. Listing via `npm ls -g --json --depth=0`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

from overpkg.core.adapter import CommandResult, Runner
from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap, Installed, Scope, Update
from overpkg.core.runner import CommandFailed
from overpkg.core.semver import is_newer


def _parse_json_object(result: CommandResult, label: str) -> dict[str, object]:
    try:
        parsed: object = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        if result.returncode != 0:
            raise CommandFailed(result) from exc
        raise ValueError(f"{label} returned invalid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        if result.returncode != 0:
            raise CommandFailed(result)
        raise ValueError(f"{label} returned unexpected JSON root: expected object")
    return cast(dict[str, object], parsed)


def _is_npm_error_object(data: dict[str, object]) -> bool:
    err = data.get("error")
    if not isinstance(err, dict):
        return False
    err_dict = cast(dict[str, object], err)
    return "code" in err_dict and "summary" in err_dict and "latest" not in err_dict


def _unscoped_name(pkg_name: str) -> str:
    if pkg_name.startswith("@") and "/" in pkg_name:
        return pkg_name.split("/", 1)[1]
    return pkg_name


def _extract_binaries(prefix: Path, pkg_name: str, raw_pkg_json: str) -> tuple[Path, ...]:
    try:
        parsed: object = json.loads(raw_pkg_json)
    except json.JSONDecodeError:
        return ()
    if not isinstance(parsed, dict):
        return ()
    pkg_data = cast(dict[str, object], parsed)
    bin_field = pkg_data.get("bin")
    bin_dir = prefix / "bin"
    if isinstance(bin_field, str):
        if not bin_field.strip():
            return ()
        bin_name = _unscoped_name(pkg_name)
        return (bin_dir / bin_name,) if bin_name else ()
    if isinstance(bin_field, dict):
        bin_map = cast(dict[str, object], bin_field)
        names = sorted(
            name
            for name, target in bin_map.items()
            if name and isinstance(target, str) and target.strip()
        )
        return tuple(bin_dir / name for name in names)
    return ()


class NpmAdapter(CommandAdapter):
    id = "npm"
    command = "npm"
    caps = Cap.LIST | Cap.OUTDATED

    def __init__(
        self,
        *,
        read_text: Callable[[Path], str] = Path.read_text,
        home: Path | None = None,
    ) -> None:
        self._read_text = read_text
        self._home = home

    def _scope_for(self, prefix: Path) -> Scope:
        home = self._home if self._home is not None else Path.home()
        return Scope.USER if prefix.is_relative_to(home) else Scope.SYSTEM

    async def _read_binaries(self, prefix: Path, pkg_name: str) -> tuple[Path, ...]:
        pkg_json = prefix / "lib" / "node_modules" / pkg_name / "package.json"
        try:
            raw = await asyncio.to_thread(self._read_text, pkg_json)
        except (OSError, UnicodeDecodeError):
            return ()
        return _extract_binaries(prefix, pkg_name, raw)

    async def list_installed(self, runner: Runner) -> list[Installed]:
        prefix_res = await runner.run(["npm", "prefix", "-g"])
        if prefix_res.returncode != 0:
            raise CommandFailed(prefix_res)
        prefix_str = prefix_res.stdout.strip()
        if not prefix_str:
            raise ValueError("npm prefix -g returned empty output")
        prefix = Path(prefix_str)
        scope = self._scope_for(prefix)

        ls_res = await runner.run(["npm", "ls", "-g", "--json", "--depth=0"])
        data = _parse_json_object(ls_res, "npm ls")
        if ls_res.returncode != 0 and "dependencies" not in data and _is_npm_error_object(data):
            raise CommandFailed(ls_res)

        raw_deps = data.get("dependencies")
        if raw_deps is None:
            return []
        if not isinstance(raw_deps, dict):
            raise ValueError("npm ls 'dependencies' field must be an object")
        deps = cast(dict[str, object], raw_deps)

        entries: list[tuple[str, str, str | None]] = []
        for name, raw_info in deps.items():
            if not isinstance(raw_info, dict):
                continue
            info = cast(dict[str, object], raw_info)
            version = info.get("version")
            if not isinstance(version, str) or not version:
                continue
            resolved = info.get("resolved")
            source = (
                resolved if isinstance(resolved, str) and resolved.startswith("file:") else None
            )
            entries.append((name, version, source))

        binaries_list = await asyncio.gather(
            *(self._read_binaries(prefix, name) for name, _, _ in entries)
        )
        return [
            Installed(
                manager=self.id,
                name=name,
                version=version,
                scope=scope,
                binaries=binaries,
                explicit=True,
                source=source,
            )
            for (name, version, source), binaries in zip(entries, binaries_list, strict=True)
        ]

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        mine = {p.name: p for p in pkgs if p.manager == self.id}
        if not mine:
            return []

        res = await runner.run(["npm", "outdated", "-g", "--json"])
        if res.returncode not in (0, 1):
            raise CommandFailed(res)

        if not res.stdout.strip():
            if res.returncode != 0:
                raise CommandFailed(res)
            return []

        data = _parse_json_object(res, "npm outdated")
        if res.returncode != 0 and len(data) == 1 and _is_npm_error_object(data):
            raise CommandFailed(res)

        updates: list[Update] = []
        for name, raw_info in data.items():
            installed = mine.get(name)
            if installed is None:
                continue
            if not isinstance(raw_info, dict):
                raise ValueError(f"npm outdated entry for {name!r} must be an object")
            info = cast(dict[str, object], raw_info)
            latest = info.get("latest")
            if not isinstance(latest, str) or not latest:
                continue
            current = info.get("current")
            if current is None:
                current = installed.version
            if not isinstance(current, str):
                continue
            try:
                if not is_newer(latest, current):
                    continue  # same version, or npm's "latest" tag is older (e.g. a prerelease)
            except ValueError:
                if latest == current:
                    continue
            updates.append(Update(package=installed, latest=latest))
        return updates
