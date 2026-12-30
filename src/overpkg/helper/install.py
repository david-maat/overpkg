"""Install downloaded releases, validating the inputs again in the root helper."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from contextlib import ExitStack, suppress
from pathlib import Path
from typing import BinaryIO

from overpkg.core.adapter import FileInstall
from overpkg.core.binaryinfo import file_identity, ordinary_executable

_SHA256_RE = re.compile(r"[0-9a-f]{64}")
_FILE_ID_RE = re.compile(r"\d+:\d+:-?\d+")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def deb_args(path: Path, sha256: str) -> list[str]:
    return ["install-deb", str(_absolute(path)), _digest(sha256)]


def files_args(files: Sequence[FileInstall]) -> list[str]:
    if not files:
        raise ValueError("no files to install")
    return [
        "install-files",
        *(
            value
            for f in files
            for value in (
                str(_absolute(f.source)),
                _digest(f.sha256),
                str(_absolute(f.old)),
                str(_absolute(f.target)),
                f.old_id,
            )
        ),
    ]


def _absolute(path: Path) -> Path:
    if path.anchor != "/" or path == Path("/") or ".." in path.parts:
        raise ValueError(f"path must be absolute and contain no parent traversal: {path}")
    return path


def _digest(sha256: str) -> str:
    if _SHA256_RE.fullmatch(sha256) is None:
        raise ValueError("invalid SHA-256 digest")
    return sha256


def _copy_verified(source: Path, sha256: str, out: BinaryIO) -> None:
    fd = os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(src.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("the downloaded file is not a regular file")
        remaining = info.st_size
        digest = hashlib.sha256()
        while remaining and (chunk := src.read(min(remaining, 1024 * 1024))):
            out.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining or src.read(1) or digest.hexdigest() != sha256:
            raise ValueError("the downloaded file was changed; nothing was installed")


def _open_directory(path: Path, *, privileged: bool) -> int:
    if not privileged:
        return os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    # Pin every component without following symlinks. A sticky ancestor such as /tmp
    # protects its root-owned child, but the destination directory itself must be private
    # to its administrator so even a previously planted name cannot be swapped.
    with ExitStack() as stack:
        current = Path("/")
        fd = os.open(current, _DIRECTORY_FLAGS)
        stack.callback(os.close, fd)
        for part in path.parts[1:]:
            current /= part
            fd = os.open(part, _DIRECTORY_FLAGS, dir_fd=fd)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.geteuid() and info.st_uid != 0:
                raise ValueError(f"{current} is not a trusted destination directory")
            if info.st_mode & 0o022 and (current == path or not info.st_mode & stat.S_ISVTX):
                raise ValueError(f"{current} is writable by other users")
        return os.dup(fd)


def _destination(f: FileInstall, directory: int, *, privileged: bool) -> os.stat_result:
    info = os.stat(f.old.name, dir_fd=directory, follow_symlinks=False)
    mode = info.st_mode
    if not ordinary_executable(info):
        raise ValueError(f"{f.old} is not an ordinary executable")
    if privileged and (info.st_uid != os.geteuid() or mode & 0o022):
        raise ValueError(f"{f.old} is not controlled by the installer")
    if file_identity(info) != f.old_id:
        raise ValueError(f"{f.old} changed since the update was planned")
    if f.old != f.target:
        try:
            os.stat(f.target.name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise ValueError(f"{f.target} already exists")
    return info


def _remove_stage(name: str, directory: int) -> None:
    with suppress(FileNotFoundError):
        os.unlink(name, dir_fd=directory)


def replace_files(files: Sequence[FileInstall], *, privileged: bool = False) -> None:
    """Stage verified copies, then replace the exact paths reviewed for installation."""
    paths: set[Path] = set()
    for f in files:
        for path in (f.source, f.old, f.target):
            _absolute(path)
        if f.old.parent != f.target.parent or {f.old, f.target} & paths:
            raise ValueError("replacement paths must be distinct and stay in the same directory")
        paths.update((f.old, f.target))
        _digest(f.sha256)
        if _FILE_ID_RE.fullmatch(f.old_id) is None:
            raise ValueError("invalid file identity")

    with ExitStack() as stack:
        staged: list[tuple[FileInstall, int, str]] = []
        directories: dict[Path, int] = {}
        for f in files:
            parent = f.old.parent
            if parent not in directories:
                directories[parent] = _open_directory(parent, privileged=privileged)
                stack.callback(os.close, directories[parent])
            directory = directories[parent]
            info = _destination(f, directory, privileged=privileged)
            name = ".overpkg-" + secrets.token_hex(16)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(name, flags, 0o600, dir_fd=directory)
            stack.callback(_remove_stage, name, directory)
            with os.fdopen(fd, "wb") as out:
                _copy_verified(f.source, f.sha256, out)
                if privileged:
                    os.fchown(out.fileno(), info.st_uid, info.st_gid)
                os.fchmod(out.fileno(), info.st_mode & 0o777)
                out.flush()
                os.fsync(out.fileno())
            staged.append((f, directory, name))

        for f, directory, _ in staged:
            _destination(f, directory, privileged=privileged)
        for f, directory, name in staged:
            _destination(f, directory, privileged=privileged)
            if f.old == f.target:
                os.replace(name, f.target.name, src_dir_fd=directory, dst_dir_fd=directory)
            else:
                # A hard link publishes the staged file atomically and fails if anything
                # already occupies the new name, including a directory or dangling symlink.
                os.link(name, f.target.name, src_dir_fd=directory, dst_dir_fd=directory)
                os.unlink(f.old.name, dir_fd=directory)


def _install_deb(path: Path, sha256: str, env: Mapping[str, str]) -> int:
    # _apt must be able to read the package, but only root can modify the staged copy.
    with tempfile.TemporaryDirectory(prefix="overpkg-", dir="/var/tmp") as tmp:
        directory = Path(tmp)
        deb = directory / "package.deb"
        with deb.open("xb") as out:
            _copy_verified(path, sha256, out)
            os.fchmod(out.fileno(), 0o644)
        directory.chmod(0o755)
        return subprocess.run(
            (
                "apt-get",
                "install",
                "-y",
                "--no-remove",
                "-o",
                "Dpkg::Options::=--force-confdef",
                "-o",
                "Dpkg::Options::=--force-confold",
                str(deb),
            ),
            env=env,
            stdin=subprocess.DEVNULL,
            check=False,
        ).returncode


def run(args: Sequence[str], env: Mapping[str, str]) -> int:
    """Run an install subcommand after the entry point has verified root and isolation."""
    try:
        match args:
            case ["install-deb", source, digest]:
                return _install_deb(_absolute(Path(source)), _digest(digest), env)
            case ["install-files", *values] if values and len(values) % 5 == 0:
                replace_files(
                    [
                        FileInstall(Path(src), digest, Path(old), Path(target), identity)
                        for src, digest, old, target, identity in (
                            values[i : i + 5] for i in range(0, len(values), 5)
                        )
                    ],
                    privileged=True,
                )
                return 0
            case _:
                raise ValueError("invalid release install request")
    except (OSError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
