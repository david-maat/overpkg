"""Install a new release over the installed copy, the way that copy was installed.

`plan` decides how, without changing or running anything, so frontends can show it first;
`install` does it. Programs that uv, pipx, cargo or mise installed are updated by that tool,
a .deb by apt, and a loose program or AppImage by replacing the file.
"""

from __future__ import annotations

import asyncio
import bz2
import gzip
import hashlib
import json
import lzma
import os
import re
import stat
import tarfile
import tempfile
import zipfile
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import IO, Any, cast
from urllib.parse import parse_qs, unquote, urlsplit

from overpkg.core import assets, binaryinfo, detect, github, http, store
from overpkg.core.adapter import CommandResult, FileInstall, RootInstaller, Runner
from overpkg.core.adapters import uv_tool
from overpkg.core.binaryinfo import Program
from overpkg.core.models import (
    Installed,
    Release,
    ReleaseAsset,
    ReleaseUpdate,
    WatchedRepo,
)
from overpkg.core.runner import SubprocessRunner
from overpkg.helper.install import replace_files

type LineSink = Callable[[str], None]

_MACHINES = {
    3: "i386",
    21: "ppc64le",
    22: "s390x",
    62: "x86_64",
    183: "aarch64",
    243: "riscv64",
}
_MAX_PROGRAM = 4 * 1024**3
_TAG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+/@-]{0,199}")
_NUMBERS_RE = re.compile(r"\d+(?:\.\d+)+")
_SPEC_URL_RE = re.compile(r"(?:git\+)?(?:https?|ssh)://\S+")
_GIT_URL_RE = re.compile(
    r"(?P<base>(?:git\+)?(?:https?|ssh)://(?:[^/\s@]+@)?github\.com/[^/\s]+/[^/@#?\s]+)"
    r"(?:@[^#\s]*)?(?P<fragment>#\S*)?"
)


class CannotUpdate(Exception):
    """Why overpkg cannot install a release; the message is shown to the user."""


# --- planning ----------------------------------------------------------------------------


def plan(
    watch: WatchedRepo, installed: str | None, release: Release, packages: Sequence[Installed]
) -> ReleaseUpdate:
    """How to replace the installed copy with `release`. Raises CannotUpdate."""
    if _TAG_RE.fullmatch(release.tag) is None or ".." in release.tag:
        raise CannotUpdate(f"the release has an unusual tag: {release.tag!r}")
    try:
        if watch.manager is not None:
            pkg = linked_package(watch, packages)
            if pkg is None:
                raise CannotUpdate(f"{watch.package} is no longer installed with {watch.manager}")
            return _plan_package(watch, installed, release, pkg)
        if watch.path is not None:
            return _plan_file(watch, installed, release, watch.path, detect.claimed_paths(packages))
    except (OSError, ValueError) as exc:
        raise CannotUpdate(str(exc)) from exc
    raise CannotUpdate("overpkg did not find an installed copy of it")


def linked_package(watch: WatchedRepo, packages: Sequence[Installed]) -> Installed | None:
    matching = (p for p in packages if (p.manager, p.name) == (watch.manager, watch.package))
    # mise can keep several versions around. Use the same version for notes and planning.
    return min(matching, key=lambda p: (not p.explicit, not p.binaries), default=None)


