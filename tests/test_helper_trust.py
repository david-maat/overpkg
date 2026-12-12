"""Tests for overpkg.helper.trust: refuse to run root code a non-root user can modify."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path

import pytest

from overpkg.helper import trust
from overpkg.helper.trust import (
    ALLOW_ENV,
    UntrustedHelperError,
    untrusted_reasons,
    verify_helper_trust,
    walk_files,
)

_DIR = stat.S_IFDIR | 0o755
_FILE = stat.S_IFREG | 0o644


def _fake_lstat(table: dict[str, tuple[int, int]]) -> trust.Lstat:
    """lstat over an in-memory tree: path -> (uid, mode). Unknown paths do not exist."""

    def lstat(path: str) -> os.stat_result:
        if path not in table:
            raise FileNotFoundError(path)
        uid, mode = table[path]
        return os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))

    return lstat


_SYSTEM: dict[str, tuple[int, int]] = {
    "/": (0, _DIR),
    "/usr": (0, _DIR),
    "/usr/bin": (0, _DIR),
    "/usr/bin/python3": (0, stat.S_IFREG | 0o755),
    "/usr/lib": (0, _DIR),
    "/usr/lib/python3": (0, _DIR),
    "/usr/lib/python3/dist-packages": (0, _DIR),
    "/usr/lib/python3/dist-packages/overpkg": (0, _DIR),
}


def test_root_owned_tree_is_trusted() -> None:
    paths = [Path("/usr/bin/python3"), Path("/usr/lib/python3/dist-packages/overpkg")]
    assert untrusted_reasons(paths, lstat=_fake_lstat(_SYSTEM)) == []


def test_user_owned_venv_is_refused() -> None:
    table = {
        **_SYSTEM,
        "/home": (0, _DIR),
        "/home/user": (1000, _DIR),
        "/home/user/venv": (1000, _DIR),
        "/home/user/venv/lib": (1000, _DIR),
    }
    reasons = untrusted_reasons([Path("/home/user/venv/lib")], lstat=_fake_lstat(table))
    assert "/home/user: owned by uid 1000, not root" in reasons
    assert "/home/user/venv/lib: owned by uid 1000, not root" in reasons


def test_group_writable_parent_is_refused() -> None:
    table = {**_SYSTEM, "/usr/lib/python3": (0, stat.S_IFDIR | 0o2775)}
    reasons = untrusted_reasons(
        [Path("/usr/lib/python3/dist-packages/overpkg")], lstat=_fake_lstat(table)
    )
    assert reasons == ["/usr/lib/python3: writable by group or others"]


def test_world_writable_pth_file_is_refused() -> None:
    table = {**_SYSTEM, "/usr/lib/python3/dist-packages/evil.pth": (0, _FILE | 0o002)}
    reasons = untrusted_reasons(
        [Path("/usr/lib/python3/dist-packages/evil.pth")], lstat=_fake_lstat(table)
    )
    assert reasons == ["/usr/lib/python3/dist-packages/evil.pth: writable by group or others"]


def test_missing_path_checks_its_existing_parents() -> None:
    table = {**_SYSTEM, "/opt": (1000, _DIR)}
    reasons = untrusted_reasons([Path("/opt/not/yet/created")], lstat=_fake_lstat(table))
    assert reasons == ["/opt: owned by uid 1000, not root"]


def test_verify_raises_with_install_advice() -> None:
    with pytest.raises(UntrustedHelperError) as info:
        verify_helper_trust(
            "/home/user/venv/bin/python",
            environ={},
            lstat=_fake_lstat({"/": (0, _DIR), "/home": (1000, _DIR)}),
            paths=lambda py: [Path(py)],
        )
    message = str(info.value)
    assert "/home: owned by uid 1000" in message
    assert "system-wide" in message
    assert ALLOW_ENV in message


def test_verify_opt_out_warns_instead() -> None:
    warnings: list[str] = []
    verify_helper_trust(
        "/home/user/venv/bin/python",
        environ={ALLOW_ENV: "1"},
        lstat=_fake_lstat({"/": (0, _DIR), "/home": (1000, _DIR)}),
        paths=lambda py: [Path(py)],
        warn=warnings.append,
    )
    assert len(warnings) == 1
    assert "WARNING" in warnings[0]
    assert "gain root" in warnings[0]


def test_verify_passes_silently_when_trusted() -> None:
    warnings: list[str] = []
    verify_helper_trust(
        "/usr/bin/python3",
        environ={},
        lstat=_fake_lstat(_SYSTEM),
        paths=lambda py: [Path(py)],
        warn=warnings.append,
    )
    assert warnings == []


def test_helper_paths_cover_interpreter_and_package() -> None:
    import overpkg

    paths = trust.helper_paths(sys.executable)
    assert Path(sys.executable) in paths
    assert Path(os.path.realpath(sys.executable)) in paths
    assert Path(next(iter(overpkg.__path__))) in paths


def test_this_dev_checkout_is_untrusted() -> None:
    """The test venv is user-owned: the real checker must refuse it (unless run as root)."""
    if os.geteuid() == 0:
        pytest.skip("running as root")
    with pytest.raises(UntrustedHelperError):
        verify_helper_trust(sys.executable, environ={})


def test_helper_imports_only_stdlib() -> None:
    """The root helper must not import third-party packages (smaller root attack surface)."""
    code = (
        "import sys\n"
        "before = set(sys.modules)\n"
        "import overpkg.helper.__main__\n"
        "std = set(sys.stdlib_module_names) | {n.split('.')[0] for n in before}\n"
        "bad = sorted({n.split('.')[0] for n in sys.modules} - std - {'overpkg'})\n"
        "print(','.join(bad))\n"
    )
    out = subprocess.run(
        [sys.executable, "-I", "-c", code], capture_output=True, text=True, check=True
    )
    assert out.stdout.strip() == ""


def _rooted_lstat(
    root: Path,
    *,
    uids: Mapping[Path, int] | None = None,
) -> trust.Lstat:
    """Wrap real `os.lstat` so `root` and its parents appear root-owned and safe,
    while preserving real file types and permission bits under `root`.
    """
    uid_map = {str(p): uid for p, uid in (uids or {}).items()}
    root_norm = Path(os.path.normpath(root.absolute()))
    ancestors = {str(root_norm), *(str(p) for p in root_norm.parents)}

    def lstat(path: str) -> os.stat_result:
        st = os.lstat(path)
        mode = st.st_mode
        if path in ancestors and not stat.S_ISLNK(mode):
            mode &= ~(stat.S_IWGRP | stat.S_IWOTH)
        uid = uid_map.get(path, 0)
        return os.stat_result(
            (mode, st.st_ino, st.st_dev, st.st_nlink, uid, 0, st.st_size, 0, 0, 0)
        )

    return lstat


def _mkdir(path: Path, mode: int = 0o755) -> Path:
    """Create `path` and set exact permissions regardless of process umask."""
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(mode)
    return path


def _touch(path: Path, text: str = "", mode: int = 0o644) -> Path:
    """Write `path` and set exact permissions regardless of process umask."""
    path.write_text(text, encoding="utf-8")
    path.chmod(mode)
    return path


def _build_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Create a clean site-packages + overpkg tree with root-safe permissions."""
    site_pkg = _mkdir(tmp_path / "site-packages")
    pkg = _mkdir(site_pkg / "overpkg")
    core = _mkdir(pkg / "core")
    adapters = _mkdir(core / "adapters")
    pycache = _mkdir(adapters / "__pycache__")
    _touch(pkg / "__init__.py")
    _touch(core / "__init__.py")
    _touch(adapters / "__init__.py")
    apt_py = _touch(adapters / "apt.py")
    _touch(pycache / "apt.cpython-313.pyc")
    _touch(site_pkg / "ext.cpython-313-x86_64-linux-gnu.so")
    _touch(site_pkg / "site.pth")
    return site_pkg, pkg, apt_py


