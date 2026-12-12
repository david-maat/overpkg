"""Refuse to launch the root helper from code that a non-root user could have changed.

The helper runs as `sudo|pkexec <python> -I -m overpkg.helper`. `-I` drops user
site-packages, `PYTHON*` variables and the working directory from `sys.path`, but root
still imports whatever lives in the interpreter's own prefix: a virtualenv's
site-packages, `.pth` files there, or an editable `overpkg` checkout. If any of those is
writable by the invoking user (or anyone but root), every user-level process could plant
code that runs as root the next time the user types their password.

So before spawning, the client checks that the interpreter, every directory root's
interpreter will import from, every `.pth` file in them, the `overpkg` package tree, and
every importable module/bytecode/extension/symlink inside those directories (plus symlink
targets) are owned by root and not writable by group or others, walking each path's
parents up to `/`. Development checkouts can opt out with
`OVERPKG_ALLOW_UNTRUSTED_HELPER=1`, which prints a loud warning.
"""

from __future__ import annotations

import itertools
import os
import site
import stat
import sys
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

import overpkg

ALLOW_ENV = "OVERPKG_ALLOW_UNTRUSTED_HELPER"

_IMPORT_SUFFIXES = (".py", ".pyc", ".so", ".pth")
_MAX_WALK_DEPTH = 32

type Lstat = Callable[[str], os.stat_result]
type Listdir = Callable[[str], Iterable[str]]
type Realpath = Callable[[str], str]
type Walk = Callable[[Iterable[Path]], Iterable[Path]]


class UntrustedHelperError(PermissionError):
    """The helper's code could be modified by a non-root user; launching it is refused."""


def helper_paths(python: str) -> list[Path]:
    """Paths whose contents decide what root executes and imports for the helper.

    Uses this process's import path, which is the one `python -I` gets as root when
    `python` is this interpreter: minus the user site and the working directory (which
    `-I` drops), plus the `overpkg` package directory and any `.pth` files.
    """
    paths: list[Path] = [Path(python), Path(os.path.realpath(python))]
    user_site = site.getusersitepackages() if site.ENABLE_USER_SITE else None
    for entry in sys.path:
        if not entry or entry == user_site or not Path(entry).is_absolute():
            continue
        paths.append(Path(entry))
    for pkg_dir in overpkg.__path__:
        paths.append(Path(pkg_dir))
        paths.append(Path(os.path.realpath(pkg_dir)))
    for d in [*site.getsitepackages(), *sys.path]:
        if d and Path(d).is_absolute() and d != user_site:
            paths.extend(_pth_files(Path(d)))
    return list(dict.fromkeys(paths))


def _pth_files(directory: Path) -> list[Path]:
    try:
        return sorted(p for p in directory.iterdir() if p.suffix == ".pth")
    except OSError:
        return []


def _scandir_names(path: str) -> list[str]:
    """List entry names in `path` via `os.scandir` without reading file contents."""
    with os.scandir(path) as entries:
        return [entry.name for entry in entries]


def _overpkg_dirs() -> frozenset[str]:
    """Normalized paths of the installed `overpkg` package directories."""
    dirs: set[str] = set()
    for p in overpkg.__path__:
        dirs.add(os.path.normpath(Path(p).absolute()))
        dirs.add(os.path.normpath(os.path.realpath(p)))
    return frozenset(dirs)


def _is_package_dir_name(name: str) -> bool:
    """Whether a directory name can be imported as a package or holds bytecode."""
    return name == "__pycache__" or name.isidentifier()


def _is_importable_name(name: str) -> bool:
    """Whether a file name can be imported or executed as a `.pth` hook."""
    return name.endswith(_IMPORT_SUFFIXES)


def _resolve_walk_root(
    raw: Path,
    pkg_dirs: frozenset[str],
    *,
    lstat: Lstat,
    realpath: Realpath,
) -> tuple[Path, bool] | None:
    """Return `(directory, full_recursive)` if `raw` is (or links to) a directory."""
    root = Path(os.path.normpath(raw.absolute()))
    key = str(root)
    full = key in pkg_dirs or root.name == "overpkg"
    try:
        st = lstat(key)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode):
        try:
            resolved = os.path.normpath(realpath(key))
        except OSError:
            return None
        if resolved == key:
            return None
        try:
            st = lstat(resolved)
        except OSError:
            return None
        root = Path(resolved)
        full = full or resolved in pkg_dirs or root.name == "overpkg"
    if not stat.S_ISDIR(st.st_mode):
        return None
    return root, full


class WalkTooDeep(Exception):
    """The import tree is deeper than the walk checks; its deeper files are unverified."""


