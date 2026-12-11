from __future__ import annotations

import os
from dataclasses import replace
from pathlib import Path

import pytest

from overpkg.core import pathres
from overpkg.core.models import Executable, Installed, PathResolution
from tests.fakes import pkg


def _make_file(path: Path, *, executable: bool = True) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755 if executable else 0o644)
    return path


def _pkg_with_bins(name: str, manager: str, *bins: Path, version: str = "1.0") -> Installed:
    return replace(pkg(name, manager=manager, version=version), binaries=tuple(bins))


def test_resolve_all_orders_commands_and_candidates_by_path(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d3 = tmp_path / "d3"

    z1 = _make_file(d1 / "zeta")
    z2 = _make_file(d2 / "zeta")
    z3 = _make_file(d3 / "zeta")
    a2 = _make_file(d2 / "alpha")
    a3 = _make_file(d3 / "alpha")
    _make_file(d1 / "unique")

    res = pathres.resolve_all([], [str(d1), str(d2), str(d3)])

    assert [r.command for r in res] == ["alpha", "zeta"]
    assert res[0] == PathResolution(
        command="alpha",
        winner=Executable(path=a2, target=a2.resolve(), owner=None),
        shadowed=(Executable(path=a3, target=a3.resolve(), owner=None),),
        context="invoking-env",
    )
    assert res[1] == PathResolution(
        command="zeta",
        winner=Executable(path=z1, target=z1.resolve(), owner=None),
        shadowed=(
            Executable(path=z2, target=z2.resolve(), owner=None),
            Executable(path=z3, target=z3.resolve(), owner=None),
        ),
        context="invoking-env",
    )


def test_ignores_non_executable_files_subdirs_and_broken_symlinks(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"

    # Non-executable file in d1, executable in d2 -> only 1 candidate
    _make_file(d1 / "tool", executable=False)
    exec_tool = _make_file(d2 / "tool", executable=True)

    # Subdirectory (which is +x by default) in d1, executable in d2 -> only 1 candidate
    (d1 / "sub").mkdir(parents=True)
    exec_sub = _make_file(d2 / "sub", executable=True)

    # Broken symlink in d1, executable in d2 -> only 1 candidate
    (d1 / "broken").symlink_to(tmp_path / "does-not-exist")
    exec_broken = _make_file(d2 / "broken", executable=True)

    # Symlink to a non-executable file in d1, executable in d2 -> only 1 candidate
    nonexec_target = _make_file(tmp_path / "lib" / "nonexec", executable=False)
    (d1 / "symnonexec").symlink_to(nonexec_target)
    exec_symnonexec = _make_file(d2 / "symnonexec", executable=True)

    # Symlink to a directory in d1, executable in d2 -> only 1 candidate
    (d1 / "symdir").symlink_to(d1 / "sub")
    _make_file(d2 / "symdir", executable=True)

    # Symlink loop in d1, executable in d2 -> only 1 candidate
    (d1 / "loop_a").symlink_to(d1 / "loop_b")
    (d1 / "loop_b").symlink_to(d1 / "loop_a")
    _make_file(d2 / "loop_a", executable=True)

    entries = [str(d1), str(d2)]
    assert pathres.resolve_all([], entries) == []

    for name, expected in [
        ("tool", exec_tool),
        ("sub", exec_sub),
        ("broken", exec_broken),
        ("symnonexec", exec_symnonexec),
    ]:
        r = pathres.resolve(name, [], entries)
        assert r is not None
        assert r.winner.path == expected
        assert r.shadowed == ()


def test_merged_usr_symlinked_directory_dedupes(tmp_path: Path) -> None:
    usr_bin = tmp_path / "usr" / "bin"
    bin_link = tmp_path / "bin"
    local_bin = tmp_path / "usr" / "local" / "bin"

    real_ls = _make_file(usr_bin / "ls")
    real_rg = _make_file(usr_bin / "rg")
    local_rg = _make_file(local_bin / "rg")
    bin_link.symlink_to(usr_bin)

    entries = [str(bin_link), str(usr_bin), str(local_bin)]
    # ls appears in both /bin and /usr/bin, which resolve to the same target -> not a duplicate.
    # rg appears in /bin, /usr/bin (deduped), and /usr/local/bin -> 2 candidates.
    res = pathres.resolve_all([], entries)
    assert len(res) == 1
    rg_res = res[0]
    assert rg_res.command == "rg"
    assert rg_res.winner.path == bin_link / "rg"
    assert rg_res.winner.target == real_rg.resolve()
    assert len(rg_res.shadowed) == 1
    assert rg_res.shadowed[0].path == local_rg
    assert rg_res.shadowed[0].target == local_rg.resolve()

    ls_res = pathres.resolve("ls", [], entries)
    assert ls_res is not None
    assert ls_res.winner.path == bin_link / "ls"
    assert ls_res.winner.target == real_ls.resolve()
    assert ls_res.shadowed == ()


def test_file_symlink_between_path_dirs_dedupes(tmp_path: Path) -> None:
    local_bin = tmp_path / "local" / "bin"
    cargo_bin = tmp_path / "cargo" / "bin"
    usr_bin = tmp_path / "usr" / "bin"

    cargo_fd = _make_file(cargo_bin / "fd")
    local_bin.mkdir(parents=True)
    local_fd = local_bin / "fd"
    local_fd.symlink_to(cargo_fd)

    # Single install exposed in two PATH dirs via file symlink -> not a duplicate
    assert pathres.resolve_all([], [str(local_bin), str(cargo_bin)]) == []

    # Resolving keeps the first PATH entry's path and the resolved target
    single = pathres.resolve("fd", [], [str(local_bin), str(cargo_bin)])
    assert single is not None
    assert single.winner.path == local_fd
    assert single.winner.target == cargo_fd.resolve()
    assert single.shadowed == ()

    # Adding a genuinely separate copy in usr/bin yields 2 candidates, not 3
    usr_fd = _make_file(usr_bin / "fd")
    both = pathres.resolve_all([], [str(local_bin), str(cargo_bin), str(usr_bin)])
    assert len(both) == 1
    assert both[0].winner.path == local_fd
    assert both[0].winner.target == cargo_fd.resolve()
    assert [e.path for e in both[0].shadowed] == [usr_fd]


def test_owner_matching_direct_resolved_unowned_and_first_wins(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d3 = tmp_path / "d3"
    cellar = tmp_path / "cellar"

    # d1/rg is a symlink to cellar/rg; package reports the cellar target (resolved match)
    cellar_rg = _make_file(cellar / "rg")
    d1.mkdir(parents=True)
    d1_rg = d1 / "rg"
    d1_rg.symlink_to(cellar_rg)

    # d2/rg is a regular file claimed by two packages -> first in iterable wins
    d2_rg = _make_file(d2 / "rg")

    # d3/rg is unowned
    d3_rg = _make_file(d3 / "rg")

    # Also test direct-path match via symlink when package lists the symlink itself
    d1_bat = d1 / "bat"
    cellar_bat = _make_file(cellar / "bat")
    d1_bat.symlink_to(cellar_bat)
    d2_bat = _make_file(d2 / "bat")

    p_cargo = _pkg_with_bins("ripgrep", "cargo", cellar_rg, version="14.1")
    p_apt_first = _pkg_with_bins("ripgrep", "apt", d2_rg, version="13.0")
    p_apt_second = _pkg_with_bins("ripgrep-dup", "localbin", d2_rg, version="13.0")
    p_bat_direct = _pkg_with_bins("bat", "pipx", d1_bat, version="0.24")
    p_bat_other = _pkg_with_bins("bat", "apt", d2_bat, version="0.23")

    packages = (p for p in [p_cargo, p_apt_first, p_apt_second, p_bat_direct, p_bat_other])
    res = pathres.resolve_all(packages, [str(d1), str(d2), str(d3)])

    by_cmd = {r.command: r for r in res}
    assert set(by_cmd) == {"bat", "rg"}

    rg = by_cmd["rg"]
    assert rg.winner == Executable(path=d1_rg, target=cellar_rg.resolve(), owner=p_cargo)
    assert rg.shadowed == (
        Executable(path=d2_rg, target=d2_rg.resolve(), owner=p_apt_first),
        Executable(path=d3_rg, target=d3_rg.resolve(), owner=None),
    )

    bat = by_cmd["bat"]
    assert bat.winner == Executable(path=d1_bat, target=cellar_bat.resolve(), owner=p_bat_direct)
    assert bat.shadowed == (Executable(path=d2_bat, target=d2_bat.resolve(), owner=p_bat_other),)


def test_owner_direct_path_takes_precedence_over_target_owner(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    real = _make_file(tmp_path / "opt" / "tool")
    d1.mkdir(parents=True)
    link = d1 / "tool"
    link.symlink_to(real)

    p_target = _pkg_with_bins("tool-real", "cargo", real)
    p_link = _pkg_with_bins("tool-link", "localbin", link)

    # Even though p_target comes first, p_link directly owns `link`, and `index.get(path)` runs
    # before `index.get(target)`.
    r = pathres.resolve("tool", [p_target, p_link], [str(d1)])
    assert r is not None
    assert r.winner.owner == p_link


def test_owner_index_handles_missing_and_cyclic_binary_paths(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    tool = _make_file(d1 / "tool")
    loop_a = tmp_path / "loop_a"
    loop_b = tmp_path / "loop_b"
    loop_a.symlink_to(loop_b)
    loop_b.symlink_to(loop_a)

    p = _pkg_with_bins("tool", "cargo", tmp_path / "nonexistent", loop_a, tool)
    r = pathres.resolve("tool", [p], [str(d1)])
    assert r is not None
    assert r.winner.owner == p


def test_resolve_single_candidate_and_not_found(tmp_path: Path) -> None:
    d1 = tmp_path / "d1"
    only = _make_file(d1 / "solo")
    p = _pkg_with_bins("solo", "cargo", only)

    found = pathres.resolve("solo", [p], [str(d1)])
    assert found == PathResolution(
        command="solo",
        winner=Executable(path=only, target=only.resolve(), owner=p),
        shadowed=(),
        context="invoking-env",
    )

    assert pathres.resolve("missing", [p], [str(d1)]) is None
    assert pathres.resolve("", [p], [str(d1)]) is None
    assert pathres.resolve(".", [p], [str(d1)]) is None
    assert pathres.resolve("..", [p], [str(d1)]) is None
    assert pathres.resolve("d1/solo", [p], [str(d1)]) is None
    assert pathres.resolve("solo\x00x", [p], [str(d1)]) is None


def test_skips_missing_and_unreadable_entries_and_resolves_relative_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Relative entries resolve against the cwd, as the invoking shell would
    monkeypatch.chdir(tmp_path)
    rel_dir = tmp_path / "relbin"
    _make_file(rel_dir / "cmd")

    good1 = tmp_path / "good1"
    good2 = tmp_path / "good2"
    g1_cmd = _make_file(good1 / "cmd")
    g2_cmd = _make_file(good2 / "cmd")

    regular_file = _make_file(tmp_path / "notadir")
    unreadable = tmp_path / "unreadable"
    _make_file(unreadable / "cmd")

    entries = [
        "",
        ".",
        "relbin",
        str(tmp_path / "does-not-exist"),
        str(regular_file),
        str(unreadable),
        str(good1),
        str(good2),
    ]

    if os.geteuid() != 0:
        unreadable.chmod(0o000)
    try:
        res = pathres.resolve_all([], entries)
        if os.geteuid() != 0:
            assert len(res) == 1
            assert res[0].winner.path == rel_dir / "cmd"
            assert [e.path for e in res[0].shadowed] == [g1_cmd, g2_cmd]

            single = pathres.resolve("cmd", [], entries)
            assert single is not None
            assert single.winner.path == rel_dir / "cmd"
            assert [e.path for e in single.shadowed] == [g1_cmd, g2_cmd]
    finally:
        unreadable.chmod(0o755)


def test_defaults_to_search_path_and_empty_entries_does_not_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    c1 = _make_file(d1 / "dup")
    c2 = _make_file(d2 / "dup")
    monkeypatch.setenv("PATH", f"{d1}{os.pathsep}{d2}")

    # Default path_entries=None uses search_path()
    all_res = pathres.resolve_all([])
    assert len(all_res) == 1
    assert all_res[0].command == "dup"
    assert all_res[0].winner.path == c1
    assert [e.path for e in all_res[0].shadowed] == [c2]

    one_res = pathres.resolve("dup", [])
    assert one_res == all_res[0]

    # Explicit empty sequence does not fall back to PATH
    assert pathres.resolve_all([], []) == []
    assert pathres.resolve("dup", [], []) is None


def test_exact_claim_beats_claim_through_symlink(tmp_path: Path) -> None:
    from dataclasses import replace

    from tests.fakes import pkg

    bindir = tmp_path / "bin"
    dash = _make_file(bindir / "dash")
    (bindir / "sh").symlink_to(dash)
    other = tmp_path / "other"
    _make_file(other / "dash")

    via_link = replace(pkg("sh-provider", "apt"), binaries=(bindir / "sh",))
    exact = replace(pkg("dash", "apt"), binaries=(dash,))
    res = pathres.resolve("dash", [via_link, exact], [str(bindir), str(other)])
    assert res is not None
    assert res.winner.owner == exact