def test_all_root_tree_passes(tmp_path: Path) -> None:
    """A root-owned, non-group/other-writable import tree passes both walk and verify."""
    site_pkg, pkg, _ = _build_tree(tmp_path)
    py_bin = _touch(tmp_path / "python3", mode=0o755)
    lstat = _rooted_lstat(tmp_path)

    walked = list(walk_files([py_bin, site_pkg, pkg], lstat=lstat))
    assert untrusted_reasons([py_bin, site_pkg, pkg, *walked], lstat=lstat) == []

    warnings: list[str] = []
    verify_helper_trust(
        str(py_bin),
        environ={},
        lstat=lstat,
        paths=lambda _: [py_bin, site_pkg, pkg],
        warn=warnings.append,
    )
    assert warnings == []


def test_root_dir_with_group_writable_file_is_reported(tmp_path: Path) -> None:
    """A group-writable module or `.pyc` inside a root-owned directory is refused."""
    site_pkg, pkg, apt_py = _build_tree(tmp_path)
    apt_py.chmod(0o664)
    pyc = apt_py.parent / "__pycache__" / "apt.cpython-313.pyc"
    pyc.chmod(0o664)
    lstat = _rooted_lstat(tmp_path)

    reasons = untrusted_reasons(walk_files([site_pkg, pkg], lstat=lstat), lstat=lstat)
    assert f"{apt_py}: writable by group or others" in reasons
    assert f"{pyc}: writable by group or others" in reasons

    with pytest.raises(UntrustedHelperError) as info:
        verify_helper_trust(
            str(tmp_path / "python3"),
            environ={},
            lstat=lstat,
            paths=lambda _: [site_pkg, pkg],
        )
    assert f"{apt_py}: writable by group or others" in str(info.value)


