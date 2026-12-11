from __future__ import annotations

from pathlib import Path

import pytest

from overpkg.core.adapters.apt import (
    _APT_MARK_ARGV,
    _APT_SIMULATE_ARGV,
    _DPKG_QUERY_ARGV,
    AptAdapter,
    _dpkg_version_cmp,
)
from overpkg.core.models import Cap, Installed, Scope, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg


def _make_list_runner(
    dpkg_out: str | None = None,
    manual_out: str | None = None,
) -> RecordingRunner:
    runner = RecordingRunner()
    runner.add(
        _DPKG_QUERY_ARGV,
        stdout=fixture("apt/dpkg-query.tsv") if dpkg_out is None else dpkg_out,
    )
    runner.add(
        _APT_MARK_ARGV,
        stdout=fixture("apt/apt-mark-showmanual.txt") if manual_out is None else manual_out,
    )
    return runner


def test_adapter_metadata_and_default_construction() -> None:
    adapter = AptAdapter()
    assert adapter.id == "apt"
    assert adapter.command == "dpkg-query"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED)


async def test_list_installed_filters_non_ii_and_sets_manual_vs_auto(tmp_path: Path) -> None:
    (tmp_path / "apt.list").write_text(fixture("apt/apt.list"), encoding="utf-8")
    (tmp_path / "golang-go:amd64.list").write_text(
        fixture("apt/golang-go_amd64.list")  # ":" is not allowed in sdists, encoding="utf-8"
    )
    runner = _make_list_runner()

    pkgs = await AptAdapter(info_dir=tmp_path).list_installed(runner)
    by_name = {p.name: p for p in pkgs}

    # 11 lines in fixture, 2 are 'rc ' -> 9 installed packages.
    assert len(pkgs) == 9
    assert "icedtea-netx" not in by_name
    assert "linux-image-6.12.63+deb13-amd64" not in by_name

    assert all(p.manager == "apt" for p in pkgs)
    assert all(p.scope is Scope.SYSTEM for p in pkgs)

    # Manual vs auto from apt-mark showmanual.
    assert by_name["apt"].explicit is True
    assert by_name["adduser"].explicit is True
    assert by_name["bash"].explicit is True
    assert by_name["attr"].explicit is False
    assert by_name["bind9-libs"].explicit is False
    assert by_name["golang-go"].explicit is False

    # Versions preserved intact (including epochs and tildes).
    assert by_name["apt"].version == "3.0.3"
    assert by_name["attr"].version == "1:2.5.2-3"
    assert by_name["golang-go"].version == "2:1.24~2"

    # Binaries from plain .list, arch-qualified .list, and missing .list.
    assert by_name["apt"].binaries == (
        Path("/usr/bin/apt"),
        Path("/usr/bin/apt-cache"),
        Path("/usr/bin/apt-cdrom"),
        Path("/usr/bin/apt-config"),
        Path("/usr/bin/apt-get"),
        Path("/usr/bin/apt-mark"),
    )
    assert by_name["golang-go"].binaries == (
        Path("/usr/bin/go"),
        Path("/usr/bin/gofmt"),
    )
    assert by_name["attr"].binaries == ()

    # Never requests root.
    assert all(not root for _, root in runner.calls)


async def test_list_installed_keeps_held_skips_not_installed_and_supports_arch_manual(
    tmp_path: Path,
) -> None:
    dpkg_out = (
        "foo\tamd64\t1.0-1\tii \n"
        "bar\ti386\t2.0-1\tii \n"
        "held\tamd64\t1.0-1\thi \n"
        "unpacked\tamd64\t1.0-1\tiU \n"
        "removed\tamd64\t1.0-1\trc \n"
    )
    runner = _make_list_runner(dpkg_out=dpkg_out, manual_out="bar:i386\n")

    pkgs = await AptAdapter(info_dir=tmp_path).list_installed(runner)
    assert [(p.name, p.explicit) for p in pkgs] == [
        ("foo", False),
        ("bar", True),
        ("held", False),
    ]
    assert [p.arch for p in pkgs] == ["amd64", "i386", "amd64"]


