"""Flatpak adapter.

Lists applications via `flatpak list --app`, checks updates per scope with
`flatpak remote-ls --updates --app`, and mutates installations via
`flatpak install`/`update`/`uninstall` with `-y --noninteractive`. Only the
standard `user` and `system` installations are managed; custom named
installations are skipped.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from overpkg.core.adapter import PartialFailure, Runner, Unsupported
from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

_MANAGER_ID = "flatpak"
_DEFAULT_REMOTE = "flathub"
_MAX_APP_ID_LEN = 255

_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_-]*){2,}$")
_REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_ARCH_RE = re.compile(r"^[A-Za-z0-9_]+$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9_.-]+$")

_LIST_ARGV: tuple[str, ...] = (
    "flatpak",
    "list",
    "--app",
    "--columns=application,version,branch,arch,origin,installation",
)


def validate_name(name: str) -> str:
    """Validate a Flatpak application ID (reverse-DNS, at least 3 segments, max 255 chars)."""
    if not name or len(name) > _MAX_APP_ID_LEN or _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"flatpak: invalid package name: {name!r}")
    return name


def validate_remote(remote: str) -> str:
    """Validate a Flatpak remote name."""
    if not remote or _REMOTE_RE.fullmatch(remote) is None:
        raise ValueError(f"flatpak: invalid remote name: {remote!r}")
    return remote


def _validate_arch(arch: str) -> str:
    """Validate a Flatpak architecture segment (e.g. `x86_64`, `aarch64`)."""
    if not arch or _ARCH_RE.fullmatch(arch) is None:
        raise ValueError(f"flatpak: invalid arch: {arch!r}")
    return arch


def _validate_branch(branch: str) -> str:
    """Validate a Flatpak branch segment (e.g. `stable`, `beta`, `23.08`)."""
    if not branch or _BRANCH_RE.fullmatch(branch) is None:
        raise ValueError(f"flatpak: invalid branch: {branch!r}")
    return branch


def _split_ref(text: str) -> tuple[str, str | None, str | None]:
    """Parse and validate `<appid>` or `<appid>/<arch>/<branch>`."""
    parts = text.split("/")
    if len(parts) == 1:
        return validate_name(parts[0]), None, None
    if len(parts) == 3:
        return (
            validate_name(parts[0]),
            _validate_arch(parts[1]),
            _validate_branch(parts[2]),
        )
    raise ValueError(f"flatpak: target must be '<appid>' or '<appid>/<arch>/<branch>': {text!r}")


def _format_ref(app_id: str, arch: str | None, branch: str | None) -> str:
    """Format `<appid>/<arch>/<branch>` when both arch and branch are known, else `<appid>`."""
    if arch and branch:
        return f"{app_id}/{arch}/{branch}"
    return app_id


def target_name(pkg: Installed, with_remote: bool = False) -> str:
    """Build a scope-prefixed target string suitable for `FlatpakAdapter.plan`."""
    prefix = pkg.scope.value
    ref = _format_ref(pkg.name, pkg.arch, pkg.branch)
    if with_remote:
        remote = pkg.source or _DEFAULT_REMOTE
        return f"{prefix}:{remote}/{ref}"
    return f"{prefix}:{ref}"


def _parse_scope_prefix(name: str) -> tuple[Scope, str]:
    """Split an optional `user:` or `system:` scope prefix from a plan target."""
    if name.startswith("user:"):
        return Scope.USER, name.removeprefix("user:")
    if name.startswith("system:"):
        return Scope.SYSTEM, name.removeprefix("system:")
    if ":" in name:
        raise ValueError(f"flatpak: invalid scope prefix in target: {name!r}")
    return Scope.USER, name


def _split_install_spec(spec: str) -> tuple[str, str]:
    """Parse and validate `<remote>/<appid>` or `<remote>/<appid>/<arch>/<branch>`."""
    parts = spec.split("/")
    if len(parts) not in (2, 4):
        raise ValueError(
            "flatpak: install target must be '<remote>/<appid>' or "
            f"'<remote>/<appid>/<arch>/<branch>': {spec!r}"
        )
    remote = validate_remote(parts[0])
    ref = "/".join(parts[1:])
    _split_ref(ref)
    return remote, ref


def _scope_flag(scope: Scope) -> str:
    """Return the Flatpak CLI flag corresponding to a Scope."""
    if scope is Scope.USER:
        return "--user"
    if scope is Scope.SYSTEM:
        return "--system"
    raise ValueError(f"flatpak: unsupported scope: {scope!r}")


def _updates_argv(scope: Scope) -> tuple[str, ...]:
    """Build the `flatpak remote-ls --updates` argv for one scope."""
    return (
        "flatpak",
        "remote-ls",
        "--updates",
        "--app",
        _scope_flag(scope),
        "--columns=application,version,branch,arch,origin",
    )


def _parse_list(
    stdout: str,
    *,
    user_exports_bin: Path,
    system_exports_bin: Path,
) -> list[Installed]:
    """Parse `flatpak list --app --columns=application,version,branch,arch,origin,installation`.

    Rows for custom installations (anything other than `user` or `system`) are skipped.
    When the version column is empty, the branch column is stored as the version.
    """
    packages: list[Installed] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 6:
            raise ValueError(
                f"flatpak: expected 6 columns in list output, got {len(parts)}: {line!r}"
            )
        app_id, raw_version, branch, arch, origin, installation = (p.strip() for p in parts)
        validate_name(app_id)
        if not installation:
            raise ValueError(f"flatpak: empty installation column for {app_id!r}: {line!r}")
        if installation == "user":
            scope = Scope.USER
            exports_bin = user_exports_bin
        elif installation == "system":
            scope = Scope.SYSTEM
            exports_bin = system_exports_bin
        else:
            continue
        version = raw_version or branch
        if not version:
            raise ValueError(f"flatpak: missing version and branch for {app_id!r}: {line!r}")
        packages.append(
            Installed(
                manager=_MANAGER_ID,
                name=app_id,
                version=version,
                scope=scope,
                binaries=(exports_bin / app_id,),
                explicit=True,
                source=origin or None,
                arch=arch or None,
                branch=branch or None,
            )
        )
    return packages


def _parse_updates(stdout: str) -> list[tuple[str, str, str, str]]:
    """Parse `flatpak remote-ls --updates --app --columns=application,version,branch,arch,origin`.

    Returns `(app_id, arch, branch, raw_version)` tuples.
    """
    rows: list[tuple[str, str, str, str]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 5:
            raise ValueError(
                f"flatpak: expected 5 columns in remote-ls output, got {len(parts)}: {line!r}"
            )
        app_id, raw_version, branch, arch, origin = (p.strip() for p in parts)
        validate_name(app_id)
        if not branch or not arch or not origin:
            raise ValueError(
                f"flatpak: missing branch, arch, or origin in remote-ls output: {line!r}"
            )
        rows.append((app_id, arch, branch, raw_version))
    return rows


def argv_for(step: Step) -> tuple[str, ...]:
    """Re-validate a Flatpak Step and return its fixed argv tuple."""
    if step.manager != _MANAGER_ID:
        raise ValueError(f"flatpak: unexpected step manager: {step.manager!r}")
    flag = _scope_flag(step.scope)
    expected_root = step.scope is Scope.SYSTEM
    if step.needs_root != expected_root:
        raise ValueError(
            f"flatpak: needs_root={step.needs_root!r} does not match scope {step.scope!r}"
        )
    if step.op == "install":
        remote, ref = _split_install_spec(step.name)
        return ("flatpak", "install", "-y", "--noninteractive", flag, remote, ref)
    if step.op == "upgrade":
        if step.version is not None:
            raise ValueError(f"flatpak: upgrade steps carry no version: {step.version!r}")
        _split_ref(step.name)
        return ("flatpak", "update", "-y", "--noninteractive", flag, step.name)
    if step.op == "remove":
        _split_ref(step.name)
        return ("flatpak", "uninstall", "-y", "--noninteractive", flag, step.name)
    raise ValueError(f"flatpak: unsupported op: {step.op!r}")


def _default_user_data_dir() -> Path:
    env = os.environ.get("XDG_DATA_HOME")
    base = Path(env).expanduser() if env else Path.home() / ".local" / "share"
    return base.absolute()


class FlatpakAdapter(CommandAdapter):
    """Package adapter for Flatpak applications in `user` and `system` installations."""

    id: str = _MANAGER_ID
    command: ClassVar[str] = "flatpak"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE

    def __init__(
        self,
        *,
        user_data_dir: Path | None = None,
        system_dir: Path = Path("/var/lib/flatpak"),
    ) -> None:
        self._user_data_dir_override = user_data_dir
        self._system_dir = system_dir

    def _user_data_dir(self) -> Path:
        if self._user_data_dir_override is not None:
            return self._user_data_dir_override.expanduser().absolute()
        return _default_user_data_dir()

    async def list_installed(self, runner: Runner) -> list[Installed]:
        """List installed Flatpak applications across user and system installations."""
        res = await runner.run(_LIST_ARGV)
        if res.returncode != 0:
            raise CommandFailed(res)
        user_exports_bin = self._user_data_dir() / "flatpak" / "exports" / "bin"
        system_exports_bin = self._system_dir.expanduser().absolute() / "exports" / "bin"
        return _parse_list(
            res.stdout,
            user_exports_bin=user_exports_bin,
            system_exports_bin=system_exports_bin,
        )

    def target_for(self, pkg: Installed) -> str:
        """Return the ref target (`<appid>/<arch>/<branch>` when both are set, else `<appid>`)."""
        return _format_ref(pkg.name, pkg.arch, pkg.branch)

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        """Check available Flatpak updates concurrently for each present scope."""
        by_scope: dict[Scope, dict[tuple[str, str | None, str | None], Installed]] = {}
        for pkg in pkgs:
            if pkg.manager != self.id:
                continue
            by_scope.setdefault(pkg.scope, {})[(pkg.name, pkg.arch, pkg.branch)] = pkg
        if not by_scope:
            return []

        scopes = [s for s in (Scope.USER, Scope.SYSTEM) if s in by_scope]

        async def check_scope(scope: Scope) -> list[Update]:
            res = await runner.run(_updates_argv(scope))
            if res.returncode != 0:
                raise CommandFailed(res)
            rows = _parse_updates(res.stdout)
            installed_map = by_scope[scope]
            scope_updates: list[Update] = []
            seen: set[tuple[str, str, str]] = set()
            for app_id, arch, branch, remote_version in rows:
                key = (app_id, arch, branch)
                if key in seen:
                    continue
                installed = installed_map.get(key)
                if installed is None:
                    continue
                seen.add(key)
                latest = (
                    f"{installed.version} (new build)"
                    if not remote_version or remote_version == installed.version
                    else remote_version
                )
                scope_updates.append(Update(package=installed, latest=latest))
            return scope_updates

        results = await asyncio.gather(
            *(check_scope(scope) for scope in scopes),
            return_exceptions=True,
        )
        updates: list[Update] = []
        errors: list[str] = []
        for scope, res in zip(scopes, results, strict=True):
            if isinstance(res, BaseException):
                if not isinstance(res, Exception):
                    raise res
                errors.append(str(res) or f"flatpak ({scope.value}): {type(res).__name__}")
            else:
                updates.extend(res)
        if errors:
            raise PartialFailure(errors, updates=updates)
        return updates

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Plan one Flatpak install, upgrade, or remove step.

        `version` is informational only and ignored; upgrade steps always carry `version=None`
        because Flatpak updates to the latest build on the selected branch.
        """
        del version
        if op not in ("install", "remove", "upgrade"):
            raise Unsupported(self.id, op)
        prefixed, rest = _parse_scope_prefix(name)
        if scope is not None and name.startswith(("user:", "system:")) and scope is not prefixed:
            raise ValueError(f"flatpak: scope {scope.value!r} conflicts with target {name!r}")
        scope = scope or prefixed
        needs_root = scope is Scope.SYSTEM
        if op == "install":
            if "/" in rest:
                remote, ref = _split_install_spec(rest)
            else:
                remote = _DEFAULT_REMOTE
                ref = validate_name(rest)
            return [
                Step(
                    manager=self.id,
                    op="install",
                    name=f"{remote}/{ref}",
                    version=None,
                    scope=scope,
                    needs_root=needs_root,
                    reversible=True,
                )
            ]
        _split_ref(rest)
        if op == "upgrade":
            return [
                Step(
                    manager=self.id,
                    op="upgrade",
                    name=rest,
                    version=None,
                    scope=scope,
                    needs_root=needs_root,
                    reversible=False,
                )
            ]
        return [
            Step(
                manager=self.id,
                op="remove",
                name=rest,
                version=None,
                scope=scope,
                needs_root=needs_root,
                reversible=True,
            )
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute a single planned Flatpak step via `runner`."""
        res = await runner.run(argv_for(step), root=step.needs_root)
        return StepResult(
            step=step,
            ok=res.returncode == 0,
            returncode=res.returncode,
            stdout=res.stdout,
            stderr=res.stderr,
        )

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return compensating steps to undo `step` given the prior Installed state."""
        if step.manager != self.id:
            raise ValueError(f"flatpak: unexpected step manager: {step.manager!r}")
        if step.op == "install":
            if before is not None:
                return []
            _, ref = _split_install_spec(step.name)
            return self.plan("remove", ref, scope=step.scope)
        if step.op == "remove":
            if before is None:
                return []
            return self.plan("install", target_name(before, with_remote=True))
        return []
