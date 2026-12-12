"""npm -g. Listing via `npm ls -g --json --depth=0`."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar, cast

from overpkg.core.adapter import CommandResult, Runner, Unsupported
from overpkg.core.adapters import CommandAdapter, _steps
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from overpkg.core.semver import is_newer

NAME_RE = re.compile(r"(?:@[A-Za-z0-9][A-Za-z0-9._~-]{0,100}/)?[A-Za-z0-9][A-Za-z0-9._~-]{0,100}")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_-]{0,63}")


def _is_writable(path: Path) -> bool:
    """Return whether the current user has write access to `path`."""
    return os.access(path, os.W_OK)


class NpmSystemPrefix(Unsupported):
    """Raised when npm's global prefix is not writable by the current user."""

    def __init__(self, prefix: Path, op: str = "mutate") -> None:
        msg = (
            f"npm: global prefix {prefix} is not writable by you; "
            "set a user prefix (npm config set prefix ~/.local) to let overpkg "
            "manage npm -g packages"
        )
        Exception.__init__(self, msg)
        self.manager = "npm"
        self.op = op
        self.prefix = prefix


def _argv(step: Step) -> list[str]:
    """Validate `step` and build the fixed `npm` argv template."""
    if step.manager != NpmAdapter.id:
        raise ValueError(f"{NpmAdapter.id}: cannot build argv for {step.manager!r}")
    op = _steps.check_op(NpmAdapter.id, step.op)
    name = _steps.check_name(NpmAdapter.id, NAME_RE, step.name)
    version = _steps.check_version(NpmAdapter.id, step.version, VERSION_RE)
    match op:
        case "install":
            spec = f"{name}@{version}" if version is not None else name
            return ["npm", "install", "-g", spec]
        case "upgrade":
            return ["npm", "install", "-g", f"{name}@latest"]
        case "remove":
            return ["npm", "uninstall", "-g", name]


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
    id: str = "npm"
    command: ClassVar[str] = "npm"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE

    def __init__(
        self,
        *,
        read_text: Callable[[Path], str] = Path.read_text,
        home: Path | None = None,
        writable: Callable[[Path], bool] = _is_writable,
    ) -> None:
        self._read_text = read_text
        self._home = home
        self._writable = writable
        self._prefix: Path | None = None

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
        self._prefix = prefix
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

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Validate inputs and plan a single user-level `npm -g` mutation."""
        checked_op = _steps.check_op(self.id, op)
        checked_name = _steps.check_name(self.id, NAME_RE, name)
        checked_version = _steps.check_version(self.id, version, VERSION_RE)
        if self._prefix is not None and not self._writable(self._prefix):
            raise NpmSystemPrefix(self._prefix, checked_op)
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
        """Verify the global prefix is user-writable, then run the `npm -g` mutation."""
        if step.manager != self.id:
            raise ValueError(f"{self.id}: cannot execute step for {step.manager!r}")
        if step.needs_root:
            raise ValueError(f"{self.id}: steps never require root")
        argv = _argv(step)

        prefix_res = await runner.run(["npm", "prefix", "-g"], root=False)
        if prefix_res.returncode != 0:
            stderr = (
                prefix_res.stderr
                if prefix_res.stderr.strip()
                else f"npm: failed to determine global prefix (exit {prefix_res.returncode})"
            )
            return StepResult(
                step=step,
                ok=False,
                returncode=prefix_res.returncode,
                stdout=prefix_res.stdout,
                stderr=stderr,
            )
        prefix_str = prefix_res.stdout.strip()
        if not prefix_str:
            return StepResult(
                step=step,
                ok=False,
                returncode=-1,
                stdout=prefix_res.stdout,
                stderr="npm: `npm prefix -g` returned empty output",
            )

        prefix = Path(prefix_str)
        self._prefix = prefix
        if not self._writable(prefix):
            return StepResult(
                step=step,
                ok=False,
                returncode=-1,
                stderr=str(NpmSystemPrefix(prefix, step.op)),
            )
        return await _steps.run_step(step, argv, runner)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Build rollback steps for a completed `npm -g` step."""
        return _steps.default_inverse(step, before)