async def test_list_installed_bin_dir_filtering_and_no_symlink_resolution(tmp_path: Path) -> None:
    (tmp_path / "demo.list").write_text(
        "\n".join(
            [
                "/.",
                "/usr",
                "/usr/bin",
                "/usr/bin/tool-a",
                "/usr/bin/subdir/ignored-nested",
                "/usr/sbin",
                "/usr/sbin/tool-b",
                "/bin",
                "/bin/sh",
                "/sbin",
                "/sbin/tool-c",
                "/usr/games",
                "/usr/games/nethack",
                "/usr/local/bin",
                "/usr/local/bin/tool-d",
                "/usr/local/bin/nested/ignored",
                "/usr/local/sbin/ignored-local-sbin",
                "/usr/lib/demo/helper",
                "/opt/bin/ignored-opt",
                "/etc/demo.conf",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    # If both demo.list and demo:amd64.list exist, plain demo.list wins.
    (tmp_path / "demo:amd64.list").write_text("/usr/bin/should-not-be-read\n", encoding="utf-8")

    runner = _make_list_runner(dpkg_out="demo\tamd64\t1.0\tii \n", manual_out="demo\n")
    pkgs = await AptAdapter(info_dir=tmp_path).list_installed(runner)
    assert len(pkgs) == 1
    assert pkgs[0].binaries == (
        Path("/usr/bin/tool-a"),
        Path("/usr/sbin/tool-b"),
        Path("/bin/sh"),
        Path("/sbin/tool-c"),
        Path("/usr/games/nethack"),
        Path("/usr/local/bin/tool-d"),
    )


async def test_outdated_parses_upgrades_and_ignores_new_installs_and_other_managers() -> None:
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, stdout=fixture("apt/simulate-dist-upgrade.txt"))

    installed = [
        Installed(manager="apt", name="apt", version="3.0.3", scope=Scope.SYSTEM),
        Installed(
            manager="apt",
            name="zlib1g",
            version="1:1.3.dfsg+really1.3.1-1+b1",
            scope=Scope.SYSTEM,
        ),
        Installed(
            manager="apt",
            name="libssl3t64",
            version="3.5.7-1~deb13u3",
            scope=Scope.SYSTEM,
        ),
        # Not in simulate output -> no update.
        Installed(manager="apt", name="bash", version="5.2.37-2+b10", scope=Scope.SYSTEM),
        # Non-apt package with same name as an upgradable apt package -> ignored.
        pkg("apt", manager="cargo", version="1.0.0"),
        # New install in simulate (afdko-bin has no [oldver]) -> ignored even if somehow in pkgs.
        Installed(manager="apt", name="afdko-bin", version="1.0", scope=Scope.SYSTEM),
    ]

    updates = await AptAdapter().outdated(installed, runner)
    assert updates == [
        Update(package=installed[0], latest="3.0.4"),
        Update(package=installed[1], latest="1:1.3.dfsg+really1.3.1-1+deb13u1"),
        Update(package=installed[2], latest="3.5.10-1~deb13u1"),
    ]
    assert all(not root for _, root in runner.calls)


async def test_outdated_handles_up_to_date_fresh_install() -> None:
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, stdout=fixture("apt/simulate-up-to-date.txt"))

    installed = [Installed(manager="apt", name="apt", version="3.0.4", scope=Scope.SYSTEM)]
    assert await AptAdapter().outdated(installed, runner) == []


async def test_outdated_handles_arch_qualified_and_strictly_newer_only() -> None:
    simulate_out = "\n".join(
        [
            "3 upgraded, 0 newly installed, 0 to remove and 0 not upgraded.",
            (
                "Inst libc6:i386 [2.41-12+deb13u4] "
                "(2.41-12+deb13u6 Debian-Security:13/stable-security [i386]) []"
            ),
            "Inst same-ver [1.3.1] (1.3.1 ThirdParty Repo:example.org [amd64])",
            "Inst downgraded [2.0-1] (1.9-1 Debian:13/stable [amd64])",
        ]
    )
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, stdout=simulate_out)

    installed = [
        Installed(manager="apt", name="libc6", version="2.41-12+deb13u4", scope=Scope.SYSTEM),
        Installed(manager="apt", name="same-ver", version="1.3.1", scope=Scope.SYSTEM),
        Installed(manager="apt", name="downgraded", version="2.0-1", scope=Scope.SYSTEM),
    ]

    updates = await AptAdapter().outdated(installed, runner)
    assert updates == [Update(package=installed[0], latest="2.41-12+deb13u6")]


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("1.0", "1.1"),
        ("1.2", "1.10"),
        ("1.0~rc1", "1.0"),
        ("1.0~~", "1.0~"),
        ("1.0", "1.0+b1"),
        ("1.0-1+b1", "1.0-1+deb13u1"),
        ("2.0", "1:1.0"),
        ("3.5.7-1~deb13u3", "3.5.10-1~deb13u1"),
        ("1:1.3.dfsg+really1.3.1-1+b1", "1:1.3.dfsg+really1.3.1-1+deb13u1"),
    ],
)
def test_dpkg_version_cmp_ordering(older: str, newer: str) -> None:
    assert _dpkg_version_cmp(older, newer) < 0
    assert _dpkg_version_cmp(newer, older) > 0
    assert _dpkg_version_cmp(older, older) == 0


