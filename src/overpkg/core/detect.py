"""Find installed software that came from GitHub releases.

Only things no package manager keeps up to date belong on the release list by themselves.
What a manager does offer updates for, although it came from GitHub, is marked `managed`: it
is used when the user adds the repository by hand. Nothing is executed: evidence comes from package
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
from urllib.parse import urlsplit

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
# A link to one of these is a program that some package manager installed.
_MANAGED_ROOTS = (
    "/usr/bin/",
    "/usr/lib/",
    "/usr/share/",
    "/bin/",
    "/snap/",
    "/nix/store/",
    "/gnu/store/",
    "/home/linuxbrew/",
    "/var/lib/",
)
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
    """Every candidate, one per repository, by name. Packages win over loose files, and
    anything wins over what a package manager keeps up to date."""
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
    for candidate in sorted(found, key=lambda c: c.managed):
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
        repo = package_repo(pkg)
        if repo is not None:
            candidate = _candidate(pkg, repo, f"installed from GitHub by {pkg.manager}")
            if pkg.manager == "mise":  # packages are called "github:owner/name"
                candidate = replace(candidate, name=repo.rpartition("/")[2], managed=True)
            out.append(candidate)
    return out


def package_repo(pkg: Installed) -> str | None:
    """The repository identified by the current language-manager installation."""
    match pkg.manager:
        case "mise":
            match = _MISE_RE.fullmatch(pkg.name)
            return parse_repo(match.group("repo")) if match else None
        case "cargo":
            return _github_url(pkg.source) if (pkg.source or "").startswith("git+") else None
        case "pipx":
            return _github_url(pkg.source)
        case "uv-tool":
            return _github_url(_uv_source(pkg))
        case _:
            return None


def _github_url(source: str | None) -> str | None:
    if not source:
        return None
    target = source.rpartition(" @ ")[2].removeprefix("git+")
    if target.startswith(("github.com/", "www.github.com/")):
        target = f"https://{target}"
    try:
        parts = urlsplit(target)
        if parts.scheme not in ("https", "http", "ssh", "git"):
            return None
        if parts.hostname not in ("github.com", "www.github.com"):
            return None
    except ValueError:
        return None
    owner, _, rest = parts.path.lstrip("/").partition("/")
    name = rest.partition("/")[0].partition("@")[0]
    return parse_repo(f"https://github.com/{owner}/{name}")


def _uv_source(pkg: Installed) -> str | None:
    """The URL in the receipt uv keeps at the root of each tool environment."""
    for req in cast(list[dict[str, Any]], uv_tool.receipt(pkg).get("requirements", [])):
        if req.get("name") == pkg.name:
            source = req.get("url") or req.get("git")
            return source if isinstance(source, str) else None
    return None


# --- apt ---------------------------------------------------------------------------------


async def _from_apt(packages: Sequence[Installed], runner: Runner) -> list[ReleaseCandidate]:
    """Packages with a GitHub homepage whose installed version no repository offers.

    When a repository has another version of the package, apt is in charge of it: that is what
    a package looks like whose own repository is disabled or whose key expired.
    """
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
    local: dict[str, bool] = {}
    for i in range(0, len(names), _POLICY_CHUNK):
        argv = ("apt-cache", "policy", "--", *names[i : i + _POLICY_CHUNK])
        local |= _local_only(await _output(runner, argv))
    return [
        replace(
            _candidate(pkg, repo, "installed from a .deb outside any apt repository"),
            managed=local[name],
        )
        for name, (pkg, repo) in repos.items()
        if name in local
    ]


async def _output(runner: Runner, argv: Sequence[str]) -> str:
    result = await runner.run(argv)
    if result.returncode != 0:
        raise CommandFailed(result)
    return result.stdout


def _local_only(policy: str) -> dict[str, bool]:
    """Packages whose installed version is the candidate and known only to dpkg, and whether
    a repository offers another version of them.

    A version that merely left its repository has a newer candidate, so it is not local.
    """
    local: dict[str, bool] = {}
    name = installed = candidate = ""
    origins: list[str] = []
    in_installed = offered = False

    def flush() -> None:
        only_dpkg = len(origins) == 1 and origins[0].endswith(_DPKG_STATUS)
        if name and installed and installed == candidate and only_dpkg:
            local[name] = offered

    for line in policy.splitlines():
        if line and not line[0].isspace():
            flush()
            name, installed, candidate = line.strip().removesuffix(":"), "", ""
            origins, in_installed, offered = [], False, False
            continue
        stripped = line.strip()
        if stripped.startswith("Installed:"):
            installed = stripped.removeprefix("Installed:").strip()
        elif stripped.startswith("Candidate:"):
            candidate = stripped.removeprefix("Candidate:").strip()
        elif source := _POLICY_SOURCE_RE.match(line):
            if in_installed:
                origins.append(source.group("origin").strip())
            elif not source.group("origin").strip().endswith(_DPKG_STATUS):
                offered = True
        else:
            in_installed = stripped.startswith("***")
    flush()
    return local


# --- loose files -------------------------------------------------------------------------


def claimed_paths(packages: Sequence[Installed]) -> set[Path]:
    """Executable paths owned by package managers, including link targets."""
    return {
        path
        for pkg in packages
        if pkg.manager != FILE_ADAPTER
        for binary in pkg.binaries
        for path in (binary, _resolve(binary))
    }


def _from_files(packages: Sequence[Installed], dirs: Iterable[Path]) -> list[ReleaseCandidate]:
    claimed = claimed_paths(packages)
    by_command = {
        command: (tool, cast(str, entry["github"]))
        for tool, entry in load_curated().items()
        if "github" in entry
        for command in cast(list[str], entry["binaries"])
    }
    out: list[ReleaseCandidate] = []
    for directory in dirs:
        for path in _executables(directory):
            real = _resolve(path)
            if path in claimed or real in claimed:
                continue
            if real != path and real.as_posix().startswith(_MANAGED_ROOTS):
                continue
            origin = binaryinfo.inspect(path)
            if origin is not None:
                name = path.name
                if name.lower().endswith(".appimage"):
                    name = origin.repo.rpartition("/")[2]
                out.append(
                    ReleaseCandidate(origin.repo, name, origin.version, origin.evidence, path=path)
                )
            elif path.name in by_command and not _is_launcher(path):
                tool, repo = by_command[path.name]
                try:
                    file_id = binaryinfo.file_identity(path.lstat())
                except OSError:
                    continue
                out.append(
                    ReleaseCandidate(
                        repo, path.name, "", f"named like {tool}", path=path, file_id=file_id
                    )
                )
    return out


def _is_launcher(path: Path) -> bool:
    """A script that starts an installed package, as pip, npm and gem create. Scripts that are
    published as a release and need nothing else (yt-dlp) are Python zip files."""
    try:
        with path.open("rb") as f:
            head = f.read(256)
    except OSError:
        return True
    return head.startswith(b"#!") and not head.partition(b"\n")[2].startswith(b"PK")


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
