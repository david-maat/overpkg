"""pipx adapter. Lists venvs via `pipx list --json` and checks updates against PyPI."""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.parse
from collections.abc import Sequence
from pathlib import Path
from typing import TypeIs, cast

from overpkg.core import http
from overpkg.core.adapter import PartialFailure, Runner, gather_partial
from overpkg.core.adapters import CommandAdapter, _steps
from overpkg.core.http import FetchJson
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

_PYPI_URL = "https://pypi.org/pypi/{name}/json"
_CONCURRENCY = 8

_VCS_SPEC_RE = re.compile(r"(?:^|@\s*)(?:git|hg|svn|bzr)\+", re.IGNORECASE)

NAME_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?")
VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+!_-]{0,63}")


def _argv(step: Step) -> list[str]:
    """Re-validate `step` and build the fixed pipx argv template."""
    op = _steps.check_op("pipx", step.op)
    name = _steps.check_name("pipx", NAME_RE, step.name)
    version = _steps.check_version("pipx", step.version, VERSION_RE)
    match op:
        case "install":
            if version is not None:
                return ["pipx", "install", "--force", f"{name}=={version}"]
            return ["pipx", "install", name]
        case "upgrade":
            return ["pipx", "upgrade", name]
        case "remove":
            return ["pipx", "uninstall", name]


_PRE_RANK: dict[str, int] = {
    "a": 0,
    "alpha": 0,
    "b": 1,
    "beta": 1,
    "c": 2,
    "pre": 2,
    "preview": 2,
    "rc": 2,
}

_PEP440_RE = re.compile(
    r"""
    ^\s*
    v?
    (?:(?P<epoch>[0-9]+)!)?
    (?P<release>[0-9]+(?:\.[0-9]+)*)
    (?P<pre>
        [-_.]?
        (?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)
        [-_.]?
        (?P<pre_n>[0-9]+)?
    )?
    (?P<post>
        (?:-(?P<post_n1>[0-9]+))
        |
        (?:
            [-_.]?
            (?P<post_l>post|rev|r)
            [-_.]?
            (?P<post_n2>[0-9]+)?
        )
    )?
    (?P<dev>
        [-_.]?
        (?P<dev_l>dev)
        [-_.]?
        (?P<dev_n>[0-9]+)?
    )?
    (?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?
    \s*$
    """,
    re.IGNORECASE | re.VERBOSE,
)

type _VersionKey = tuple[
    int,
    tuple[int, ...],
    tuple[int, int],
    tuple[int, int],
    tuple[int, int],
    tuple[tuple[int, int, str], ...],
]


def _parse_version(raw: str) -> _VersionKey:
    """Parse a PEP 440 version string into a totally-ordered sort key."""
    match = _PEP440_RE.match(raw)
    if match is None:
        raise ValueError(f"invalid PEP 440 version: {raw!r}")

    epoch_str = match.group("epoch")
    epoch = int(epoch_str) if epoch_str is not None else 0

    release_parts = [int(part) for part in match.group("release").split(".")]
    while release_parts and release_parts[-1] == 0:
        release_parts.pop()
    release = tuple(release_parts)

    pre_l = match.group("pre_l")
    pre: tuple[int, int] | None = (
        (_PRE_RANK[pre_l.lower()], int(match.group("pre_n") or 0)) if pre_l is not None else None
    )

    post_n1 = match.group("post_n1")
    post_l = match.group("post_l")
    if post_n1 is not None:
        post: int | None = int(post_n1)
    elif post_l is not None:
        post = int(match.group("post_n2") or 0)
    else:
        post = None

    dev: int | None = int(match.group("dev_n") or 0) if match.group("dev_l") is not None else None

    if pre is None and post is None and dev is not None:
        pre_key = (-1, 0)
    elif pre is not None:
        pre_key = pre
    else:
        pre_key = (3, 0)

    post_key = (0, 0) if post is None else (1, post)
    dev_key = (1, 0) if dev is None else (0, dev)

    local_raw = match.group("local")
    if local_raw is None:
        local_key: tuple[tuple[int, int, str], ...] = ()
    else:
        local_key = tuple(
            (1, int(seg), "") if seg.isdigit() else (0, 0, seg)
            for seg in re.split(r"[._-]", local_raw.lower())
        )

    return (epoch, release, pre_key, post_key, dev_key, local_key)


