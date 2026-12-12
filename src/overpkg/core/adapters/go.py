"""Go binaries installed via `go install`.

Lists executables in GOBIN (or the first GOPATH entry's `bin` directory) by inspecting
embedded build metadata with `go version -m` (`go env GOBIN GOPATH` locates the bin dir).
Checks for updates against `https://proxy.golang.org/<escaped-module>/@latest`. Installs
and upgrades run `go install <pkg>@<version>` without root; removals unlink the binary
directly because `go` provides no uninstall subcommand.
"""

from __future__ import annotations

import asyncio
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, cast

from overpkg.core import http
from overpkg.core.adapter import Runner, Unsupported, gather_partial
from overpkg.core.adapters import CommandAdapter
from overpkg.core.http import FetchJson, HttpError
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from overpkg.core.semver import is_newer

_GO_ENV_ARGV: tuple[str, ...] = ("go", "env", "GOBIN", "GOPATH")
_PROXY_BASE = "https://proxy.golang.org"
_MAX_CONCURRENCY = 8
_MAX_NAME_LEN = 512

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]*\.[a-z]{2,}(/[A-Za-z0-9._~+-]+)*$")
_VERSION_RE = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?(\+[0-9A-Za-z.-]+)?$")
_MAJOR_VERSION_RE = re.compile(r"^v[0-9]+$")


def validate_name(name: str) -> str:
    """Validate a Go package import path or raise ValueError."""
    if not name or len(name) > _MAX_NAME_LEN or _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"go: invalid package name: {name!r}")
    if any(part in (".", "..") for part in name.split("/")):
        raise ValueError(f"go: invalid package name: {name!r}")
    return name


def validate_version(version: str) -> str:
    """Validate a Go module version or 'latest', or raise ValueError."""
    if version == "latest" or _VERSION_RE.fullmatch(version) is not None:
        return version
    raise ValueError(f"go: invalid version: {version!r}")


def _reinstallable(version: str) -> bool:
    """Return True if `version` is a concrete Go module version `go install` can fetch.

    Rejects `latest`, VCS-modified `+dirty` builds (which `go install` cannot fetch),
    and non-module versions such as `(devel)`; `+incompatible` tags remain valid.
    """
    if version == "latest" or version.endswith("+dirty"):
        return False
    try:
        validate_version(version)
    except ValueError:
        return False
    return True


def binary_name(pkgpath: str) -> str:
    """Return the executable filename produced by `go install` for `pkgpath`."""
    parts = pkgpath.split("/")
    if not pkgpath or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"go: invalid package path: {pkgpath!r}")
    if len(parts) >= 2 and _MAJOR_VERSION_RE.fullmatch(parts[-1]) is not None:
        return parts[-2]
    return parts[-1]


def escape_module_path(path: str) -> str:
    """Escape ASCII uppercase letters in a Go module path for proxy.golang.org."""
    return "".join(f"!{ch.lower()}" if "A" <= ch <= "Z" else ch for ch in path)


def _parse_go_env(stdout: str) -> Path:
    """Parse two-line `go env GOBIN GOPATH` output into the Go binary directory."""
    lines = stdout.splitlines()
    if len(lines) < 2:
        raise ValueError(f"go: expected 2 lines from `go env GOBIN GOPATH`, got {len(lines)}")
    gobin = lines[0].strip()
    if gobin:
        return Path(gobin)
    gopath = lines[1].strip()
    first = next((entry.strip() for entry in gopath.split(os.pathsep) if entry.strip()), "")
    if not first:
        raise ValueError("go: both GOBIN and GOPATH are empty")
    return Path(first) / "bin"