def _plan_package(
    watch: WatchedRepo, installed: str | None, release: Release, pkg: Installed
) -> ReleaseUpdate:
    warnings: list[str] = []
    if (
        pkg.manager in ("uv-tool", "pipx", "cargo", "mise")
        and (detect.package_repo(pkg) or "").lower() != watch.repo.lower()
    ):
        raise CannotUpdate(f"cannot read how {pkg.manager} installed {pkg.name} from {watch.repo}")
    match pkg.manager:
        case "apt":
            return _plan_deb(watch, installed, release, pkg)
        case "uv-tool":
            argv = _uv_argv(watch.repo, release, pkg, warnings)
        case "pipx":
            argv = _pipx_argv(watch.repo, release, pkg, warnings)
        case "cargo":
            argv = _cargo_argv(watch.repo, release, pkg)
        case "mise":
            argv = ("mise", "upgrade", "--bump", re.sub(r"\[.*\]$", "", pkg.name))
            warnings.append("mise picks the newest version itself and updates a pinned version.")
        case _:
            raise CannotUpdate(f"overpkg cannot update {pkg.manager} packages from GitHub")
    if watch.repo.lower() == "david-maat/overpkg":
        warnings.append("Restart overpkg afterwards to use the new version.")
    return ReleaseUpdate(
        watch.repo,
        watch.name,
        installed,
        release.tag,
        "command",
        (f"run {' '.join(argv)}",),
        tuple(warnings),
        argv=argv,
        installation=pkg,
    )


def _retarget(url: str, repo: str, release: Release) -> str:
    """The URL or git reference `url` was installed from, for `release`."""
    git = _GIT_URL_RE.fullmatch(url)
    if git is not None and url.startswith("git+"):
        return f"{git.group('base')}@{release.tag}{git.group('fragment') or ''}"
    path = urlsplit(url).path
    if "/releases/download/" in path:
        filename = unquote(path.rpartition("/")[2])
        asset = assets.same_file(filename, release.assets)
        if asset is None:
            raise CannotUpdate(f"{release.tag} has no file like {filename}")
        return asset.url
    if "/archive/" in path:
        return f"https://github.com/{repo}/archive/refs/tags/{release.tag}.tar.gz"
    raise CannotUpdate(f"overpkg does not know how to update an install from {url}")


def _uv_argv(repo: str, release: Release, pkg: Installed, warnings: list[str]) -> tuple[str, ...]:
    receipt = uv_tool.receipt(pkg)
    requirements = cast(list[dict[str, Any]], receipt.get("requirements", []))
    main = next((r for r in requirements if r.get("name") == pkg.name), None)
    if main is None:
        raise CannotUpdate(f"cannot read how uv installed {pkg.name}")
    if "git" in main:
        parts = urlsplit(str(main["git"]))
        subdirectory = (
            main.get("subdirectory") or parse_qs(parts.query).get("subdirectory", [""])[0]
        )
        url = f"git+{parts.scheme}://{parts.netloc}{parts.path}"
        url += f"#subdirectory={subdirectory}" if subdirectory else ""
    else:
        url = str(main.get("url", ""))
    extras = ",".join(cast(list[str], main.get("extras", [])))
    spec = f"{pkg.name}{f'[{extras}]' if extras else ''} @ {_retarget(url, repo, release)}"
    argv = ["uv", "tool", "install", "--force", spec]
    for other in requirements:
        if other is main:
            continue
        if set(other) - {"name", "specifier", "extras"}:
            raise CannotUpdate(f"{pkg.name} was installed with extra packages from other sources")
        with_extras = ",".join(cast(list[str], other.get("extras", [])))
        name = f"{other['name']}{f'[{with_extras}]' if with_extras else ''}"
        argv += ["--with", f"{name}{other.get('specifier', '')}"]
    if isinstance(python := receipt.get("python"), str):
        argv += ["--python", python]
    if receipt.get("options"):
        warnings.append("Custom uv options (such as another package index) are not kept.")
    return tuple(argv)


def _pipx_argv(repo: str, release: Release, pkg: Installed, warnings: list[str]) -> tuple[str, ...]:
    source = pkg.source or ""
    match = _SPEC_URL_RE.search(source)
    if match is None:
        raise CannotUpdate(f"cannot read how pipx installed {pkg.name}")
    metadata = _json_near(pkg, "pipx_metadata.json")
    if cast(dict[str, Any], metadata.get("main_package", {})).get("suffix"):
        raise CannotUpdate(f"{pkg.name} was installed with a pipx suffix")
    if injected := cast(dict[str, Any], metadata.get("injected_packages", {})):
        warnings.append(f"Inject these again afterwards: {', '.join(sorted(injected))}.")
    spec = source[: match.start()] + _retarget(match.group(), repo, release) + source[match.end() :]
    return ("pipx", "install", "--force", spec)