def _is_newer(candidate: str, current: str) -> bool:
    return _parse_version(candidate) > _parse_version(current)


def _is_str_dict(obj: object) -> TypeIs[dict[str, object]]:
    if not isinstance(obj, dict):
        return False
    return all(isinstance(k, str) for k in cast(dict[object, object], obj))


def _is_obj_list(obj: object) -> TypeIs[list[object]]:
    return isinstance(obj, list)


def _add_suffix(name: str, suffix: str) -> str:
    """Apply pipx's `--suffix` naming rule to an exposed app filename."""
    if not suffix:
        return name
    app = Path(name)
    return f"{app.stem}{suffix}{app.suffix}"


def _extract_path(entry: object, venv_name: str) -> Path:
    if _is_str_dict(entry):
        path_val = entry.get("__Path__")
        if entry.get("__type__") == "Path" and isinstance(path_val, str):
            return Path(path_val)
    elif isinstance(entry, str):
        return Path(entry)
    raise ValueError(f"pipx: invalid app path entry in venv {venv_name!r}: {entry!r}")


def _source_from_spec(spec: object) -> str | None:
    if not isinstance(spec, str):
        return None
    s = spec.strip()
    if not s:
        return None
    if "://" in s or " @ " in s or _VCS_SPEC_RE.search(s) is not None:
        return s
    if s.startswith(("/", "./", "../", "~/")):
        return s
    return None


def _exposed_binaries(
    main_pkg: dict[str, object], venv_name: str, bin_dir: Path
) -> tuple[Path, ...]:
    suffix_raw = main_pkg.get("suffix", "")
    if not isinstance(suffix_raw, str):
        raise ValueError(f"pipx: invalid suffix in venv {venv_name!r}")

    raw_paths: list[Path] = []
    if main_pkg.get("include_apps", True):
        app_paths = main_pkg.get("app_paths", [])
        if not _is_obj_list(app_paths):
            raise ValueError(f"pipx: invalid app_paths in venv {venv_name!r}")
        for entry in app_paths:
            raw_paths.append(_extract_path(entry, venv_name))

    if main_pkg.get("include_dependencies", False):
        dep_map = main_pkg.get("app_paths_of_dependencies", {})
        if not _is_str_dict(dep_map):
            raise ValueError(f"pipx: invalid app_paths_of_dependencies in venv {venv_name!r}")
        for dep_entries in dep_map.values():
            if not _is_obj_list(dep_entries):
                raise ValueError(f"pipx: invalid dependency app paths in venv {venv_name!r}")
            for entry in dep_entries:
                raw_paths.append(_extract_path(entry, venv_name))

    exposed: list[Path] = []
    seen: set[Path] = set()
    for app_path in raw_paths:
        target = bin_dir / _add_suffix(app_path.name, suffix_raw)
        if _is_foreign_file(target, app_path):
            continue  # pipx left a pre-existing file in place; it is not pipx's
        if target not in seen:
            seen.add(target)
            exposed.append(target)
    return tuple(exposed)


def _is_foreign_file(target: Path, app_path: Path) -> bool:
    """True if `target` exists but does not point at the venv's app executable."""
    try:
        if not target.exists():
            return False
        return target.resolve() != app_path.resolve()
    except OSError:
        return False


