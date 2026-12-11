"""APT/dpkg adapter for Debian-family systems."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

from overpkg.core.adapter import Runner
from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap, Installed, Scope, Update
from overpkg.core.runner import CommandFailed

_DPKG_QUERY_ARGV: tuple[str, ...] = (
    "dpkg-query",
    "-W",
    "-f",
    "${Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\n",
)
_APT_MARK_ARGV: tuple[str, ...] = ("apt-mark", "showmanual")
_APT_SIMULATE_ARGV: tuple[str, ...] = (
    "apt-get",
    "--simulate",
    "-o",
    "Debug::NoLocking=1",
    "dist-upgrade",
)

_BIN_DIRS: frozenset[str] = frozenset(
    {
        "/usr/bin",
        "/usr/sbin",
        "/bin",
        "/sbin",
        "/usr/games",
        "/usr/local/bin",
    }
)

_INST_RE = re.compile(
    r"^Inst\s+"
    r"(?P<name>[^\s:]+)(?::(?P<arch>\S+))?\s+"
    r"(?:\[(?P<oldver>[^\]]+)\]\s+)?"
    r"\((?P<newver>\S+)(?:\s+.*?)?\s+\[(?P<pkgarch>[^\]]+)\]\)"
    r"(?:\s+\[.*\])?\s*$"
)
_SUMMARY_RE = re.compile(r"^\d+\s+upgraded,\s+\d+\s+newly installed,")


async def _run_checked(runner: Runner, argv: Sequence[str]) -> str:
    result = await runner.run(argv, check=True)
    if result.returncode != 0:
        raise CommandFailed(result)
    return result.stdout


def _char_order(ch: str) -> int:
    if ch == "~":
        return -1
    if not ch:
        return 0
    if ch.isascii() and ch.isalpha():
        return ord(ch)
    return ord(ch) + 256


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _verrevcmp(a: str, b: str) -> int:
    i = 0
    j = 0
    len_a = len(a)
    len_b = len(b)
    while i < len_a or j < len_b:
        while (i < len_a and not _is_ascii_digit(a[i])) or (
            j < len_b and not _is_ascii_digit(b[j])
        ):
            ca = a[i] if i < len_a and not _is_ascii_digit(a[i]) else ""
            cb = b[j] if j < len_b and not _is_ascii_digit(b[j]) else ""
            oa = _char_order(ca)
            ob = _char_order(cb)
            if oa != ob:
                return -1 if oa < ob else 1
            if ca:
                i += 1
            if cb:
                j += 1
        start_a = i
        while i < len_a and _is_ascii_digit(a[i]):
            i += 1
        start_b = j
        while j < len_b and _is_ascii_digit(b[j]):
            j += 1
        num_a = int(a[start_a:i]) if i > start_a else 0
        num_b = int(b[start_b:j]) if j > start_b else 0
        if num_a != num_b:
            return -1 if num_a < num_b else 1
    return 0


def _split_dpkg_version(version: str) -> tuple[int, str, str]:
    epoch = 0
    rest = version
    if ":" in rest:
        epoch_str, after = rest.split(":", 1)
        if epoch_str.isascii() and epoch_str.isdigit():
            epoch = int(epoch_str)
            rest = after
    if "-" in rest:
        upstream, revision = rest.rsplit("-", 1)
    else:
        upstream, revision = rest, ""
    return epoch, upstream, revision


def _dpkg_version_cmp(a: str, b: str) -> int:
    """Compare two Debian package versions per Debian Policy §5.6.12."""
    if a == b:
        return 0
    ea, ua, ra = _split_dpkg_version(a)
    eb, ub, rb = _split_dpkg_version(b)
    if ea != eb:
        return -1 if ea < eb else 1
    cmp = _verrevcmp(ua, ub)
    if cmp != 0:
        return cmp
    return _verrevcmp(ra, rb)


def _parse_dpkg_query(stdout: str) -> list[tuple[str, str, str]]:
    rows: list[tuple[str, str, str]] = []
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 4:
            raise ValueError(f"apt: unexpected dpkg-query line: {line!r}")
        raw_name, arch, version, status = parts
        # Status-Abbrev is <desired><state><error>: "ii" installed, "hi" held but installed.
        if len(status) < 2 or status[1] != "i":
            continue
        name = raw_name.split(":", 1)[0].strip()
        arch = arch.strip()
        version = version.strip()
        if not name or not version:
            raise ValueError(f"apt: malformed dpkg-query row: {line!r}")
        rows.append((name, arch, version))
    return rows


def _read_binaries(info_dir: Path, name: str, arch: str) -> tuple[Path, ...]:
    candidates = [info_dir / f"{name}.list"]
    if arch:
        candidates.append(info_dir / f"{name}:{arch}.list")
    for list_path in candidates:
        try:
            content = list_path.read_text(encoding="utf-8", errors="replace")
        except FileNotFoundError:
            continue
        bins: list[Path] = []
        seen: set[str] = set()
        for raw_line in content.splitlines():
            entry = raw_line.rstrip("/")
            parent, _, leaf = entry.rpartition("/")
            if parent in _BIN_DIRS and leaf not in ("", ".", "..") and entry not in seen:
                seen.add(entry)
                bins.append(Path(entry))
        return tuple(bins)
    return ()


def _read_all_binaries(
    info_dir: Path, packages: Sequence[tuple[str, str]]
) -> list[tuple[Path, ...]]:
    return [_read_binaries(info_dir, name, arch) for name, arch in packages]


def _parse_simulate_upgrades(stdout: str) -> dict[tuple[str, str], str]:
    """Map (package, architecture) to the version `dist-upgrade` would install."""
    upgrades: dict[tuple[str, str], str] = {}
    saw_inst = False
    saw_summary = False
    for line in stdout.splitlines():
        if line.startswith("Inst "):
            saw_inst = True
            match = _INST_RE.match(line)
            if match is None:
                raise ValueError(f"apt: unparseable apt-get Inst line: {line!r}")
            if match.group("oldver") is None:
                continue
            key = (match.group("name"), match.group("arch") or match.group("pkgarch"))
            newver = match.group("newver")
            prev = upgrades.get(key)
            if prev is None or _dpkg_version_cmp(newver, prev) > 0:
                upgrades[key] = newver
        elif _SUMMARY_RE.match(line):
            saw_summary = True
    if stdout.strip() and not saw_inst and not saw_summary:
        raise ValueError("apt: unparseable apt-get simulate output")
    return upgrades


class AptAdapter(CommandAdapter):
    """Package adapter for APT/dpkg."""

    id: ClassVar[str] = "apt"
    command: ClassVar[str] = "dpkg-query"
    caps: ClassVar[Cap] = Cap.LIST | Cap.OUTDATED

    def __init__(self, *, info_dir: Path = Path("/var/lib/dpkg/info")) -> None:
        self._info_dir = info_dir

    async def list_installed(self, runner: Runner) -> list[Installed]:
        dpkg_out = await _run_checked(runner, _DPKG_QUERY_ARGV)
        rows = _parse_dpkg_query(dpkg_out)
        manual_out = await _run_checked(runner, _APT_MARK_ARGV)
        manual = {line.strip() for line in manual_out.splitlines() if line.strip()}
        all_bins = await asyncio.to_thread(
            _read_all_binaries,
            self._info_dir,
            [(name, arch) for name, arch, _ in rows],
        )
        return [
            Installed(
                manager=self.id,
                name=name,
                version=version,
                scope=Scope.SYSTEM,
                binaries=bins,
                explicit=name in manual or f"{name}:{arch}" in manual,
                arch=arch or None,
            )
            for (name, arch, version), bins in zip(rows, all_bins, strict=True)
        ]

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        stdout = await _run_checked(runner, _APT_SIMULATE_ARGV)
        upgrades = _parse_simulate_upgrades(stdout)
        updates: list[Update] = []
        for pkg in pkgs:
            if pkg.manager != self.id:
                continue
            if pkg.arch:
                latest = upgrades.get((pkg.name, pkg.arch))
            else:  # arch unknown: take the newest candidate for this name
                candidates = [v for (n, _), v in upgrades.items() if n == pkg.name]
                latest = None
                for v in candidates:
                    if latest is None or _dpkg_version_cmp(v, latest) > 0:
                        latest = v
            if latest is not None and _dpkg_version_cmp(latest, pkg.version) > 0:
                updates.append(Update(package=pkg, latest=latest))
        return updates
