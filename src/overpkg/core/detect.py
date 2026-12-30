"""Find installed software that came from GitHub releases.

Only things no package manager keeps up to date are worth suggesting, plus tools mise
downloads from GitHub releases itself. Nothing is executed: evidence comes from package
metadata, from the files (see `binaryinfo`) and from the curated identity map.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from overpkg.core import binaryinfo
from overpkg.core.adapter import Runner
from overpkg.core.adapters import uv_tool
from overpkg.core.github import parse_repo
from overpkg.core.identity import load_curated
from overpkg.core.models import AdapterFailure, DetectionReport, Installed, ReleaseCandidate
from overpkg.core.runner import CommandFailed

FILE_ADAPTER = "localbin"  # reports files no manager owns, so it never claims one

_MISE_RE = re.compile(r"(?:github|ubi|aqua):(?P<repo>[^/\s\[]+/[^/\s\[]+)(?:\[.*\])?")
_DPKG_HOMEPAGE_ARGV = ("dpkg-query", "-W", "-f", "${Package}\t${Architecture}\t${Homepage}\n")
_POLICY_CHUNK = 200
_POLICY_SOURCE_RE = re.compile(r"^\s{7,}-?\d+ (?P<origin>\S.*)$")
_DPKG_STATUS = "/dpkg/status"  # apt's name for "only installed here", under its state directory


def default_dirs() -> tuple[Path, ...]:
    """Where people put downloaded release binaries and AppImages."""
    home = Path.home()
    return (
        home / ".local" / "bin",
        home / "bin",
        home / "Applications",
        home / "AppImages",
        Path("/usr/local/bin"),
    )


async def detect(
    packages: Sequence[Installed], runner: Runner, dirs: Sequence[Path] | None = None
) -> DetectionReport:
    """Every candidate, one per repository, by name. Packages win over loose files."""
    failures: list[AdapterFailure] = []
    found = await asyncio.to_thread(_from_sources, packages)
    try:
        found += await _from_apt(packages, runner)
    except Exception as exc:
        failures.append(AdapterFailure("github", f"cannot inspect apt packages: {exc}"))
    found += await asyncio.to_thread(
        _from_files, packages, default_dirs() if dirs is None else dirs
    )
    unique: dict[str, ReleaseCandidate] = {}
    for candidate in found:
        unique.setdefault(candidate.repo.lower(), candidate)
    ordered = sorted(unique.values(), key=lambda c: (c.name.lower(), c.repo.lower()))
    return DetectionReport(tuple(ordered), tuple(failures))


def _candidate(pkg: Installed, repo: str, evidence: str) -> ReleaseCandidate:
    return ReleaseCandidate(repo, pkg.name, pkg.version, evidence, pkg.manager, pkg.name)


# --- package sources ---------------------------------------------------------------------


def _from_sources(packages: Sequence[Installed]) -> list[ReleaseCandidate]:
    """Packages a language manager installed straight from a GitHub URL."""
    out: list[ReleaseCandidate] = []
    # mise keeps old versions installed; the one a config asks for is the one in use.
    for pkg in sorted(packages, key=lambda p: (not p.explicit, not p.binaries)):
        repo = None
        if pkg.manager == "mise":
            match = _MISE_RE.fullmatch(pkg.name)
            repo = parse_repo(match.group("repo")) if match else None
        elif pkg.manager in ("pipx", "cargo"):
            repo = _github_url(pkg.source)
        elif pkg.manager == "uv-tool":
            repo = _github_url(_uv_source(pkg))
        if repo is not None:
            candidate = _candidate(pkg, repo, f"installed from GitHub by {pkg.manager}")
            if pkg.manager == "mise":  # packages are called "github:owner/name"
                candidate = replace(candidate, name=repo.rpartition("/")[2])
            out.append(candidate)
    return out


def _github_url(source: str | None) -> str | None:
    return parse_repo(source) if source and "github.com" in source else None


def _uv_source(pkg: Installed) -> str | None:
    """The URL in the receipt uv keeps at the root of each tool environment."""
    for req in cast(list[dict[str, Any]], uv_tool.receipt(pkg).get("requirements", [])):
        if req.get("name") == pkg.name:
            source = req.get("url") or req.get("git")
            return source if isinstance(source, str) else None
    return None


# --- apt ---------------------------------------------------------------------------------


async def _from_apt(packages: Sequence[Installed], runner: Runner) -> list[ReleaseCandidate]:
    """Packages from a downloaded .deb: a GitHub homepage and no repository offering them."""
    debs = {(p.name, p.arch or ""): p for p in packages if p.manager == "apt" and p.explicit}
    if not debs:
        return []
    homepages = await _output(runner, _DPKG_HOMEPAGE_ARGV)
    repos: dict[str, tuple[Installed, str]] = {}
    for line in homepages.splitlines():
        name, _, rest = line.partition("\t")
        arch, _, homepage = rest.partition("\t")
        pkg = debs.get((name, arch))
        repo = _github_url(homepage)
        if pkg is not None and repo is not None:
            repos[name] = (pkg, repo)
    names = sorted(repos)
    local: set[str] = set()
    for i in range(0, len(names), _POLICY_CHUNK):
        argv = ("apt-cache", "policy", "--", *names[i : i + _POLICY_CHUNK])
        local |= _local_only(await _output(runner, argv))
    return [
        _candidate(pkg, repo, "installed from a .deb outside any apt repository")
        for name, (pkg, repo) in repos.items()
        if name in local
    ]


async def _output(runner: Runner, argv: Sequence[str]) -> str:
    result = await runner.run(argv)
    if result.returncode != 0:
        raise CommandFailed(result)
    return result.stdout


def _local_only(policy: str) -> set[str]:
    """Packages whose installed version is the candidate and known only to dpkg.

    A version that merely left its repository has a newer candidate, so it is not local.
    """
    local: set[str] = set()
    name = installed = candidate = ""
    origins: list[str] = []
    in_installed = False

    def flush() -> None:
        only_dpkg = len(origins) == 1 and origins[0].endswith(_DPKG_STATUS)
        if name and installed and installed == candidate and only_dpkg:
            local.add(name)

    for line in policy.splitlines():
        if line and not line[0].isspace():
            flush()
            name, installed, candidate = line.strip().removesuffix(":"), "", ""
            origins, in_installed = [], False
            continue
        stripped = line.strip()
        if stripped.startswith("Installed:"):
            installed = stripped.removeprefix("Installed:").strip()
        elif stripped.startswith("Candidate:"):
            candidate = stripped.removeprefix("Candidate:").strip()
        elif source := _POLICY_SOURCE_RE.match(line):
            if in_installed:
                origins.append(source.group("origin").strip())
        else:
            in_installed = stripped.startswith("***")
    flush()
    return local


# --- loose files -------------------------------------------------------------------------


def _from_files(packages: Sequence[Installed], dirs: Iterable[Path]) -> list[ReleaseCandidate]:
    claimed: set[Path] = set()
    for pkg in packages:
        if pkg.manager != FILE_ADAPTER:
            for binary in pkg.binaries:
                claimed |= {binary, _resolve(binary)}
    by_command = {
        command: (tool, cast(str, entry["github"]))
        for tool, entry in load_curated().items()
        if "github" in entry
        for command in cast(list[str], entry["binaries"])
    }
    out: list[ReleaseCandidate] = []
    for directory in dirs:
        for path in _executables(directory):
            if path in claimed or _resolve(path) in claimed:
                continue
            origin = binaryinfo.inspect(path)
            if origin is not None:
                name = path.name
                if name.lower().endswith(".appimage"):
                    name = origin.repo.rpartition("/")[2]
                out.append(
                    ReleaseCandidate(origin.repo, name, origin.version, origin.evidence, path=path)
                )
            elif path.name in by_command:
                tool, repo = by_command[path.name]
                out.append(ReleaseCandidate(repo, path.name, "", f"named like {tool}", path=path))
    return out


def _executables(directory: Path) -> list[Path]:
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return []
    return [p for p in entries if _is_executable(p)]


def _is_executable(path: Path) -> bool:
    try:
        return path.is_file() and os.access(path, os.X_OK)
    except OSError:
        return False


def _resolve(path: Path) -> Path:
    try:
        return path.resolve()
    except OSError:
        return path