def _cargo_argv(repo: str, release: Release, pkg: Installed) -> tuple[str, ...]:
    argv = ["cargo", "install", "--locked", "--force", "--git", f"https://github.com/{repo}"]
    argv += ["--tag", release.tag]
    installs = cast(dict[str, Any], _json_near(pkg, ".crates2.json").get("installs", {}))
    for key, meta in installs.items():
        if key.startswith(f"{pkg.name} {pkg.version} "):
            if meta.get("all_features"):
                argv.append("--all-features")
            if meta.get("no_default_features"):
                argv.append("--no-default-features")
            if features := cast(list[str], meta.get("features", [])):
                argv += ["--features", ",".join(features)]
    return (*argv, pkg.name)


def _json_near(pkg: Installed, filename: str) -> dict[str, Any]:
    """A JSON file in the directory above the package's bin directory, {} if unreadable."""
    for binary in pkg.binaries:
        try:
            text = (binary.resolve().parent.parent / filename).read_text(encoding="utf-8")
            data: object = json.loads(text)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            return cast(dict[str, Any], data)
    return {}


def _plan_deb(
    watch: WatchedRepo, installed: str | None, release: Release, pkg: Installed
) -> ReleaseUpdate:
    arch = pkg.arch or ""
    found = assets.pick_deb(release.assets, pkg.name, arch)
    if not found:
        raise CannotUpdate(f"{release.tag} has no .deb for {arch or 'this system'}")
    if len(found) > 1:
        names = ", ".join(a.name for a in found)
        raise CannotUpdate(f"{release.tag} has several .deb files that could fit: {names}")
    asset = found[0]
    return ReleaseUpdate(
        watch.repo,
        watch.name,
        installed,
        release.tag,
        "deb",
        (_download_action(asset), "install it with apt, as root"),
        _digest_warning(asset),
        needs_root=True,
        asset=asset,
        package=pkg.name,
        arch=arch,
        installation=pkg,
    )


def _plan_file(
    watch: WatchedRepo,
    installed: str | None,
    release: Release,
    path: Path,
    claimed: set[Path],
) -> ReleaseUpdate:
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise CannotUpdate(f"{path} is a link to {path.resolve()}, part of a larger install")
    if not binaryinfo.ordinary_executable(info):
        raise CannotUpdate(f"{path} is not an ordinary program file")
    if path in claimed or path.resolve() in claimed:
        raise CannotUpdate(f"{path} now belongs to a package manager")
    file_id = binaryinfo.file_identity(info)
    origin = binaryinfo.inspect(path)
    if origin is not None:
        verified = origin.repo.lower() == watch.repo.lower()
    else:
        verified = file_id == watch.file_id
    if not verified:
        raise CannotUpdate(f"{path} could not be verified as an installation of {watch.repo}")
    old = binaryinfo.program(path)
    if old.script:
        asset = assets.pick_script(release.assets, path.name)
    elif old.machine in _MACHINES:
        arch = _MACHINES[old.machine]
        asset = assets.pick_program(
            release.assets, filename=path.name, repo=watch.repo, arch=arch, appimage=old.appimage
        )
        canonical = github.parse_repo(release.url)
        if asset is None and canonical is not None and canonical.lower() != watch.repo.lower():
            renamed = [
                candidate
                for candidate in release.assets
                if (github.parse_repo(candidate.url) or "").lower() == canonical.lower()
            ]
            asset = assets.pick_program(
                renamed, filename=path.name, repo=canonical, arch=arch, appimage=old.appimage
            )
    else:
        raise CannotUpdate(f"{path} is not a kind of program overpkg can replace")
    if asset is None:
        kind = "AppImage" if old.appimage else "program"
        raise CannotUpdate(f"{release.tag} has no {kind} for this system")
    target = _new_path(path, asset, release) if old.appimage else path
    if target != path and os.path.lexists(target):
        raise CannotUpdate(f"{target} already exists")
    actions = [_download_action(asset), f"replace {path}"]
    warnings = list(_digest_warning(asset))
    if target != path:
        actions[1] += f" with {target.name}"
        warnings.append("The file name changes, so shortcuts to the old name stop working.")
    needs_root = not os.access(path.parent, os.W_OK)
    if needs_root:
        actions[1] += ", as root"
    siblings = ()
    if assets.is_archive(asset.name):
        siblings = _project_siblings(path, old, watch.repo, claimed)
        actions.extend(
            f"replace {sibling}{', as root' if needs_root else ''} if included in the archive"
            for sibling, _ in siblings
        )
    return ReleaseUpdate(
        watch.repo,
        watch.name,
        installed,
        release.tag,
        "file",
        tuple(actions),
        tuple(warnings),
        needs_root=needs_root,
        asset=asset,
        path=path,
        target=target,
        file_id=file_id,
        siblings=siblings,
    )