def test_root_dir_with_user_owned_file_is_reported(tmp_path: Path) -> None:
    """A user-owned module inside a root-owned directory is refused."""
    site_pkg, pkg, apt_py = _build_tree(tmp_path)
    lstat = _rooted_lstat(tmp_path, uids={apt_py: 1000})

    reasons = untrusted_reasons(walk_files([site_pkg, pkg], lstat=lstat), lstat=lstat)
    assert reasons == [f"{apt_py}: owned by uid 1000, not root"]

    with pytest.raises(UntrustedHelperError) as info:
        verify_helper_trust(
            str(tmp_path / "python3"),
            environ={},
            lstat=lstat,
            paths=lambda _: [site_pkg, pkg],
        )
    assert f"{apt_py}: owned by uid 1000, not root" in str(info.value)


def test_symlink_to_user_owned_target_is_reported(tmp_path: Path) -> None:
    """A symlink inside a root-owned dir pointing at user-owned code is refused."""
    site_pkg, pkg, _ = _build_tree(tmp_path)
    user_dir = _mkdir(tmp_path / "user")
    evil_target = _touch(user_dir / "evil.py")
    link = pkg / "evil.py"
    link.symlink_to(evil_target)
    dangling_target = user_dir / "future.py"
    dangling_link = site_pkg / "future.py"
    dangling_link.symlink_to(dangling_target)

    lstat = _rooted_lstat(tmp_path, uids={user_dir: 1000, evil_target: 1000})

    reasons = untrusted_reasons(walk_files([site_pkg, pkg], lstat=lstat), lstat=lstat)
    assert f"{evil_target}: owned by uid 1000, not root" in reasons
    assert f"{user_dir}: owned by uid 1000, not root" in reasons

    # Dangling symlink into a user-owned directory must also be caught via parent chain.
    dangling_reasons = untrusted_reasons([dangling_link], lstat=lstat)
    assert f"{user_dir}: owned by uid 1000, not root" in dangling_reasons


def test_symlink_to_root_owned_target_is_trusted(tmp_path: Path) -> None:
    """A symlink whose resolved target and parent chain are root-owned is accepted."""
    site_pkg, pkg, _ = _build_tree(tmp_path)
    etc_dir = _mkdir(tmp_path / "etc_python")
    real_mod = _touch(etc_dir / "sitecustomize.py")
    (site_pkg / "sitecustomize.py").symlink_to(real_mod)
    (pkg / "linked.py").symlink_to(real_mod)

    lstat = _rooted_lstat(tmp_path)

    assert untrusted_reasons(walk_files([site_pkg, pkg], lstat=lstat), lstat=lstat) == []
    verify_helper_trust(
        str(tmp_path / "python3"),
        environ={},
        lstat=lstat,
        paths=lambda _: [site_pkg, pkg],
    )


def test_walk_files_real_overpkg_returns_trust_py() -> None:
    """Calling real `walk_files` on this venv's overpkg package finds `trust.py`."""
    import overpkg

    pkg_dir = Path(next(iter(overpkg.__path__)))
    found = set(walk_files([pkg_dir]))
    expected = Path(os.path.normpath(Path(trust.__file__).absolute()))
    assert expected in found