async def test_list_installed_raises_on_dpkg_query_failure(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_DPKG_QUERY_ARGV, returncode=1, stderr="dpkg-query: database locked")

    with pytest.raises(CommandFailed):
        await AptAdapter(info_dir=tmp_path).list_installed(runner)


async def test_list_installed_raises_on_apt_mark_failure(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_DPKG_QUERY_ARGV, stdout=fixture("apt/dpkg-query.tsv"))
    runner.add(_APT_MARK_ARGV, returncode=100, stderr="E: Unable to read extended_states")

    with pytest.raises(CommandFailed):
        await AptAdapter(info_dir=tmp_path).list_installed(runner)


async def test_list_installed_raises_on_malformed_dpkg_query_output(tmp_path: Path) -> None:
    runner = _make_list_runner(dpkg_out="not-a-tab-separated-row\n")

    with pytest.raises(ValueError, match="unexpected dpkg-query line"):
        await AptAdapter(info_dir=tmp_path).list_installed(runner)


async def test_outdated_raises_on_command_failure() -> None:
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, returncode=100, stderr="E: Broken packages")

    with pytest.raises(CommandFailed):
        await AptAdapter().outdated(
            [Installed(manager="apt", name="apt", version="3.0.3", scope=Scope.SYSTEM)],
            runner,
        )


async def test_outdated_raises_on_unparseable_inst_line() -> None:
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, stdout="Inst broken-line-without-parens\n")

    with pytest.raises(ValueError, match="unparseable apt-get Inst line"):
        await AptAdapter().outdated(
            [Installed(manager="apt", name="apt", version="3.0.3", scope=Scope.SYSTEM)],
            runner,
        )


async def test_outdated_raises_on_garbage_output() -> None:
    runner = RecordingRunner()
    runner.add(_APT_SIMULATE_ARGV, stdout="something completely unexpected\n")

    with pytest.raises(ValueError, match="unparseable apt-get simulate output"):
        await AptAdapter().outdated(
            [Installed(manager="apt", name="apt", version="3.0.3", scope=Scope.SYSTEM)],
            runner,
        )


async def test_outdated_keeps_architectures_apart() -> None:
    runner = RecordingRunner()
    runner.add(
        _APT_SIMULATE_ARGV,
        stdout=(
            "Inst libdemo [1.0] (2.0 Debian:13/stable [amd64])\n"
            "Inst libdemo:i386 [1.0] (1.1 Debian:13/stable [i386])\n"
        ),
    )
    amd = Installed("apt", "libdemo", "1.0", Scope.SYSTEM, arch="amd64")
    i386 = Installed("apt", "libdemo", "1.0", Scope.SYSTEM, arch="i386")
    updates = await AptAdapter().outdated([amd, i386], runner)
    assert [(u.package.arch, u.latest) for u in updates] == [("amd64", "2.0"), ("i386", "1.1")]