def _project_siblings(
    path: Path, old: Program, repo: str, claimed: set[Path]
) -> tuple[tuple[Path, str], ...]:
    try:
        neighbors = sorted(path.parent.iterdir())
    except OSError:
        return ()
    siblings: list[tuple[Path, str]] = []
    for sibling in neighbors:
        if sibling == path or sibling in claimed:
            continue
        try:
            info = sibling.lstat()
            if not binaryinfo.ordinary_executable(info) or sibling.resolve() in claimed:
                continue
            origin = binaryinfo.inspect(sibling)
            if origin is None or origin.repo.lower() != repo.lower():
                continue
            if binaryinfo.program(sibling) == old:
                siblings.append((sibling, binaryinfo.file_identity(info)))
        except OSError:
            continue
    return tuple(siblings)


def _new_path(path: Path, asset: ReleaseAsset, release: Release) -> Path:
    """AppImages often carry their version in the file name, which then has to follow."""
    old = binaryinfo.file_version(path.name)
    if not old:
        return path
    if assets.shape(path.name) == assets.shape(asset.name):
        return path.with_name(asset.name)
    match = _NUMBERS_RE.search(release.tag)
    new = binaryinfo.file_version(asset.name) or (match.group() if match else "")
    return path.with_name(path.name.replace(old, new)) if new else path


def _download_action(asset: ReleaseAsset) -> str:
    return f"download {asset.name} ({_megabytes(asset.size)})"


def _megabytes(size: int) -> str:
    return f"{size / 1_000_000:.1f} MB"


def _digest_warning(asset: ReleaseAsset) -> tuple[str, ...]:
    return () if asset.digest else ("GitHub has no checksum for this file to verify it with.",)


# --- installing --------------------------------------------------------------------------


async def install(
    update: ReleaseUpdate, runner: Runner, root: Callable[[], object], on_line: LineSink
) -> None:
    """Carry out `update`. Raises an exception with a readable message when it fails.

    `root` provides the `RootInstaller`; it is only called for updates that need root.
    """
    if update.kind == "command":
        if isinstance(runner, SubprocessRunner):
            runner = runner.streaming(on_line)
        _check(await runner.run(update.argv))
        return
    if update.asset is None:
        raise CannotUpdate("the update has no file to download")
    with _work_dir() as work:
        download = work / update.asset.name
        sha256 = await _download(update.asset, download, on_line)
        if update.kind == "deb":
            await _check_deb(update, download, runner)
            _check(await _root(root).install_deb(download, sha256, on_line))
        else:
            await _install_files(update, download, work, root, on_line)


def _root(root: Callable[[], object]) -> RootInstaller:
    installer = root()
    if not isinstance(installer, RootInstaller):
        raise CannotUpdate("this needs root, which is not available here")
    return installer