def _parse_version_m(stdout: str) -> tuple[str, str, str]:
    """Parse `go version -m <file>` output into `(package_path, version, module_path)`."""
    lines = stdout.splitlines()
    if not lines or lines[0].startswith("\t") or ": " not in lines[0]:
        raise ValueError("go: malformed `go version -m` header")

    pkg_path: str | None = None
    mod_path: str | None = None
    version: str | None = None

    for line in lines[1:]:
        if not line:
            continue
        if not line.startswith("\t"):
            raise ValueError(f"go: unexpected non-indented line in `go version -m`: {line!r}")
        parts = line[1:].split("\t")
        kind = parts[0]
        if kind == "path":
            if len(parts) != 2 or not parts[1]:
                raise ValueError(f"go: malformed path line in `go version -m`: {line!r}")
            pkg_path = parts[1]
        elif kind == "mod":
            if len(parts) not in (3, 4) or not parts[1] or not parts[2]:
                raise ValueError(f"go: malformed mod line in `go version -m`: {line!r}")
            mod_path = parts[1]
            version = parts[2]

    if pkg_path is None or mod_path is None or version is None:
        raise ValueError("go: missing path or mod line in `go version -m` output")
    return pkg_path, version, mod_path


def _parse_proxy_latest(module: str, data: object) -> str:
    """Extract the `Version` string from a proxy.golang.org `/@latest` JSON object."""
    if not isinstance(data, dict):
        raise ValueError(f"go: expected JSON object from proxy for {module!r}")
    payload = cast(dict[str, object], data)
    version = payload.get("Version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"go: missing or invalid 'Version' from proxy for {module!r}")
    return version


def _list_executables(bin_dir: Path) -> list[Path]:
    """List executable regular files in `bin_dir`, sorted by filename."""
    try:
        entries = list(bin_dir.iterdir())
    except FileNotFoundError:
        return []
    files: list[Path] = []
    for entry in entries:
        try:
            st = entry.stat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and os.access(entry, os.X_OK):
            files.append(entry)
    files.sort(key=lambda p: p.name)
    return files


async def _resolve_bin_dir(runner: Runner) -> Path:
    """Locate the Go binary directory via `go env GOBIN GOPATH`."""
    res = await runner.run(_GO_ENV_ARGV)
    if res.returncode != 0:
        raise CommandFailed(res)
    return _parse_go_env(res.stdout)


async def _built_from(runner: Runner, path: Path, pkgpath: str) -> bool:
    """True if `go version -m` says `path` is the binary of package `pkgpath`.

    Guards remove against deleting a same-named file that another tool put in GOBIN.
    """
    res = await runner.run(("go", "version", "-m", str(path)))
    if res.returncode != 0:
        return False
    try:
        built_pkg, _version, _module = _parse_version_m(res.stdout)
    except ValueError:
        return False
    return built_pkg == pkgpath


def argv_for(step: Step) -> tuple[str, ...]:
    """Build the command argv for a Go install/upgrade step.

    `remove` has no CLI argv (Go has no uninstall subcommand; binaries are unlinked
    directly in `GoAdapter.execute`) and raises `ValueError`.
    """
    if step.manager != "go":
        raise ValueError(f"go: unexpected step manager: {step.manager!r}")
    if step.op == "remove":
        raise ValueError("go: remove has no argv; binaries are removed directly")
    if step.op not in ("install", "upgrade"):
        raise ValueError(f"go: unsupported op: {step.op!r}")
    name = validate_name(step.name)
    if step.version is None:
        raise ValueError(f"go: {step.op} step requires a version")
    version = validate_version(step.version)
    return ("go", "install", f"{name}@{version}")


class GoAdapter(CommandAdapter):
    """Adapter for Go tools installed with `go install`."""

    id: str = "go"
    command: ClassVar[str] = "go"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE | Cap.PIN_VERSION

    def __init__(self, *, fetch_json: FetchJson = http.get_json) -> None:
        self._fetch_json = fetch_json

    async def list_installed(self, runner: Runner) -> list[Installed]:
        bin_dir = await _resolve_bin_dir(runner)
        executables = await asyncio.to_thread(_list_executables, bin_dir)
        if not executables:
            return []

        sem = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def inspect_one(path: Path) -> Installed | None:
            async with sem:
                res = await runner.run(("go", "version", "-m", str(path)))
            if res.returncode != 0:
                return None
            pkg_path, version, mod_path = _parse_version_m(res.stdout)
            return Installed(
                manager=self.id,
                name=pkg_path,
                version=version,
                scope=Scope.USER,
                binaries=(path,),
                explicit=True,
                source=mod_path,
            )

        results = await asyncio.gather(*(inspect_one(path) for path in executables))
        return [pkg for pkg in results if pkg is not None]

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        del runner
        targets = [p for p in pkgs if p.manager == self.id and p.version != "(devel)" and p.source]
        if not targets:
            return []

        sem = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def check_one(pkg: Installed) -> Update | None:
            module = pkg.source
            if not module:
                return None
            url = f"{_PROXY_BASE}/{escape_module_path(module)}/@latest"
            async with sem:
                try:
                    data: object = await self._fetch_json(url)
                except Exception as exc:
                    raise HttpError(f"go: failed to fetch proxy for {module}: {exc}") from exc
            latest = _parse_proxy_latest(module, data)
            if is_newer(latest.removeprefix("v"), pkg.version.removeprefix("v")):
                return Update(package=pkg, latest=latest)
            return None

        return await gather_partial("go", targets, check_one)

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        if op not in ("install", "remove", "upgrade"):
            raise Unsupported(self.id, op)
        validated_name = validate_name(name)
        if op in ("install", "upgrade"):
            resolved_version = validate_version(version) if version is not None else "latest"
            return [
                Step(
                    manager=self.id,
                    op=op,
                    name=validated_name,
                    version=resolved_version,
                    scope=Scope.USER,
                    needs_root=False,
                    reversible=True,
                )
            ]
        resolved_remove_version = validate_version(version) if version is not None else None
        return [
            Step(
                manager=self.id,
                op="remove",
                name=validated_name,
                version=resolved_remove_version,
                scope=Scope.USER,
                needs_root=False,
                # Undoing a go removal depends on the prior copy's version, which inverse() checks.
                reversible=False,
            )
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        if step.manager != self.id:
            raise ValueError(f"go: unexpected step manager: {step.manager!r}")
        if step.op == "remove":
            return await self._execute_remove(step, runner)
        res = await runner.run(argv_for(step), root=step.needs_root)
        return StepResult(
            step=step,
            ok=res.returncode == 0,
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
        )

    async def _execute_remove(self, step: Step, runner: Runner) -> StepResult:
        name = validate_name(step.name)
        if step.version is not None:
            validate_version(step.version)
        bin_name = binary_name(name)
        try:
            bin_dir = await _resolve_bin_dir(runner)
        except CommandFailed as exc:
            return StepResult(
                step=step,
                ok=False,
                returncode=exc.result.returncode,
                stdout=exc.result.stdout,
                stderr=exc.result.stderr,
            )
        target = bin_dir / bin_name
        if "/" in bin_name or bin_name in ("", ".", "..") or target.parent != bin_dir:
            raise ValueError(f"go: refusing to remove path outside bin dir: {target}")
        if not await asyncio.to_thread(target.exists):
            return StepResult(step=step, ok=False, returncode=1, stderr=f"go: {target} not found")
        if not await _built_from(runner, target, name):
            return StepResult(
                step=step,
                ok=False,
                returncode=1,
                stderr=f"go: {target} was not built from {name}; refusing to remove it",
            )
        try:
            await asyncio.to_thread(target.unlink)
        except FileNotFoundError:
            return StepResult(
                step=step,
                ok=False,
                returncode=1,
                stderr=f"go: {target} not found",
            )
        except OSError as exc:
            return StepResult(
                step=step,
                ok=False,
                returncode=1,
                stderr=str(exc),
            )
        return StepResult(
            step=step,
            ok=True,
            returncode=0,
            stdout=f"removed {target}",
        )

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return rollback step(s) for a Go mutation given prior state.

        Restoring a prior binary requires a reinstallable concrete module version
        (excluding `(devel)`, `latest`, and `+dirty` local builds).
        """
        if step.manager != self.id:
            raise ValueError(f"go: unexpected step manager: {step.manager!r}")
        if step.op == "install":
            if before is None:
                return self.plan("remove", step.name, step.version)
            if not _reinstallable(before.version):
                return []
            return self.plan("install", step.name, before.version)
        if step.op in ("remove", "upgrade"):
            if before is None or not _reinstallable(before.version):
                return []
            return self.plan("install", step.name, before.version)
        return []