def walk_files(
    dirs: Iterable[Path],
    *,
    lstat: Lstat = os.lstat,
    listdir: Listdir = _scandir_names,
    realpath: Realpath = os.path.realpath,
) -> Iterator[Path]:
    """Yield every importable file, symlink, and directory under `dirs`.

    `overpkg` package directories are walked fully recursively; other import-path
    directories (stdlib, site-packages) are walked recursively for `*.py`, `*.pyc`,
    `*.so`, `*.pth` files, `__pycache__`, and package directories. Symlinks inside
    walked directories are yielded rather than traversed so callers can verify their
    targets without risking cycles.
    """
    pkg_dirs = _overpkg_dirs()
    seen_full: set[str] = set()
    seen_filtered: set[str] = set()

    for raw in dirs:
        resolved = _resolve_walk_root(raw, pkg_dirs, lstat=lstat, realpath=realpath)
        if resolved is None:
            continue
        root, root_full = resolved
        stack: list[tuple[Path, int, bool]] = [(root, 0, root_full)]
        while stack:
            cur, depth, full = stack.pop()
            cur_key = str(cur)
            if cur_key in seen_full or (not full and cur_key in seen_filtered):
                continue
            (seen_full if full else seen_filtered).add(cur_key)
            yield cur
            if depth >= _MAX_WALK_DEPTH:
                raise WalkTooDeep(
                    f"{cur_key}: deeper than {_MAX_WALK_DEPTH} directory levels, not verified"
                )
            try:
                names = sorted(listdir(cur_key))
            except OSError:
                continue
            subdirs: list[tuple[Path, int, bool]] = []
            for name in names:
                child = cur / name
                child_key = str(child)
                try:
                    cst = lstat(child_key)
                except FileNotFoundError:
                    continue
                except OSError:
                    yield child
                    continue
                mode = cst.st_mode
                if stat.S_ISLNK(mode):
                    if full or _is_importable_name(name) or _is_package_dir_name(name):
                        yield child
                        # A symlinked directory is imported from too: walk its target.
                        target = Path(realpath(child_key))
                        try:
                            tst = lstat(str(target))
                        except OSError:
                            continue
                        if stat.S_ISDIR(tst.st_mode):
                            subdirs.append((target, depth + 1, full))
                elif stat.S_ISDIR(mode):
                    child_full = full or child_key in pkg_dirs or name == "overpkg"
                    if child_full or _is_package_dir_name(name):
                        subdirs.append((child, depth + 1, child_full))
                elif full or _is_importable_name(name):
                    yield child
            stack.extend(reversed(subdirs))


def untrusted_reasons(
    paths: Iterable[Path],
    *,
    lstat: Lstat = os.lstat,
    realpath: Realpath = os.path.realpath,
) -> list[str]:
    """Check every path, its parent chain up to `/`, and any resolved symlink targets.

    Every existing component must be owned by root (uid 0) and not group/other-writable.
    Symlinks are resolved via `realpath` and their resolved target and its parent chain
    are checked too. Returns one human-readable reason per offending component,
    deduplicated.
    """
    reasons: dict[str, None] = {}
    checked: set[str] = set()
    pending: deque[Path] = deque(paths)
    while pending:
        path = pending.popleft()
        for component in _chain(path):
            key = str(component)
            if key in checked:
                break
            checked.add(key)
            try:
                st = lstat(key)
            except FileNotFoundError:
                continue
            except OSError as exc:
                reasons[f"{key}: cannot stat ({exc.strerror or exc})"] = None
                continue
            if stat.S_ISLNK(st.st_mode):
                try:
                    target = realpath(key)
                except OSError as exc:
                    reasons[f"{key}: cannot resolve symlink ({exc.strerror or exc})"] = None
                    continue
                if target not in checked:
                    pending.append(Path(target))
                continue
            if st.st_uid != 0:
                reasons[f"{key}: owned by uid {st.st_uid}, not root"] = None
            elif st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                reasons[f"{key}: writable by group or others"] = None
    return list(reasons)


def _chain(path: Path) -> list[Path]:
    """`path` and all its parents, from the path itself up to `/`."""
    p = Path(os.path.normpath(path.absolute()))
    return [p, *p.parents]


def verify_helper_trust(
    python: str,
    *,
    environ: Mapping[str, str] = os.environ,
    lstat: Lstat = os.lstat,
    paths: Callable[[str], list[Path]] = helper_paths,
    walk: Walk | None = None,
    warn: Callable[[str], None] | None = None,
) -> None:
    """Raise UntrustedHelperError unless the helper's code is root-controlled.

    With `OVERPKG_ALLOW_UNTRUSTED_HELPER=1` the problems are printed as a warning instead.
    """
    root_paths = paths(python)
    walked = walk(root_paths) if walk is not None else walk_files(root_paths, lstat=lstat)
    try:
        reasons = untrusted_reasons(itertools.chain(root_paths, walked), lstat=lstat)
    except WalkTooDeep as exc:
        reasons = [str(exc)]
    if not reasons:
        return
    shown = "\n".join(f"  - {r}" for r in reasons[:10])
    more = f"\n  ... and {len(reasons) - 10} more" if len(reasons) > 10 else ""
    if environ.get(ALLOW_ENV) == "1":
        message = (
            "WARNING: overpkg is running the root helper from files a non-root user can "
            f"modify ({ALLOW_ENV}=1). Any program running as you could gain root:\n"
            f"{shown}{more}"
        )
        (warn or _stderr)(message)
        return
    raise UntrustedHelperError(
        "refusing to run the root helper: overpkg is installed where a non-root user can "
        f"change the code root would run:\n{shown}{more}\n"
        "Install overpkg system-wide and root-owned (for example "
        "`sudo pip install --prefix /usr/local overpkg` or a distribution package; a .deb "
        f"with a polkit policy is planned for v0.4). For development only, set {ALLOW_ENV}=1."
    )


def _stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