def _parse_venv(venv_name: str, venv_data: object, bin_dir: Path) -> Installed:
    if not _is_str_dict(venv_data):
        raise ValueError(f"pipx: venv {venv_name!r} entry is not an object")
    metadata = venv_data.get("metadata")
    if not _is_str_dict(metadata):
        raise ValueError(f"pipx: venv {venv_name!r} is missing metadata")
    main_pkg = metadata.get("main_package")
    if not _is_str_dict(main_pkg):
        raise ValueError(f"pipx: venv {venv_name!r} is missing main_package metadata")

    name = main_pkg.get("package")
    if not isinstance(name, str) or not name:
        raise ValueError(f"pipx: venv {venv_name!r} is missing main_package.package")
    version = main_pkg.get("package_version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"pipx: venv {venv_name!r} is missing main_package.package_version")

    binaries = _exposed_binaries(main_pkg, venv_name, bin_dir)
    source = _source_from_spec(main_pkg.get("package_or_url"))

    return Installed(
        manager=PipxAdapter.id,
        name=name,
        version=version,
        scope=Scope.USER,
        binaries=binaries,
        explicit=True,
        source=source,
    )


def _extract_pypi_version(data: object, pkg_name: str) -> str:
    if not _is_str_dict(data):
        raise ValueError(f"pipx: invalid PyPI response for {pkg_name!r}: expected JSON object")
    info = data.get("info")
    if not _is_str_dict(info):
        raise ValueError(f"pipx: invalid PyPI response for {pkg_name!r}: missing info object")
    version = info.get("version")
    if not isinstance(version, str) or not version:
        raise ValueError(f"pipx: invalid PyPI response for {pkg_name!r}: missing info.version")
    return version


class PipxAdapter(CommandAdapter):
    id = "pipx"
    command = "pipx"
    caps = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE

    def __init__(
        self,
        *,
        fetch_json: FetchJson = http.get_json,
        bin_dir: Path | None = None,
    ) -> None:
        self._fetch_json = fetch_json
        self._bin_dir = bin_dir

    def _resolve_bin_dir(self) -> Path:
        if self._bin_dir is not None:
            base = self._bin_dir.expanduser()
        else:
            env_dir = os.environ.get("PIPX_BIN_DIR")
            base = Path(env_dir).expanduser() if env_dir else Path.home() / ".local" / "bin"
        return base if base.is_absolute() else Path.cwd() / base

    async def list_installed(self, runner: Runner) -> list[Installed]:
        result = await runner.run(["pipx", "list", "--json"])
        try:
            payload: object = json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            if result.returncode != 0:
                raise CommandFailed(result) from exc
            raise ValueError(f"pipx: invalid JSON from `pipx list --json`: {exc}") from exc

        if not _is_str_dict(payload):
            raise ValueError("pipx: expected JSON object from `pipx list --json`")
        venvs = payload.get("venvs")
        if not _is_str_dict(venvs):
            raise ValueError("pipx: missing `venvs` object in `pipx list --json` output")

        bin_dir = self._resolve_bin_dir()
        packages = [
            _parse_venv(venv_name, venv_data, bin_dir) for venv_name, venv_data in venvs.items()
        ]
        if result.returncode != 0:
            # pipx exits 1 when some venvs are broken but still lists the healthy ones.
            detail = result.stderr.strip().splitlines()
            msg = detail[-1] if detail else f"exited {result.returncode}"
            raise PartialFailure([f"pipx list: {msg}"], packages=packages)
        return packages

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        del runner
        targets = [p for p in pkgs if p.manager == self.id and p.source is None]
        if not targets:
            return []

        sem = asyncio.Semaphore(_CONCURRENCY)

        async def check_one(pkg: Installed) -> Update | None:
            url = _PYPI_URL.format(name=urllib.parse.quote(pkg.name, safe=""))
            async with sem:
                try:
                    data: object = await self._fetch_json(url)
                except Exception as exc:
                    raise RuntimeError(
                        f"pipx: failed to fetch PyPI metadata for {pkg.name!r}: {exc}"
                    ) from exc

            latest = _extract_pypi_version(data, pkg.name)
            try:
                newer = _is_newer(latest, pkg.version)
            except ValueError as exc:
                raise ValueError(
                    f"pipx: cannot compare versions for {pkg.name!r} "
                    f"({pkg.version!r} vs {latest!r}): {exc}"
                ) from exc

            if newer:
                return Update(package=pkg, latest=latest)
            return None

        return await gather_partial("pipx", targets, check_one)

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Validate inputs and plan one user-level pipx mutation step."""
        checked_op = _steps.check_op(self.id, op)
        checked_name = _steps.check_name(self.id, NAME_RE, name)
        checked_version = _steps.check_version(self.id, version, VERSION_RE)
        return [
            Step(self.id, checked_op, checked_name, checked_version, Scope.USER, needs_root=False)
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute one validated user-level pipx step without root privileges."""
        if step.manager != self.id:
            raise ValueError(f"{self.id}: step belongs to {step.manager!r}")
        if step.needs_root:
            raise ValueError(f"{self.id}: user-level steps must not require root")
        return await _steps.run_step(step, _argv(step), runner)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return rollback steps for `step` given the pre-mutation package state."""
        return _steps.default_inverse(step, before)
