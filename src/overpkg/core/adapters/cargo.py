"""cargo install: list via `$CARGO_HOME/.crates2.json`, outdated via crates.io sparse index."""

from __future__ import annotations

import asyncio
import json
import os
import re
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar, cast

from overpkg.core import http
from overpkg.core.adapter import Runner, gather_partial
from overpkg.core.adapters import CommandAdapter, _steps
from overpkg.core.http import FetchText, HttpError
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.semver import SemVer, parse_semver

_CRATES_IO_INDEX = "https://index.crates.io"
_CRATES_IO_SOURCES = frozenset(
    {
        "registry+https://github.com/rust-lang/crates.io-index",
        "sparse+https://index.crates.io",
    }
)
_MAX_CONCURRENCY = 8

_INSTALL_KEY_RE = re.compile(r"^(?P<name>\S+)\s+(?P<version>\S+)\s+\((?P<source>.+)\)$")

NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
VERSION_RE = re.compile(r"[0-9][A-Za-z0-9.+-]{0,63}")


def _argv(step: Step) -> list[str]:
    """Re-validate `step` and build the fixed cargo argv template."""
    op = _steps.check_op("cargo", step.op)
    name = _steps.check_name("cargo", NAME_RE, step.name)
    version = _steps.check_version("cargo", step.version, VERSION_RE)
    match op:
        case "install":
            cmd = ["cargo", "install", "--locked", name]
            if version is not None:
                cmd.extend(["--version", version])
            return cmd
        case "upgrade":
            return ["cargo", "install", "--locked", name]
        case "remove":
            return ["cargo", "uninstall", name]


def _index_url(name: str) -> str:
    lower = name.lower()
    match len(lower):
        case 0:
            raise ValueError("cargo: empty crate name")
        case 1:
            prefix = "1"
        case 2:
            prefix = "2"
        case 3:
            prefix = f"3/{lower[0]}"
        case _:
            prefix = f"{lower[:2]}/{lower[2:4]}"
    return f"{_CRATES_IO_INDEX}/{prefix}/{lower}"


def _parse_install_key(key: str) -> tuple[str, str, str]:
    match = _INSTALL_KEY_RE.fullmatch(key)
    if match is None:
        raise ValueError(f"cargo: unparseable install key: {key!r}")
    name = match.group("name")
    version = match.group("version")
    raw_source = match.group("source")
    source = "crates.io" if raw_source.rstrip("/") in _CRATES_IO_SOURCES else raw_source
    return name, version, source


def _parse_crates2(text: str, bin_dir: Path) -> list[Installed]:
    try:
        data: object = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"cargo: invalid .crates2.json: {exc}") from exc

    if not isinstance(data, dict):
        raise ValueError("cargo: expected JSON object in .crates2.json")

    data_dict = cast(dict[str, object], data)
    installs = data_dict.get("installs")
    if not isinstance(installs, dict):
        raise ValueError("cargo: missing or invalid 'installs' object in .crates2.json")

    installs_dict = cast(dict[str, object], installs)
    packages: list[Installed] = []
    for key, meta in installs_dict.items():
        name, version, source = _parse_install_key(key)
        if not isinstance(meta, dict):
            raise ValueError(f"cargo: invalid metadata for {key!r}")
        meta_dict = cast(dict[str, object], meta)
        raw_bins = meta_dict.get("bins")
        if not isinstance(raw_bins, list):
            raise ValueError(f"cargo: missing or invalid 'bins' for {key!r}")
        bins_list = cast(list[object], raw_bins)
        binaries: list[Path] = []
        for entry in bins_list:
            if not isinstance(entry, str) or not entry:
                raise ValueError(f"cargo: invalid binary name in {key!r}: {entry!r}")
            binaries.append(bin_dir / entry)
        packages.append(
            Installed(
                manager="cargo",
                name=name,
                version=version,
                scope=Scope.USER,
                binaries=tuple(binaries),
                explicit=True,
                source=source,
            )
        )
    return packages


