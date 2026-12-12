"""APT/dpkg adapter for Debian-family systems."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import ClassVar, Literal

from overpkg.core.adapter import Runner
from overpkg.core.adapters import CommandAdapter, _steps
from overpkg.core.models import Cap, Installed, Op, Scope, SimResult, Step, StepResult, Update
from overpkg.core.runner import CommandFailed

NAME_RE = re.compile(r"[a-z0-9][a-z0-9+.-]+(?::[a-z0-9]+(?:-[a-z0-9]+)*)?")
VERSION_RE = re.compile(r"[0-9][A-Za-z0-9.+~:-]{0,127}")

_DPKG_QUERY_ARGV: tuple[str, ...] = (
    "dpkg-query",
    "-W",
    "-f",
    "${Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\n",
)
_DPKG_RESOLVE_FMT = "${Package}\t${Architecture}\t${db:Status-Abbrev}\n"
_DPKG_NATIVE_ARCH_ARGV: tuple[str, ...] = ("dpkg", "--print-architecture")
_DPKG_FOREIGN_ARCHES_ARGV: tuple[str, ...] = ("dpkg", "--print-foreign-architectures")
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
_REMV_RE = re.compile(
    r"^(?P<action>Remv|Purg)\s+"
    r"(?P<name>[^\s:]+)(?::(?P<arch>\S+))?"
    r"(?:\s+\[(?P<oldver>[^\]]+)\])?"
    r"(?:\s+\[.*\])?\s*$"
)
_CONF_RE = re.compile(
    r"^Conf\s+"
    r"(?P<name>[^\s:]+)(?::(?P<arch>\S+))?"
    r"(?:\s+\((?P<newver>[^\s)]+)(?:[^)\[]*\[(?P<pkgarch>[^\]]+)\])?[^)]*\))?"
    r"(?:\s+\[.*\])?\s*$"
)
_SUMMARY_RE = re.compile(r"^\d+\s+upgraded,\s+\d+\s+newly installed,")
_SIM_OP_ORDER: tuple[Op, ...] = ("install", "upgrade", "remove")

type _SimAction = Literal["install", "remove"]
type _ExpectedChange = tuple[_SimAction, str, str]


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


def _split_target(name: str) -> tuple[str, str | None]:
    """Split an apt package argument into `(base_name, optional_arch)`."""
    if ":" in name:
        base, arch = name.split(":", 1)
        return base, arch
    return name, None


def _parse_installed_arches(stdout: str, base: str, requested_arch: str | None) -> list[str]:
    """Extract unique installed architectures matching `base` (and `requested_arch`)."""
    arches: list[str] = []
    seen: set[str] = set()
    for line in stdout.splitlines():
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise ValueError(f"apt: unexpected dpkg-query line: {line!r}")
        pkg_name, arch, status = parts
        if len(status) < 2 or status[1] != "i":
            continue
        pkg_name = pkg_name.strip()
        arch = arch.strip()
        if pkg_name != base:
            continue
        if not arch:
            raise ValueError(f"apt: malformed dpkg-query row: {line!r}")
        if requested_arch is not None and arch != requested_arch:
            continue
        if arch not in seen:
            seen.add(arch)
            arches.append(arch)
    return arches


async def _query_native_arch(runner: Runner) -> str:
    """Return the native dpkg architecture from `dpkg --print-architecture`."""
    result = await runner.run(_DPKG_NATIVE_ARCH_ARGV, root=False)
    if result.returncode != 0:
        raise CommandFailed(result)
    arch = result.stdout.strip()
    if not arch or len(arch.splitlines()) != 1:
        raise ValueError(f"apt: unexpected dpkg --print-architecture output: {result.stdout!r}")
    return arch


async def _query_foreign_arches(runner: Runner) -> frozenset[str]:
    """Return configured foreign architectures from `dpkg --print-foreign-architectures`."""
    result = await runner.run(_DPKG_FOREIGN_ARCHES_ARGV, root=False)
    if result.returncode != 0:
        raise CommandFailed(result)
    return frozenset(line.strip() for line in result.stdout.splitlines() if line.strip())


def _parse_policy_candidate(stdout: str, base: str, arch: str, native_arch: str) -> str | None:
    """Return the candidate version for `base:arch` from `apt-cache policy`, or None."""
    headers = {f"{base}:{arch}:"}
    if arch in (native_arch, "all"):
        headers.add(f"{base}:")
    in_stanza = False
    for line in stdout.splitlines():
        if not line:
            continue
        if not line[0].isspace():
            in_stanza = line.strip() in headers
            continue
        if in_stanza:
            stripped = line.strip()
            if stripped.startswith("Candidate:"):
                candidate = stripped.removeprefix("Candidate:").strip()
                if candidate and candidate != "(none)":
                    return candidate
                return None
    return None


async def _verify_install_arch(
    base: str,
    requested_arch: str,
    runner: Runner,
    get_native_arch: Callable[[], Awaitable[str]],
) -> None:
    """Verify `requested_arch` is configured in dpkg and `base:requested_arch` has a candidate."""
    native_arch = await get_native_arch()
    if requested_arch not in (native_arch, "all"):
        foreign_arches = await _query_foreign_arches(runner)
        if requested_arch not in foreign_arches:
            configured = ", ".join(sorted({native_arch, *foreign_arches}))
            raise ValueError(
                f"apt: architecture {requested_arch!r} is not configured in dpkg "
                f"(configured: {configured})"
            )

    target = f"{base}:{requested_arch}"
    policy = await runner.run(("apt-cache", "policy", "--", target), root=False)
    if policy.returncode != 0:
        raise CommandFailed(policy)
    if _parse_policy_candidate(policy.stdout, base, requested_arch, native_arch) is None:
        raise ValueError(f"apt: no installation candidate for {target!r}")


async def _resolve_target_with_arch(
    step: Step,
    runner: Runner,
    get_native_arch: Callable[[], Awaitable[str]],
) -> str:
    """Resolve `step` to an exact apt-get target using `get_native_arch` if arch-qualified."""
    op = _steps.check_op("apt", step.op)
    name = _steps.check_name("apt", NAME_RE, step.name)
    _steps.check_version("apt", step.version, VERSION_RE)
    base, requested_arch = _split_target(name)

    if op == "install":
        result = await runner.run(("apt-cache", "pkgnames", base), root=False)
        if result.returncode != 0:
            raise CommandFailed(result)
        if base not in (line.strip() for line in result.stdout.splitlines()):
            raise ValueError(f"apt: no package named exactly {base!r} in the apt cache")
        if requested_arch is not None:
            await _verify_install_arch(base, requested_arch, runner, get_native_arch)
        return name

    result = await runner.run(
        ("dpkg-query", "-W", "-f", _DPKG_RESOLVE_FMT, "--", name),
        root=False,
    )
    if result.returncode not in (0, 1):
        raise CommandFailed(result)
    arches = _parse_installed_arches(result.stdout, base, requested_arch)
    if not arches:
        if result.returncode == 1:
            raise ValueError(f"apt: package {name!r} is not installed")
        raise ValueError(f"apt: package {name!r} is not installed (no exact match)")
    if result.returncode != 0:
        raise CommandFailed(result)
    if len(arches) > 1:
        listed = ", ".join(sorted(arches))
        raise ValueError(
            f"apt: {base!r} is installed for several architectures ({listed}); "
            f"name one as {base}:<arch>"
        )
    return _steps.check_name("apt", NAME_RE, f"{base}:{arches[0]}")


async def resolve_target(
    step: Step,
    runner: Runner,
    *,
    native_arch: str | None = None,
) -> str:
    """Resolve `step` to an exact apt-get package target without `=version`.

    Prevents apt-get's trailing `+`/`-` modifiers and regex fallback from acting
    on unintended packages by verifying an exact match via non-root `dpkg-query`
    (remove/upgrade) or `apt-cache pkgnames` (install). Explicit install
    architectures are also checked against dpkg and `apt-cache policy`.
    """

    async def _get() -> str:
        return native_arch if native_arch is not None else await _query_native_arch(runner)

    return await _resolve_target_with_arch(step, runner, _get)


def _argv(step: Step, target: str) -> list[str]:
    """Return the fixed apt-get argv for a validated mutation step and resolved target."""
    op = _steps.check_op("apt", step.op)
    _steps.check_name("apt", NAME_RE, step.name)
    checked_target = _steps.check_name("apt", NAME_RE, target)
    version = _steps.check_version("apt", step.version, VERSION_RE)
    match op:
        case "install":
            if version is not None:
                return [
                    "apt-get",
                    "install",
                    "-y",
                    "--no-install-recommends",
                    "--allow-downgrades",
                    f"{checked_target}={version}",
                ]
            return ["apt-get", "install", "-y", "--no-install-recommends", checked_target]
        case "upgrade":
            return ["apt-get", "install", "--only-upgrade", "-y", checked_target]
        case "remove":
            return ["apt-get", "remove", "-y", checked_target]


def _sim_argv(op: Op, resolved: Sequence[tuple[Step, str]]) -> list[str]:
    """Return the non-root apt-get --simulate argv for one same-op step group."""
    base = ["apt-get", "--simulate", "-o", "Debug::NoLocking=1"]
    match op:
        case "install":
            targets = [
                f"{target}={step.version}" if step.version is not None else target
                for step, target in resolved
            ]
            return [*base, "install", "--no-install-recommends", *targets]
        case "upgrade":
            return [*base, "install", "--only-upgrade", *(target for _, target in resolved)]
        case "remove":
            return [*base, "remove", *(target for _, target in resolved)]


def _norm_pkg_arch(name: str, arch: str | None, native_arch: str) -> tuple[str, str]:
    """Normalize `(name, arch)` so omitted or `all` arch maps to `native_arch`."""
    if not arch or arch == "all":
        return (name, native_arch)
    return (name, arch)


def _format_pkg_label(
    name: str,
    arch: str,
    native_arch: str,
    requested_names: frozenset[str],
) -> str:
    """Format a package label, qualifying foreign or cross-arch colliding names."""
    if arch != native_arch or name in requested_names:
        return f"{name}:{arch}"
    return name


def _record_extra(entry: str, extra_changes: list[str], seen_changes: set[str]) -> None:
    if entry not in seen_changes:
        seen_changes.add(entry)
        extra_changes.append(entry)


def _expected_sim_changes(
    op: Op,
    group: Sequence[tuple[Step, str]],
    native_arch: str,
) -> frozenset[_ExpectedChange]:
    """Return the `(action_kind, name, arch)` tuples expected for one simulate group."""
    action: _SimAction = "remove" if op == "remove" else "install"
    return frozenset(
        (action, *_norm_pkg_arch(*_split_target(target), native_arch)) for _, target in group
    )


def _parse_sim_output(
    stdout: str,
    expected: frozenset[_ExpectedChange],
    requested_names: frozenset[str],
    native_arch: str,
    extra_changes: list[str],
    seen_changes: set[str],
    summaries: list[str],
) -> None:
    """Collect unexpected `(action, name, arch)` changes and summaries from simulate output."""
    installed_pairs: set[tuple[str, str]] = set()
    for line in stdout.splitlines():
        if (inst := _INST_RE.match(line)) is not None:
            name = inst.group("name")
            key = _norm_pkg_arch(name, inst.group("arch") or inst.group("pkgarch"), native_arch)
            if ("install", key[0], key[1]) in expected:
                continue
            installed_pairs.add(key)
            label = _format_pkg_label(key[0], key[1], native_arch, requested_names)
            oldver = inst.group("oldver")
            newver = inst.group("newver")
            entry = (
                f"install {label} {newver}"
                if oldver is None
                else f"upgrade {label} {oldver} -> {newver}"
            )
            _record_extra(entry, extra_changes, seen_changes)
        elif (remv := _REMV_RE.match(line)) is not None:
            name = remv.group("name")
            key = _norm_pkg_arch(name, remv.group("arch"), native_arch)
            if ("remove", key[0], key[1]) in expected:
                continue
            label = _format_pkg_label(key[0], key[1], native_arch, requested_names)
            verb = "purge" if remv.group("action") == "Purg" else "remove"
            _record_extra(f"{verb} {label}", extra_changes, seen_changes)
        elif (conf := _CONF_RE.match(line)) is not None:
            name = conf.group("name")
            key = _norm_pkg_arch(name, conf.group("arch") or conf.group("pkgarch"), native_arch)
            if ("install", key[0], key[1]) in expected or key in installed_pairs:
                continue
            installed_pairs.add(key)
            label = _format_pkg_label(key[0], key[1], native_arch, requested_names)
            newver = conf.group("newver")
            entry = f"configure {label} {newver}" if newver is not None else f"configure {label}"
            _record_extra(entry, extra_changes, seen_changes)
        elif _SUMMARY_RE.match(line):
            summaries.append(line.strip())


class AptAdapter(CommandAdapter):
    """Package adapter for APT/dpkg."""

    id: str = "apt"
    command: ClassVar[str] = "dpkg-query"
    caps: Cap = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE | Cap.SIMULATE

    def __init__(
        self,
        *,
        info_dir: Path = Path("/var/lib/dpkg/info"),
        native_arch: str | None = None,
    ) -> None:
        self._info_dir = info_dir
        self._native_arch = native_arch
        self._cached_arch: tuple[Runner, str] | None = None

    async def _get_native_arch(self, runner: Runner) -> str:
        """Return dpkg's native architecture, cached per runner unless fixed at init."""
        if self._native_arch is not None:
            return self._native_arch
        if self._cached_arch is not None and self._cached_arch[0] is runner:
            return self._cached_arch[1]
        arch = await _query_native_arch(runner)
        self._cached_arch = (runner, arch)
        return arch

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

    def target_for(self, pkg: Installed) -> str:
        """Return the apt target string for `pkg`, arch-qualified when `pkg.arch` is set."""
        if pkg.arch:
            return f"{pkg.name}:{pkg.arch}"
        return pkg.name

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        """Validate arguments and return the single root apt mutation step."""
        checked_op = _steps.check_op(self.id, op)
        checked_name = _steps.check_name(self.id, NAME_RE, name)
        checked_version = _steps.check_version(self.id, version, VERSION_RE)
        return [
            Step(
                self.id,
                checked_op,
                checked_name,
                checked_version,
                Scope.SYSTEM,
                needs_root=True,
            )
        ]

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult:
        """Simulate apt steps without root and report side-effect changes."""
        apt_steps = [s for s in steps if s.manager == self.id]
        if not apt_steps:
            return SimResult(True, "no changes")
        for step in apt_steps:
            _steps.check_op(self.id, step.op)
            _steps.check_name(self.id, NAME_RE, step.name)
            _steps.check_version(self.id, step.version, VERSION_RE)

        resolved: list[tuple[Step, str]] = []
        for step in apt_steps:
            try:
                target = await _resolve_target_with_arch(
                    step, runner, lambda: self._get_native_arch(runner)
                )
            except ValueError as exc:
                return SimResult(False, str(exc))
            resolved.append((step, target))

        native_arch: str | None = None
        requested_names = frozenset(_split_target(target)[0] for _, target in resolved)
        extra_changes: list[str] = []
        seen_changes: set[str] = set()
        summaries: list[str] = []

        for op in _SIM_OP_ORDER:
            group = [(s, t) for s, t in resolved if s.op == op]
            if not group:
                continue
            result = await runner.run(_sim_argv(op, group), root=False)
            if result.returncode != 0:
                stderr_lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
                summary = (
                    stderr_lines[-1] if stderr_lines else f"apt-get exited {result.returncode}"
                )
                return SimResult(False, summary)
            if native_arch is None:
                try:
                    native_arch = await self._get_native_arch(runner)
                except ValueError as exc:
                    return SimResult(False, str(exc))
            expected = _expected_sim_changes(op, group, native_arch)
            _parse_sim_output(
                result.stdout,
                expected,
                requested_names,
                native_arch,
                extra_changes,
                seen_changes,
                summaries,
            )

        summary = "; ".join(summaries) if summaries else "no changes"
        return SimResult(True, summary, tuple(extra_changes))

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        """Run one validated apt mutation step with root privileges."""
        if step.manager != self.id:
            raise ValueError(f"apt: refusing step for manager {step.manager!r}")
        if not step.needs_root:
            raise ValueError("apt: mutation steps must require root")
        try:
            target = await _resolve_target_with_arch(
                step, runner, lambda: self._get_native_arch(runner)
            )
        except ValueError as exc:
            return StepResult(step, ok=False, returncode=-1, stderr=str(exc))
        return await _steps.run_step(step, _argv(step, target), runner)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        """Return the compensating step(s) to undo `step`.

        Undoing a remove installs unversioned because old versions are often no
        longer available in the archive.
        """
        if step.op == "remove":
            return [
                Step(
                    manager=step.manager,
                    op="install",
                    name=step.name,
                    version=None,
                    scope=step.scope,
                    needs_root=step.needs_root,
                    reversible=True,
                )
            ]
        return _steps.default_inverse(step, before)