def _check(result: CommandResult) -> None:
    if result.returncode != 0:
        lines = [ln.strip() for ln in result.stderr.splitlines() if ln.strip()]
        raise CannotUpdate(lines[-1] if lines else f"{result.argv[0]} exited {result.returncode}")


@contextmanager
def _work_dir() -> Generator[Path]:
    """A private directory on disk: /tmp may be too small for an AppImage."""
    base = store.cache_dir() / "downloads"
    base.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=base) as name:
        yield Path(name)


async def _download(asset: ReleaseAsset, dest: Path, on_line: LineSink) -> str:
    on_line(f"Downloading {asset.name} ({_megabytes(asset.size)})")
    shown = 0

    def progress(received: int) -> None:
        nonlocal shown
        percent = received * 100 // max(asset.size, 1)
        if percent >= shown + 20 and percent < 100:
            shown = percent - percent % 20
            on_line(f"{shown}%")

    sha256 = await http.download(asset.url, dest, size=asset.size, progress=progress)
    if asset.digest and asset.digest != f"sha256:{sha256}":
        raise CannotUpdate(f"{asset.name} does not match the checksum GitHub has for it")
    on_line("Downloaded, checksum matches" if asset.digest else "Downloaded")
    return sha256


async def _check_deb(update: ReleaseUpdate, deb: Path, runner: Runner) -> None:
    """The file name only suggests what is inside; the package must be the installed one."""
    fields: list[str] = []
    for field in ("Package", "Architecture"):
        result = await runner.run(("dpkg-deb", "--field", str(deb), field))
        _check(result)
        fields.append(result.stdout.strip())
    package, arch = fields
    if package != update.package:
        raise CannotUpdate(f"{deb.name} contains {package}, not {update.package}")
    if arch not in (update.arch, "all") and update.arch != "all":
        raise CannotUpdate(f"{deb.name} is for {arch}, not {update.arch}")


async def _install_files(
    update: ReleaseUpdate,
    download: Path,
    work: Path,
    root: Callable[[], object],
    on_line: LineSink,
) -> None:
    files = await asyncio.to_thread(_prepare, update, download, work)
    if update.needs_root:
        _check(await _root(root).install_files(files, on_line))
    else:
        await asyncio.to_thread(replace_files, files)
    for f in files:
        on_line(f"Installed {f.target}")


def _prepare(update: ReleaseUpdate, download: Path, work: Path) -> list[FileInstall]:
    """Unpack the new program, plus its siblings installed next to the old one."""
    path, target = update.path, update.target
    if path is None or target is None or update.file_id is None:
        raise CannotUpdate("the update does not say which file to replace")
    _check_identity(path, update.file_id)
    old = binaryinfo.program(path)
    replacements = {path: update.file_id}
    if not assets.is_archive(download.name):
        found = {path: download}
    else:
        unpacked = work / "unpacked"
        unpacked.mkdir()
        replacements.update(update.siblings)
        source_repo = github.parse_repo(update.asset.url) if update.asset is not None else None
        found = _unpack(download, unpacked, path, old, source_repo or update.repo, update.siblings)
    files: list[FileInstall] = []
    for current, new in found.items():
        identity = replacements[current]
        _check_identity(current, identity)
        if binaryinfo.program(new) != binaryinfo.program(current):
            raise CannotUpdate(f"{download.name} has a different kind of program than {current}")
        with new.open("rb") as f:
            sha256 = hashlib.file_digest(f, "sha256").hexdigest()
        files.append(
            FileInstall(new, sha256, current, target if current == path else current, identity)
        )
    return files


def _check_identity(path: Path, identity: str) -> None:
    try:
        info = path.lstat()
    except OSError as exc:
        raise CannotUpdate(f"{path} changed since the update was planned") from exc
    if not binaryinfo.ordinary_executable(info) or binaryinfo.file_identity(info) != identity:
        raise CannotUpdate(f"{path} changed since the update was planned")