def _parse_index_latest(crate: str, body: str) -> tuple[SemVer, str] | None:
    lines = [line.strip() for line in body.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"cargo: empty sparse index response for {crate!r}")

    best: tuple[SemVer, str] | None = None
    for line in lines:
        try:
            entry: object = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"cargo: invalid index JSON for {crate!r}: {exc}") from exc
        if not isinstance(entry, dict):
            raise ValueError(f"cargo: expected JSON object in index for {crate!r}")
        entry_dict = cast(dict[str, object], entry)

        raw_vers = entry_dict.get("vers")
        if not isinstance(raw_vers, str):
            raise ValueError(f"cargo: missing or invalid 'vers' in index for {crate!r}")

        yanked = entry_dict.get("yanked", False)
        if not isinstance(yanked, bool):
            raise ValueError(f"cargo: invalid 'yanked' flag in index for {crate!r}")

        parsed = parse_semver(raw_vers, context=f"index entry for {crate!r}")
        if yanked or parsed.is_prerelease:
            continue
        if best is None or parsed > best[0]:
            best = (parsed, raw_vers)
    return best


def _default_cargo_home() -> Path:
    env = os.environ.get("CARGO_HOME")
    base = Path(env).expanduser() if env else Path.home() / ".cargo"
    return base.absolute()


def _read_crates2_text(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


class CargoAdapter(CommandAdapter):
    id: str = "cargo"
    command: ClassVar[str] = "cargo"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE

    def __init__(
        self,
        *,
        cargo_home: Path | None = None,
        fetch_text: FetchText = http.get_text,
    ) -> None:
        self._cargo_home = cargo_home
        self._fetch_text = fetch_text

    def _home(self) -> Path:
        if self._cargo_home is not None:
            return self._cargo_home.expanduser().absolute()
        return _default_cargo_home()

    async def available(self) -> bool:
        crates_file = self._home() / ".crates2.json"
        if await asyncio.to_thread(crates_file.is_file):
            return True
        return await super().available()

    async def list_installed(self, runner: Runner) -> list[Installed]:
        del runner
        home = self._home()
        text = await asyncio.to_thread(_read_crates2_text, home / ".crates2.json")
        if text is None:
            return []
        return _parse_crates2(text, home / "bin")

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        del runner
        targets = [p for p in pkgs if p.manager == self.id and p.source == "crates.io"]
        if not targets:
            return []

        sem = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def check_one(pkg: Installed) -> Update | None:
            installed_ver = parse_semver(pkg.version, context=f"installed version for {pkg.name!r}")
            url = _index_url(pkg.name)
            async with sem:
                try:
                    body = await self._fetch_text(url)
                except Exception as exc:
                    raise HttpError(
                        f"cargo: failed to fetch crates.io index for {pkg.name}: {exc}"
                    ) from exc
            latest = _parse_index_latest(pkg.name, body)
            if latest is not None and latest[0] > installed_ver:
                return Update(package=pkg, latest=latest[1])
            return None

        return await gather_partial("cargo", targets, check_one)

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Validate inputs and plan one user-level cargo mutation step."""
        checked_op = _steps.check_op(self.id, op)
        checked_name = _steps.check_name(self.id, NAME_RE, name)
        checked_version = _steps.check_version(self.id, version, VERSION_RE)
        return [
            Step(self.id, checked_op, checked_name, checked_version, Scope.USER, needs_root=False)
        ]

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Execute one validated user-level cargo step without root privileges."""
        if step.manager != self.id:
            raise ValueError(f"{self.id}: step belongs to {step.manager!r}")
        if step.needs_root:
            raise ValueError(f"{self.id}: user-level steps must not require root")
        return await _steps.run_step(step, _argv(step), runner)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return rollback steps for `step` given the pre-mutation package state."""
        return _steps.default_inverse(step, before)
