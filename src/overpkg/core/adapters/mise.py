"""mise adapter.

Lists every installed tool version via `mise ls --installed --json` (not `--global`, which would
hide tools requested by project configs), recording the requesting config file path in
`Installed.source` (or `None` when unconfigured). Checks updates via `mise outdated --json`
(without `--bump`, respecting configured version ranges to match `mise upgrade`), installs and
activates globally via `mise use --global <tool>@<version>`, and upgrades via
`mise upgrade <tool>`. Removals inspect `mise ls --global --json` at execution time so entries
requested by the global config are cleaned up with `mise unuse --global` (and `mise uninstall`
for unconfigured or non-matching versions) without touching project config files.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import stat
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, cast

from overpkg.core.adapter import Runner, Unsupported
from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

_LS_ARGV: tuple[str, ...] = ("mise", "ls", "--installed", "--json")
_LS_GLOBAL_ARGV: tuple[str, ...] = ("mise", "ls", "--global", "--json")
_OUTDATED_ARGV: tuple[str, ...] = ("mise", "outdated", "--json")

_MAX_NAME_LEN = 200
_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*(:[A-Za-z0-9@][A-Za-z0-9._/@+-]*)?$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")


@dataclass(frozen=True, slots=True)
class _LsEntry:
    """One installed tool version parsed from `mise ls --installed --json`."""

    tool: str
    version: str
    install_path: Path | None
    active: bool
    explicit: bool
    source: str | None


@dataclass(frozen=True, slots=True)
class _OutdatedEntry:
    """One outdated tool record parsed from `mise outdated --json`."""

    tool: str
    current: str | None
    latest: str


def validate_name(name: str) -> str:
    """Validate a mise tool name (optional backend prefix) for safe argv construction."""
    if not name or len(name) > _MAX_NAME_LEN or ".." in name or _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"mise: invalid package name: {name!r}")
    return name


def validate_version(version: str) -> str:
    """Validate a mise version or tag (e.g. '22.11.0', 'latest', 'lts')."""
    if (
        not version
        or len(version) > _MAX_NAME_LEN
        or ".." in version
        or _VERSION_RE.fullmatch(version) is None
    ):
        raise ValueError(f"mise: invalid version: {version!r}")
    return version


def _parse_ls_installed(stdout: str) -> list[_LsEntry]:
    """Parse `mise ls --installed --json` output into installed tool records."""
    try:
        raw: object = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"mise: invalid JSON from `mise ls --installed --json`: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError("mise: expected JSON object from `mise ls --installed --json`")

    root = cast(dict[str, object], raw)
    entries: list[_LsEntry] = []
    for tool, raw_versions in root.items():
        if not tool:
            raise ValueError("mise: empty tool name in `mise ls --installed --json` output")
        if not isinstance(raw_versions, list):
            raise ValueError(f"mise: expected list of versions for {tool!r}")
        for raw_item in cast(list[object], raw_versions):
            if not isinstance(raw_item, dict):
                raise ValueError(f"mise: expected version object for {tool!r}")
            item = cast(dict[str, object], raw_item)

            version = item.get("version")
            if not isinstance(version, str) or not version:
                raise ValueError(f"mise: missing or invalid 'version' for {tool!r}")

            installed = item.get("installed", True)
            if not isinstance(installed, bool):
                raise ValueError(f"mise: invalid 'installed' flag for {tool!r}")
            if not installed:
                continue

            active = item.get("active", False)
            if not isinstance(active, bool):
                raise ValueError(f"mise: invalid 'active' flag for {tool!r}")

            raw_path = item.get("install_path")
            if raw_path is None or raw_path == "":
                install_path: Path | None = None
            elif isinstance(raw_path, str):
                install_path = Path(raw_path)
            else:
                raise ValueError(f"mise: invalid 'install_path' for {tool!r}")

            raw_source = item.get("source")
            if raw_source is None:
                source_path: str | None = None
            elif isinstance(raw_source, dict):
                source_obj = cast(dict[str, object], raw_source)
                raw_src_path = source_obj.get("path")
                if raw_src_path is None or raw_src_path == "":
                    source_path = None
                elif isinstance(raw_src_path, str):
                    source_path = raw_src_path
                else:
                    raise ValueError(f"mise: invalid 'source.path' for {tool!r}")
            else:
                raise ValueError(f"mise: invalid 'source' for {tool!r}")

            explicit = raw_source is not None
            entries.append(
                _LsEntry(
                    tool=tool,
                    version=version,
                    install_path=install_path,
                    active=active,
                    explicit=explicit,
                    source=source_path,
                )
            )
    return entries


def _parse_ls_global(stdout: str) -> dict[str, tuple[str, ...]]:
    """Parse `mise ls --global --json` into `{tool: (requested_version, ...)}`."""
    try:
        raw: object = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"mise: invalid JSON from `mise ls --global --json`: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError("mise: expected JSON object from `mise ls --global --json`")

    root = cast(dict[str, object], raw)
    requests: dict[str, tuple[str, ...]] = {}
    for tool, raw_versions in root.items():
        if not tool:
            raise ValueError("mise: empty tool name in `mise ls --global --json` output")
        if not isinstance(raw_versions, list):
            raise ValueError(f"mise: expected list of versions for {tool!r}")
        requested: list[str] = []
        for raw_item in cast(list[object], raw_versions):
            if not isinstance(raw_item, dict):
                raise ValueError(f"mise: expected version object for {tool!r}")
            item = cast(dict[str, object], raw_item)
            req = item.get("requested_version")
            if req is None or req == "":
                continue
            if not isinstance(req, str):
                raise ValueError(f"mise: invalid 'requested_version' for {tool!r}")
            requested.append(req)
        if requested:
            requests[tool] = tuple(requested)
    return requests


def _parse_outdated(stdout: str) -> list[_OutdatedEntry]:
    """Parse `mise outdated --json` output into tool update records."""
    if not stdout.strip():
        return []
    try:
        raw: object = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ValueError(f"mise: invalid JSON from `mise outdated --json`: {exc}") from exc

    if not isinstance(raw, dict):
        raise ValueError("mise: expected JSON object from `mise outdated --json`")

    root = cast(dict[str, object], raw)
    entries: list[_OutdatedEntry] = []
    for tool, raw_info in root.items():
        if not isinstance(raw_info, dict):
            raise ValueError(f"mise: expected object for outdated tool {tool!r}")
        info = cast(dict[str, object], raw_info)

        latest = info.get("latest")
        if not isinstance(latest, str) or not latest.strip():
            raise ValueError(f"mise: missing or invalid 'latest' version for {tool!r}")

        raw_current = info.get("current")
        if raw_current is None or raw_current == "":
            current: str | None = None
        elif isinstance(raw_current, str):
            current = raw_current
        else:
            raise ValueError(f"mise: invalid 'current' version for {tool!r}")

        entries.append(_OutdatedEntry(tool=tool, current=current, latest=latest))
    return entries


def _is_executable_file(path: Path) -> bool:
    """Return True when `path` is a regular file (or symlink to one) with execute permission."""
    try:
        st = path.stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o111) and os.access(path, os.X_OK)


def _read_shim_names(shims_dir: Path) -> set[str]:
    """Return non-directory filenames in `shims_dir`, or an empty set if unreadable."""
    try:
        return {child.name for child in shims_dir.iterdir() if not child.is_dir()}
    except OSError:
        return set()


def _resolve_entry_binaries(
    entry: _LsEntry,
    shims_dir: Path,
    shim_names: set[str],
) -> tuple[Path, ...]:
    """Resolve real executables (first) and matching shims for one active mise entry."""
    if not entry.active:
        return ()

    if entry.install_path is None:
        return (shims_dir / entry.tool,) if entry.tool in shim_names else ()

    bin_dir = entry.install_path / "bin"
    try:
        children = list(bin_dir.iterdir())
    except OSError:
        return (shims_dir / entry.tool,) if entry.tool in shim_names else ()

    exec_names = sorted(child.name for child in children if _is_executable_file(child))
    real_bins = [bin_dir / name for name in exec_names]
    seen = set(real_bins)
    shim_bins = [
        shim_path
        for name in exec_names
        if name in shim_names and (shim_path := shims_dir / name) not in seen
    ]
    return (*real_bins, *shim_bins)


def _resolve_all_binaries(entries: Sequence[_LsEntry], shims_dir: Path) -> list[tuple[Path, ...]]:
    """Resolve real executables and shimmed binaries for active entries in a single thread call."""
    shim_names = _read_shim_names(shims_dir)
    return [_resolve_entry_binaries(entry, shims_dir, shim_names) for entry in entries]


def _match_installed(candidates: Sequence[Installed], current: str | None) -> Installed | None:
    """Match an outdated report to an installed version of the same tool."""
    if not candidates:
        return None
    if current is not None:
        for pkg in candidates:
            if pkg.version == current:
                return pkg
        return None
    active_with_bins = [pkg for pkg in candidates if pkg.binaries]
    if len(active_with_bins) == 1:
        return active_with_bins[0]
    if len(active_with_bins) > 1:
        return None
    explicit = [pkg for pkg in candidates if pkg.explicit]
    if len(explicit) == 1:
        return explicit[0]
    return None


def _same_path(first: Path | str, second: Path | str) -> bool:
    """Compare two paths after tilde expansion and non-strict resolution."""
    return Path(first).expanduser().resolve(strict=False) == Path(second).expanduser().resolve(
        strict=False
    )


def remove_argvs(step: Step, global_requests: Mapping[str, Sequence[str]]) -> list[tuple[str, ...]]:
    """Select the mise argv(s) for a remove step given global config requests.

    `global_requests` maps each tool in the global config to the literal
    `requested_version` strings configured there (from `mise ls --global --json`).
    """
    if step.manager != "mise":
        raise ValueError(f"mise: unexpected step manager: {step.manager!r}")
    if step.op != "remove":
        raise ValueError(f"mise: remove_argvs expects op 'remove', got {step.op!r}")
    tool = validate_name(step.name)
    version = validate_version(step.version) if step.version is not None else None
    requested = global_requests.get(tool, ())

    if version is not None:
        if version in requested:
            return [("mise", "unuse", "--global", f"{tool}@{version}")]
        return [("mise", "uninstall", f"{tool}@{version}")]

    if requested:
        return [
            ("mise", "unuse", "--global", "--no-prune", tool),
            ("mise", "uninstall", "--all", tool),
        ]
    return [("mise", "uninstall", "--all", tool)]


def argv_for(step: Step) -> tuple[str, ...]:
    """Build the validated command argv for a mise install or upgrade step.

    `remove` depends on whether the global config requests the tool (decided at
    run time via `mise ls --global --json` and `remove_argvs`), so it has no
    single static argv and raises `ValueError` here.
    """
    if step.manager != "mise":
        raise ValueError(f"mise: unexpected step manager: {step.manager!r}")
    if step.op == "remove":
        raise ValueError("mise: remove argv depends on global config; use remove_argvs")
    tool = validate_name(step.name)
    version = validate_version(step.version) if step.version is not None else None

    match step.op:
        case "install":
            return ("mise", "use", "--global", f"{tool}@{version or 'latest'}")
        case "upgrade":
            return ("mise", "upgrade", tool)
        case _:
            raise ValueError(f"mise: unsupported step op: {step.op!r}")


class MiseAdapter(CommandAdapter):
    """Package adapter for mise-en-place."""

    id: str = "mise"
    command: ClassVar[str] = "mise"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE | Cap.PIN_VERSION

    def __init__(
        self,
        *,
        data_dir: Path | None = None,
        global_config: Path | None = None,
    ) -> None:
        self._data_dir_override = data_dir
        self._global_config_override = global_config

    def _data_dir(self) -> Path:
        """Resolve mise's data directory lazily from override or environment."""
        if self._data_dir_override is not None:
            return self._data_dir_override.expanduser().absolute()
        mise_data_dir = os.environ.get("MISE_DATA_DIR")
        if mise_data_dir:
            return Path(mise_data_dir).expanduser().absolute()
        xdg_data_home = os.environ.get("XDG_DATA_HOME")
        if xdg_data_home:
            return (Path(xdg_data_home).expanduser() / "mise").absolute()
        return (Path.home() / ".local" / "share" / "mise").absolute()

    def _global_config(self) -> Path:
        """Resolve mise's global config file path lazily from override or environment."""
        if self._global_config_override is not None:
            return self._global_config_override.expanduser().absolute()
        mise_global = os.environ.get("MISE_GLOBAL_CONFIG_FILE")
        if mise_global:
            return Path(mise_global).expanduser().absolute()
        xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
        if xdg_config_home:
            return (Path(xdg_config_home).expanduser() / "mise" / "config.toml").absolute()
        return (Path.home() / ".config" / "mise" / "config.toml").absolute()

    def _is_global_source(self, source: str | None) -> bool:
        """Return True when `source` resolves to mise's global config file."""
        if not source:
            return False
        return _same_path(source, self._global_config())

    async def list_installed(self, runner: Runner) -> list[Installed]:
        """List all installed mise tool versions and binaries (real then shims) for active ones."""
        res = await runner.run(_LS_ARGV)
        if res.returncode != 0:
            raise CommandFailed(res)
        entries = _parse_ls_installed(res.stdout)
        if not entries:
            return []
        shims_dir = self._data_dir() / "shims"
        all_bins = await asyncio.to_thread(_resolve_all_binaries, entries, shims_dir)
        return [
            Installed(
                manager=self.id,
                name=entry.tool,
                version=entry.version,
                scope=Scope.USER,
                binaries=bins,
                explicit=entry.explicit,
                source=entry.source,
            )
            for entry, bins in zip(entries, all_bins, strict=True)
        ]

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        """Check for newer versions within configured ranges via `mise outdated --json`."""
        mine = [pkg for pkg in pkgs if pkg.manager == self.id]
        if not mine:
            return []

        res = await runner.run(_OUTDATED_ARGV)
        if res.returncode != 0:
            raise CommandFailed(res)
        entries = _parse_outdated(res.stdout)
        if not entries:
            return []

        by_tool: dict[str, list[Installed]] = {}
        for pkg in mine:
            by_tool.setdefault(pkg.name, []).append(pkg)

        updates: list[Update] = []
        for entry in entries:
            matched = _match_installed(by_tool.get(entry.tool, ()), entry.current)
            if matched is None or entry.latest == matched.version:
                continue
            updates.append(Update(package=matched, latest=entry.latest))
        return updates

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Plan one mise install, remove, or upgrade step.

        Remove steps are marked `reversible=False` because reversibility depends
        on whether the prior copy came from the global config; `inverse()` is
        authoritative once the prior `Installed` record is known.
        """
        if op not in ("install", "remove", "upgrade"):
            raise Unsupported(self.id, op)
        validated_name = validate_name(name)
        validated_version = validate_version(version) if version is not None else None
        return [
            Step(
                manager=self.id,
                op=op,
                name=validated_name,
                version=validated_version,
                scope=Scope.USER,
                needs_root=False,
                reversible=op != "remove",
            )
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute a planned mise step without raising on non-zero exit."""
        if step.manager != self.id:
            raise ValueError(f"mise: unexpected step manager: {step.manager!r}")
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
        """Inspect global config requests and run the appropriate remove command(s)."""
        validate_name(step.name)
        if step.version is not None:
            validate_version(step.version)

        ls_res = await runner.run(_LS_GLOBAL_ARGV, root=step.needs_root)
        if ls_res.returncode != 0:
            return StepResult(
                step=step,
                ok=False,
                returncode=ls_res.returncode,
                stdout=ls_res.stdout,
                stderr=ls_res.stderr,
            )
        global_requests = _parse_ls_global(ls_res.stdout)
        argvs = remove_argvs(step, global_requests)

        stdouts: list[str] = []
        stderrs: list[str] = []
        last_rc = 0
        for argv in argvs:
            res = await runner.run(argv, root=step.needs_root)
            if res.stdout:
                stdouts.append(res.stdout)
            if res.stderr:
                stderrs.append(res.stderr)
            last_rc = res.returncode
            if res.returncode != 0:
                return StepResult(
                    step=step,
                    ok=False,
                    returncode=last_rc,
                    stdout="".join(stdouts),
                    stderr="".join(stderrs),
                )
        return StepResult(
            step=step,
            ok=True,
            returncode=last_rc,
            stdout="".join(stdouts),
            stderr="".join(stderrs),
        )

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return the rollback step(s) for a mise mutation given prior state.

        Rolling back a removal or upgrade of a globally-configured tool re-pins
        the resolved `before.version` in the global config (not the original
        fuzzy request such as `"22"` or `"latest"`). Tools sourced from a
        project config or without a config source return `[]` so rollback never
        pins a project version into the global config.
        """
        if step.manager != self.id:
            raise ValueError(f"mise: unexpected step manager: {step.manager!r}")
        match step.op:
            case "install":
                if before is None:
                    return self.plan("remove", step.name, step.version or "latest")
                if self._is_global_source(before.source):
                    return self.plan("install", step.name, before.version)
                return []
            case "remove" | "upgrade":
                if before is None or not self._is_global_source(before.source):
                    return []
                return self.plan("install", step.name, before.version)
            case _:
                return []