# --- archives ------------------------------------------------------------------------------

type Member = tuple[PurePosixPath, Callable[[], IO[bytes] | None]]


def _unpack(
    archive: Path,
    dest: Path,
    path: Path,
    old: Program,
    repo: str,
    siblings: Sequence[tuple[Path, str]],
) -> dict[Path, Path]:
    """Extract the replacement for `path` and for its siblings: {installed file: new file}.

    Members are read one by one into files named by us, so paths and links inside an archive
    are never followed.
    """
    with _members(archive) as members:
        wanted = {path.name, assets.program_name(path.name), repo.rpartition("/")[2]}
        programs: list[tuple[PurePosixPath, Path]] = []
        for i, (name, open_member) in enumerate(members):
            out = dest / str(i)
            if _extract_program(open_member, out, old):
                programs.append((name, out))
    if not programs:
        raise CannotUpdate(f"{archive.name} contains no program for this system")
    programs.sort(key=lambda p: len(p[0].parts))  # prefer the top of the archive

    def named(name: str) -> tuple[PurePosixPath, Path] | None:
        return next((p for p in programs if p[0].name == name), None)

    # The exact name first: it is what a person copied out of the archive.
    main = next((p for name in _ordered(path, wanted) if (p := named(name))), None)
    if main is None:
        if len(programs) > 1:
            names = ", ".join(str(member) for member, _ in programs)
            raise CannotUpdate(f"cannot tell which program in {archive.name} to use: {names}")
        main = programs[0]
    found = {path: main[1]}
    for sibling, _ in siblings:
        matches = [
            out
            for member, out in programs
            if member == main[0].with_name(sibling.name) and out != main[1]
        ]
        if len(matches) > 1:
            raise CannotUpdate(f"{archive.name} has several copies of {sibling.name}")
        if matches:
            found[sibling] = matches[0]
    return found


def _ordered(path: Path, wanted: set[str]) -> list[str]:
    return sorted(wanted, key=lambda n: (n != path.name, n != assets.program_name(path.name)))


def _extract_program(open_member: Callable[[], IO[bytes] | None], out: Path, old: Program) -> bool:
    """Write a member to `out` if it is the same kind of program as `old`."""
    source = open_member()
    if source is None:
        return False
    with source:
        head = source.read(64)
        out.write_bytes(head)
        if binaryinfo.program(out) != old:
            out.unlink()
            return False
        written = len(head)
        with out.open("ab") as f:
            while chunk := source.read(1024 * 1024):
                written += len(chunk)
                if written > _MAX_PROGRAM:
                    raise CannotUpdate("the program in the archive is too large")
                f.write(chunk)
    return True


@contextmanager
def _members(archive: Path) -> Generator[list[Member]]:
    """The regular files in an archive; a single compressed file counts as one member."""
    name = archive.name.lower()
    try:
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                yield [
                    (PurePosixPath(i.filename), lambda i=i: z.open(i))
                    for i in z.infolist()
                    if not i.is_dir() and stat.S_IFMT(i.external_attr >> 16) in (0, stat.S_IFREG)
                ]
        elif ".tar." in name or name.endswith((".tgz", ".txz", ".tbz", ".tbz2")):
            with tarfile.open(archive) as t:
                yield [
                    (PurePosixPath(m.name), lambda m=m: t.extractfile(m))
                    for m in t.getmembers()
                    if m.isreg()
                ]
        else:
            opener = {".gz": gzip.open, ".xz": lzma.open, ".bz2": bz2.open}[archive.suffix.lower()]
            yield [(PurePosixPath(archive.stem), lambda: cast(IO[bytes], opener(archive, "rb")))]
    except (tarfile.TarError, zipfile.BadZipFile, lzma.LZMAError, EOFError) as exc:
        raise CannotUpdate(f"{archive.name} is damaged: {exc}") from exc