def test_walk_files_filters_sys_path_and_supports_injected_listdir(tmp_path: Path) -> None:
    """Non-overpkg dirs yield only importable files/package dirs; overpkg yields everything."""
    site_pkg, pkg, apt_py = _build_tree(tmp_path)
    readme = _touch(site_pkg / "README.md")
    dist_info = _mkdir(site_pkg / "foo-1.0.dist-info")
    dist_py = _touch(dist_info / "ignored.py")
    overpkg_data = _touch(pkg / "data.json")

    found = set(walk_files([site_pkg, pkg]))
    assert apt_py in found
    assert (apt_py.parent / "__pycache__" / "apt.cpython-313.pyc") in found
    assert (site_pkg / "ext.cpython-313-x86_64-linux-gnu.so") in found
    assert (site_pkg / "site.pth") in found
    assert overpkg_data in found
    assert readme not in found
    assert dist_py not in found

    # Injectable listdir works purely in-memory without touching the real filesystem.
    tree: dict[str, tuple[int, int]] = {
        "/": (0, _DIR),
        "/usr": (0, _DIR),
        "/usr/lib": (0, _DIR),
        "/usr/lib/site": (0, _DIR),
        "/usr/lib/site/mod.py": (0, _FILE),
        "/usr/lib/site/notes.txt": (0, _FILE),
        "/usr/lib/site/overpkg": (0, _DIR),
        "/usr/lib/site/overpkg/extra.txt": (0, _FILE),
    }
    children: dict[str, list[str]] = {
        "/usr/lib/site": ["mod.py", "notes.txt", "overpkg"],
        "/usr/lib/site/overpkg": ["extra.txt"],
    }
    mem_found = list(
        walk_files(
            [Path("/usr/lib/site")],
            lstat=_fake_lstat(tree),
            listdir=lambda d: children.get(d, []),
        )
    )
    assert Path("/usr/lib/site/mod.py") in mem_found
    assert Path("/usr/lib/site/overpkg/extra.txt") in mem_found
    assert Path("/usr/lib/site/notes.txt") not in mem_found


def test_verify_helper_trust_uses_injected_walk() -> None:
    """`verify_helper_trust` checks paths returned by its injectable `walk` without real I/O."""
    bad_file = Path("/usr/lib/python3/dist-packages/overpkg/apt.py")
    table = {**_SYSTEM, str(bad_file): (1000, _FILE)}

    with pytest.raises(UntrustedHelperError) as info:
        verify_helper_trust(
            "/usr/bin/python3",
            environ={},
            lstat=_fake_lstat(table),
            paths=lambda py: [Path(py), Path("/usr/lib/python3/dist-packages/overpkg")],
            walk=lambda _dirs: [bad_file],
        )
    assert f"{bad_file}: owned by uid 1000, not root" in str(info.value)

    warnings: list[str] = []
    verify_helper_trust(
        "/usr/bin/python3",
        environ={ALLOW_ENV: "1"},
        lstat=_fake_lstat(table),
        paths=lambda py: [Path(py), Path("/usr/lib/python3/dist-packages/overpkg")],
        walk=lambda _dirs: [bad_file],
        warn=warnings.append,
    )
    assert len(warnings) == 1
    assert f"{bad_file}: owned by uid 1000, not root" in warnings[0]


def test_symlinked_package_dir_is_walked_into(tmp_path):
    """site-packages/foo -> /opt/foo: the files inside the target are checked too."""
    from overpkg.helper.trust import walk_files

    site = tmp_path / "site-packages"
    target = tmp_path / "opt-foo"
    site.mkdir()
    target.mkdir()
    (target / "__init__.py").write_text("")
    (target / "evil.py").write_text("")
    (site / "foo").symlink_to(target, target_is_directory=True)
    walked = {p.name for p in walk_files([site])}
    assert "evil.py" in walked


def test_too_deep_import_tree_is_reported_untrusted(tmp_path, monkeypatch):
    import overpkg.helper.trust as trust

    monkeypatch.setattr(trust, "_MAX_WALK_DEPTH", 2)
    root = tmp_path / "site-packages"
    (root / "a" / "b" / "c").mkdir(parents=True)
    for d in (root / "a", root / "a" / "b", root / "a" / "b" / "c"):
        (d / "__init__.py").write_text("")
    import pytest

    with pytest.raises(trust.WalkTooDeep):
        list(trust.walk_files([root]))
