from __future__ import annotations

from pathlib import Path

import pytest

from overpkg.core.adapters.apt import (
    _APT_MARK_ARGV,
    _APT_SIMULATE_ARGV,
    _DPKG_FOREIGN_ARCHES_ARGV,
    _DPKG_NATIVE_ARCH_ARGV,
    _DPKG_QUERY_ARGV,
    _DPKG_RESOLVE_FMT,
    AptAdapter,
    _argv,
    _dpkg_version_cmp,
    resolve_target,
)
from overpkg.core.models import Cap, Installed, Scope, SimResult, Step, StepResult, Update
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
    assert adapter.caps == (
        Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE | Cap.SIMULATE
    )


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


def _resolve_query(name: str) -> tuple[str, ...]:
    return ("dpkg-query", "-W", "-f", _DPKG_RESOLVE_FMT, "--", name)


def _pkgnames_query(base: str) -> tuple[str, ...]:
    return ("apt-cache", "pkgnames", base)


def _policy_query(target: str) -> tuple[str, ...]:
    return ("apt-cache", "policy", "--", target)


def _policy_stdout(header: str, candidate: str) -> str:
    return f"{header}:\n  Installed: (none)\n  Candidate: {candidate}\n  Version table:\n"


def test_plan_and_argv_for_every_op() -> None:
    adapter = AptAdapter()

    install_step = adapter.plan("install", "ripgrep")[0]
    assert install_step == Step("apt", "install", "ripgrep", None, Scope.SYSTEM, needs_root=True)
    assert _argv(install_step, "ripgrep") == [
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "ripgrep",
    ]

    pinned_step = adapter.plan("install", "ripgrep", "14.1.1-1")[0]
    assert pinned_step == Step(
        "apt", "install", "ripgrep", "14.1.1-1", Scope.SYSTEM, needs_root=True
    )
    assert _argv(pinned_step, "ripgrep") == [
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "--allow-downgrades",
        "ripgrep=14.1.1-1",
    ]

    upgrade_step = adapter.plan("upgrade", "curl", "8.14.1-2+deb13u1")[0]
    assert upgrade_step == Step(
        "apt", "upgrade", "curl", "8.14.1-2+deb13u1", Scope.SYSTEM, needs_root=True
    )
    # Version is informational on upgrade and must not appear in argv.
    assert _argv(upgrade_step, "curl:amd64") == [
        "apt-get",
        "install",
        "--only-upgrade",
        "-y",
        "curl:amd64",
    ]

    remove_step = adapter.plan("remove", "vim")[0]
    assert remove_step == Step("apt", "remove", "vim", None, Scope.SYSTEM, needs_root=True)
    assert _argv(remove_step, "vim:amd64") == ["apt-get", "remove", "-y", "vim:amd64"]


@pytest.mark.parametrize(
    "bad_name",
    [
        "-o",
        "Foo",
        "a b",
        "x;y",
        "",
        "pkg/evil",
        "a",
        "foo:amd64-",
        "foo:amd64+",
        "foo:-amd64",
        "foo:",
        "foo:amd--64",
    ],
)
def test_plan_rejects_bad_names(bad_name: str) -> None:
    adapter = AptAdapter()
    with pytest.raises(ValueError, match="invalid package name"):
        adapter.plan("install", bad_name)


@pytest.mark.parametrize("good_name", ["g++", "libc6:amd64", "python3.13", "tzdata:all"])
def test_plan_accepts_valid_debian_names(good_name: str) -> None:
    steps = AptAdapter().plan("install", good_name)
    assert len(steps) == 1
    assert steps[0].name == good_name
    assert _argv(steps[0], good_name)[-1] == good_name


@pytest.mark.parametrize(
    "bad_version",
    ["", "-1.0", "v1.0", "1.0;rm", "1.0 2.0", "1.0/evil", "1" * 129],
)
def test_plan_rejects_bad_versions(bad_version: str) -> None:
    adapter = AptAdapter()
    with pytest.raises(ValueError, match="invalid version"):
        adapter.plan("install", "ripgrep", bad_version)


def test_plan_rejects_unknown_op_and_argv_revalidates() -> None:
    adapter = AptAdapter()
    with pytest.raises(ValueError, match="unknown operation"):
        adapter.plan("purge", "vim")  # type: ignore[arg-type]

    bad_step = Step("apt", "install", "-o", None, Scope.SYSTEM, needs_root=True)
    with pytest.raises(ValueError, match="invalid package name"):
        _argv(bad_step, "ripgrep")

    ok_step = adapter.plan("install", "ripgrep")[0]
    with pytest.raises(ValueError, match="invalid package name"):
        _argv(ok_step, "ripgrep:amd64-")


async def test_execute_runs_as_root_and_maps_result() -> None:
    adapter = AptAdapter()
    step = adapter.plan("install", "ripgrep")[0]
    expected_argv = _argv(step, "ripgrep")

    runner = RecordingRunner()
    runner.add(_pkgnames_query("ripgrep"), stdout="ripgrep\n")
    runner.add(expected_argv, stdout="Setting up ripgrep...\n", returncode=0, stderr="")
    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step,
        ok=True,
        returncode=0,
        stdout="Setting up ripgrep...\n",
        stderr="",
    )
    assert runner.calls == [(_pkgnames_query("ripgrep"), False), (tuple(expected_argv), True)]

    fail_runner = RecordingRunner()
    fail_runner.add(_pkgnames_query("ripgrep"), stdout="ripgrep\n")
    fail_runner.add(expected_argv, stdout="", returncode=100, stderr="E: dpkg was interrupted\n")
    fail_res = await adapter.execute(step, fail_runner)
    assert fail_res == StepResult(
        step=step,
        ok=False,
        returncode=100,
        stdout="",
        stderr="E: dpkg was interrupted\n",
    )
    assert fail_runner.calls == [
        (_pkgnames_query("ripgrep"), False),
        (tuple(expected_argv), True),
    ]


async def test_execute_rejects_wrong_manager_or_non_root_step() -> None:
    adapter = AptAdapter()
    runner = RecordingRunner()

    non_root = Step("apt", "install", "ripgrep", None, Scope.SYSTEM, needs_root=False)
    with pytest.raises(ValueError, match="root"):
        await adapter.execute(non_root, runner)

    other_mgr = Step("cargo", "install", "ripgrep", None, Scope.USER, needs_root=True)
    with pytest.raises(ValueError, match="manager"):
        await adapter.execute(other_mgr, runner)

    assert runner.calls == []


def test_inverse_for_install_remove_upgrade() -> None:
    adapter = AptAdapter()
    before = Installed("apt", "curl", "8.14.1-2", Scope.SYSTEM)

    install_step = adapter.plan("install", "curl")[0]
    assert adapter.inverse(install_step, None) == [
        Step("apt", "remove", "curl", None, Scope.SYSTEM, needs_root=True)
    ]

    # Remove inverse must install unversioned (old version may no longer be in archive).
    remove_step = adapter.plan("remove", "curl")[0]
    assert adapter.inverse(remove_step, before) == [
        Step("apt", "install", "curl", None, Scope.SYSTEM, needs_root=True)
    ]
    assert adapter.inverse(remove_step, None) == [
        Step("apt", "install", "curl", None, Scope.SYSTEM, needs_root=True)
    ]

    upgrade_step = adapter.plan("upgrade", "curl", "8.14.1-2+deb13u1")[0]
    assert adapter.inverse(upgrade_step, before) == [
        Step("apt", "install", "curl", "8.14.1-2", Scope.SYSTEM, needs_root=True)
    ]
    assert adapter.inverse(upgrade_step, None) == []


# Hand-written fixtures based on the documented `apt-get --simulate` output format.
async def test_simulate_install_deps_fixture() -> None:
    adapter = AptAdapter()
    step = adapter.plan("install", "ripgrep")[0]
    expected_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "ripgrep",
    ]
    runner = RecordingRunner()
    runner.add(_pkgnames_query("ripgrep"), stdout="ripgrep\n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(expected_argv, stdout=fixture("apt/simulate-install-deps.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.",
        extra_changes=(
            "install libpcre2-8-0 10.45-1",
            "install libsimdutf15 6.2.0-1",
        ),
    )
    assert runner.calls == [
        (_pkgnames_query("ripgrep"), False),
        (tuple(expected_argv), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
    ]


async def test_simulate_remove_autoremove_fixture() -> None:
    adapter = AptAdapter()
    step = adapter.plan("remove", "vim")[0]
    expected_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "vim:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("vim"), stdout="vim\tamd64\tii \n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(expected_argv, stdout=fixture("apt/simulate-remove-autoremove.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 0 newly installed, 3 to remove and 0 not upgraded.",
        extra_changes=("remove vim-runtime", "remove vim-common"),
    )
    assert runner.calls == [
        (_resolve_query("vim"), False),
        (tuple(expected_argv), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
    ]


async def test_simulate_upgrade_only_fixture() -> None:
    adapter = AptAdapter()
    step = adapter.plan("upgrade", "curl", "8.14.1-2+deb13u1")[0]
    expected_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--only-upgrade",
        "curl:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("curl"), stdout="curl\tamd64\tii \n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(expected_argv, stdout=fixture("apt/simulate-upgrade-only.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="2 upgraded, 0 newly installed, 0 to remove and 14 not upgraded.",
        extra_changes=("upgrade libcurl4t64 8.14.1-2 -> 8.14.1-2+deb13u1",),
    )
    assert runner.calls == [
        (_resolve_query("curl"), False),
        (tuple(expected_argv), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
    ]


async def test_simulate_mixed_install_and_remove_runs_in_order() -> None:
    adapter = AptAdapter()
    remove_step = adapter.plan("remove", "vim")[0]
    install_step = adapter.plan("install", "ripgrep", "14.1.1-1")[0]

    install_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "ripgrep=14.1.1-1",
    ]
    remove_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "vim:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("vim"), stdout="vim\tamd64\tii \n")
    runner.add(_pkgnames_query("ripgrep"), stdout="ripgrep\n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(install_argv, stdout=fixture("apt/simulate-install-deps.txt"))
    runner.add(remove_argv, stdout=fixture("apt/simulate-remove-autoremove.txt"))

    # Pass remove first to confirm simulate orders install before remove.
    sim = await adapter.simulate([remove_step, install_step], runner)
    assert sim == SimResult(
        ok=True,
        summary=(
            "0 upgraded, 3 newly installed, 0 to remove and 0 not upgraded.; "
            "0 upgraded, 0 newly installed, 3 to remove and 0 not upgraded."
        ),
        extra_changes=(
            "install libpcre2-8-0 10.45-1",
            "install libsimdutf15 6.2.0-1",
            "remove vim-runtime",
            "remove vim-common",
        ),
    )
    assert runner.calls == [
        (_resolve_query("vim"), False),
        (_pkgnames_query("ripgrep"), False),
        (tuple(install_argv), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
        (tuple(remove_argv), False),
    ]


async def test_simulate_failure_returns_not_ok_with_stderr_summary() -> None:
    adapter = AptAdapter()
    step = adapter.plan("install", "nope")[0]
    expected_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "nope",
    ]
    runner = RecordingRunner()
    runner.add(_pkgnames_query("nope"), stdout="nope\n")
    runner.add(
        expected_argv,
        returncode=100,
        stderr="Reading package lists...\nE: Unable to locate package nope\n",
    )

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(ok=False, summary="E: Unable to locate package nope")
    assert runner.calls == [(_pkgnames_query("nope"), False), (tuple(expected_argv), False)]


async def test_simulate_empty_steps_and_fallback_exit_summary_and_arch_distinction() -> None:
    adapter = AptAdapter()
    runner = RecordingRunner()
    assert await adapter.simulate([], runner) == SimResult(True, "no changes")
    assert runner.calls == []

    step = adapter.plan("install", "nope")[0]
    fail_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "nope",
    ]
    runner.add(_pkgnames_query("nope"), stdout="nope\n")
    runner.add(fail_argv, returncode=100, stderr="   \n")
    assert await adapter.simulate([step], runner) == SimResult(False, "apt-get exited 100")

    arch_step = adapter.plan("install", "libc6:amd64")[0]
    arch_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "libc6:amd64",
    ]
    runner.add(_pkgnames_query("libc6"), stdout="libc6\nlibc6-dev\n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(_policy_query("libc6:amd64"), stdout=_policy_stdout("libc6", "2.41-2"))
    runner.add(
        arch_argv,
        stdout=(
            "Inst libc6 [2.41-1] (2.41-2 Debian:13/stable [amd64])\n"
            "Inst libextra (1.0-1 Debian:13/stable [amd64])\n"
            "Inst libextra:i386 (1.0-1 Debian:13/stable [i386])\n"
        ),
    )
    sim = await adapter.simulate([arch_step], runner)
    assert sim == SimResult(
        True,
        "no changes",
        ("install libextra 1.0-1", "install libextra:i386 1.0-1"),
    )


# --- Exact target resolution, multi-arch, and regression tests ------------------------


async def test_execute_remove_regex_name_refused_without_calling_apt_get() -> None:
    adapter = AptAdapter()
    step = adapter.plan("remove", "nan.")[0]
    runner = RecordingRunner()
    runner.add(
        _resolve_query("nan."),
        returncode=1,
        stderr="dpkg-query: no packages found matching nan.\n",
    )

    res = await adapter.execute(step, runner)
    assert res.ok is False
    assert res.returncode == -1
    assert "nan." in res.stderr
    assert "not installed" in res.stderr
    assert runner.calls == [(_resolve_query("nan."), False)]


async def test_execute_upgrade_regex_name_refused_without_calling_apt_get() -> None:
    adapter = AptAdapter()
    step = adapter.plan("upgrade", "libc.")[0]
    runner = RecordingRunner()
    runner.add(
        _resolve_query("libc."),
        returncode=1,
        stderr="dpkg-query: no packages found matching libc.\n",
    )

    res = await adapter.execute(step, runner)
    assert res.ok is False
    assert res.returncode == -1
    assert "libc." in res.stderr
    assert runner.calls == [(_resolve_query("libc."), False)]


@pytest.mark.parametrize(
    ("bad_target", "pkgnames_out"),
    [
        ("nano-", "nano-tiny\n"),
        ("cowsay+", ""),
    ],
)
async def test_execute_install_modifier_suffix_refused_without_calling_apt_get(
    bad_target: str, pkgnames_out: str
) -> None:
    adapter = AptAdapter()
    step = adapter.plan("install", bad_target)[0]
    runner = RecordingRunner()
    runner.add(_pkgnames_query(bad_target), stdout=pkgnames_out)

    res = await adapter.execute(step, runner)
    assert res.ok is False
    assert res.returncode == -1
    assert bad_target in res.stderr
    assert "apt cache" in res.stderr
    assert runner.calls == [(_pkgnames_query(bad_target), False)]


async def test_execute_remove_nano_qualifies_arch_and_runs_as_root() -> None:
    adapter = AptAdapter()
    step = adapter.plan("remove", "nano")[0]
    runner = RecordingRunner()
    runner.add(_resolve_query("nano"), stdout=fixture("apt/dpkg-query-resolve-nano.tsv"))
    expected_argv = ["apt-get", "remove", "-y", "nano:amd64"]
    runner.add(expected_argv, stdout="Removing nano (8.4-1)...\n")

    res = await adapter.execute(step, runner)
    assert res.ok is True
    assert runner.calls == [
        (_resolve_query("nano"), False),
        (tuple(expected_argv), True),
    ]


async def test_execute_plus_names_gpp_and_libstdcpp_work() -> None:
    adapter = AptAdapter()

    # g++ upgrade -> g++:amd64
    upgrade_step = adapter.plan("upgrade", "g++")[0]
    upgrade_runner = RecordingRunner()
    upgrade_runner.add(_resolve_query("g++"), stdout="g++\tamd64\tii \n")
    upgrade_argv = ["apt-get", "install", "--only-upgrade", "-y", "g++:amd64"]
    upgrade_runner.add(upgrade_argv)
    assert (await adapter.execute(upgrade_step, upgrade_runner)).ok is True
    assert upgrade_runner.calls == [
        (_resolve_query("g++"), False),
        (tuple(upgrade_argv), True),
    ]

    # libstdc++6 remove -> libstdc++6:amd64
    remove_step = adapter.plan("remove", "libstdc++6")[0]
    remove_runner = RecordingRunner()
    remove_runner.add(_resolve_query("libstdc++6"), stdout="libstdc++6\tamd64\tii \n")
    remove_argv = ["apt-get", "remove", "-y", "libstdc++6:amd64"]
    remove_runner.add(remove_argv)
    assert (await adapter.execute(remove_step, remove_runner)).ok is True
    assert remove_runner.calls == [
        (_resolve_query("libstdc++6"), False),
        (tuple(remove_argv), True),
    ]

    # g++ install with pkgnames containing both g++ and g++-14 -> g++
    install_step = adapter.plan("install", "g++")[0]
    install_runner = RecordingRunner()
    install_runner.add(_pkgnames_query("g++"), stdout="g++-14\ng++\ng++-13\n")
    install_argv = ["apt-get", "install", "-y", "--no-install-recommends", "g++"]
    install_runner.add(install_argv)
    assert (await adapter.execute(install_step, install_runner)).ok is True
    assert install_runner.calls == [
        (_pkgnames_query("g++"), False),
        (tuple(install_argv), True),
    ]


async def test_execute_install_with_version_and_qualified_arch() -> None:
    adapter = AptAdapter()

    pinned_step = adapter.plan("install", "nano", "8.4-1")[0]
    pinned_runner = RecordingRunner()
    pinned_runner.add(_pkgnames_query("nano"), stdout=fixture("apt/apt-cache-pkgnames-nano.txt"))
    pinned_argv = [
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "--allow-downgrades",
        "nano=8.4-1",
    ]
    pinned_runner.add(pinned_argv)
    assert (await adapter.execute(pinned_step, pinned_runner)).ok is True
    assert pinned_runner.calls == [
        (_pkgnames_query("nano"), False),
        (tuple(pinned_argv), True),
    ]

    arch_step = adapter.plan("install", "cowsay:amd64", "3.03+dfsg2-8")[0]
    arch_runner = RecordingRunner()
    arch_runner.add(_pkgnames_query("cowsay"), stdout="cowsay\ncowsay-off\n")
    arch_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    arch_runner.add(_policy_query("cowsay:amd64"), stdout=_policy_stdout("cowsay", "3.03+dfsg2-8"))
    arch_argv = [
        "apt-get",
        "install",
        "-y",
        "--no-install-recommends",
        "--allow-downgrades",
        "cowsay:amd64=3.03+dfsg2-8",
    ]
    arch_runner.add(arch_argv)
    assert (await adapter.execute(arch_step, arch_runner)).ok is True
    assert arch_runner.calls == [
        (_pkgnames_query("cowsay"), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
        (_policy_query("cowsay:amd64"), False),
        (tuple(arch_argv), True),
    ]

    unpinned_arch = adapter.plan("install", "cowsay:amd64")[0]
    unpinned_runner = RecordingRunner()
    unpinned_runner.add(_pkgnames_query("cowsay"), stdout="cowsay\n")
    unpinned_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    unpinned_runner.add(
        _policy_query("cowsay:amd64"), stdout=_policy_stdout("cowsay", "3.03+dfsg2-8")
    )
    unpinned_argv = ["apt-get", "install", "-y", "--no-install-recommends", "cowsay:amd64"]
    unpinned_runner.add(unpinned_argv)
    assert (await adapter.execute(unpinned_arch, unpinned_runner)).ok is True
    assert unpinned_runner.calls == [
        (_pkgnames_query("cowsay"), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
        (_policy_query("cowsay:amd64"), False),
        (tuple(unpinned_argv), True),
    ]


async def test_execute_multiarch_unqualified_refused_and_qualified_selects_arch() -> None:
    adapter = AptAdapter()
    multi_out = "libfoo\tamd64\tii \nlibfoo\ti386\tii \n"

    unqual_step = adapter.plan("remove", "libfoo")[0]
    unqual_runner = RecordingRunner()
    unqual_runner.add(_resolve_query("libfoo"), stdout=multi_out)
    res = await adapter.execute(unqual_step, unqual_runner)
    assert res.ok is False
    assert res.returncode == -1
    assert "amd64" in res.stderr
    assert "i386" in res.stderr
    assert "libfoo:<arch>" in res.stderr
    assert unqual_runner.calls == [(_resolve_query("libfoo"), False)]

    qual_step = adapter.plan("remove", "libfoo:i386")[0]
    qual_runner = RecordingRunner()
    qual_runner.add(_resolve_query("libfoo:i386"), stdout=multi_out)
    qual_argv = ["apt-get", "remove", "-y", "libfoo:i386"]
    qual_runner.add(qual_argv)
    qual_res = await adapter.execute(qual_step, qual_runner)
    assert qual_res.ok is True
    assert qual_runner.calls == [
        (_resolve_query("libfoo:i386"), False),
        (tuple(qual_argv), True),
    ]


async def test_resolve_target_ignores_not_installed_row_and_handles_all_arch() -> None:
    adapter = AptAdapter()

    # Known-but-not-installed row ('un ') does not count as installed.
    not_inst_step = adapter.plan("remove", "nano-tiny")[0]
    runner = RecordingRunner()
    runner.add(_resolve_query("nano-tiny"), stdout="nano-tiny\t\tun \n")
    res = await adapter.execute(not_inst_step, runner)
    assert res.ok is False
    assert res.returncode == -1
    assert "not installed" in res.stderr
    assert runner.calls == [(_resolve_query("nano-tiny"), False)]

    # Architecture 'all' resolves to name:all.
    all_step = adapter.plan("upgrade", "tzdata")[0]
    all_runner = RecordingRunner()
    all_runner.add(_resolve_query("tzdata"), stdout="tzdata\tall\tii \n")
    assert await resolve_target(all_step, all_runner) == "tzdata:all"


async def test_resolve_target_raises_command_failed_on_unexpected_exit() -> None:
    adapter = AptAdapter()

    dpkg_runner = RecordingRunner()
    dpkg_runner.add(_resolve_query("nano"), returncode=2, stderr="dpkg-query: corrupt status")
    with pytest.raises(CommandFailed):
        await resolve_target(adapter.plan("remove", "nano")[0], dpkg_runner)

    cache_runner = RecordingRunner()
    cache_runner.add(_pkgnames_query("nano"), returncode=100, stderr="E: Could not open cache")
    with pytest.raises(CommandFailed):
        await resolve_target(adapter.plan("install", "nano")[0], cache_runner)


async def test_simulate_refuses_nan_dot_and_uses_resolved_arch_for_nano() -> None:
    adapter = AptAdapter()

    bad_step = adapter.plan("remove", "nan.")[0]
    bad_runner = RecordingRunner()
    bad_runner.add(
        _resolve_query("nan."),
        returncode=1,
        stderr="dpkg-query: no packages found matching nan.\n",
    )
    bad_sim = await adapter.simulate([bad_step], bad_runner)
    assert bad_sim.ok is False
    assert "nan." in bad_sim.summary
    assert bad_runner.calls == [(_resolve_query("nan."), False)]

    nano_step = adapter.plan("remove", "nano")[0]
    nano_runner = RecordingRunner()
    nano_runner.add(_resolve_query("nano"), stdout=fixture("apt/dpkg-query-resolve-nano.tsv"))
    nano_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    sim_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "nano:amd64",
    ]
    nano_runner.add(
        sim_argv,
        stdout=(
            "Remv nano [8.4-1]\n0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\n"
        ),
    )
    nano_sim = await adapter.simulate([nano_step], nano_runner)
    assert nano_sim == SimResult(
        ok=True,
        summary="0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.",
    )
    assert nano_runner.calls == [
        (_resolve_query("nano"), False),
        (tuple(sim_argv), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
    ]


def test_target_for_and_plan_preserves_arch_qualified_name() -> None:
    adapter = AptAdapter()

    with_arch = Installed("apt", "libc6", "2.41-12", Scope.SYSTEM, arch="i386")
    without_arch = Installed("apt", "nano", "8.4-1", Scope.SYSTEM, arch=None)
    all_arch = Installed("apt", "tzdata", "2025b-1", Scope.SYSTEM, arch="all")

    assert adapter.target_for(with_arch) == "libc6:i386"
    assert adapter.target_for(without_arch) == "nano"
    assert adapter.target_for(all_arch) == "tzdata:all"

    steps = adapter.plan("upgrade", adapter.target_for(with_arch))
    assert steps == [Step("apt", "upgrade", "libc6:i386", None, Scope.SYSTEM, needs_root=True)]


# --- Multi-arch simulate extra_changes and install arch validation regressions --------


async def test_simulate_multiarch_removal_reports_foreign_extra() -> None:
    """Removing libfoo:amd64 must report an extra removal of libfoo:i386."""
    adapter = AptAdapter()
    step = adapter.plan("remove", "libfoo:amd64")[0]
    sim_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "libfoo:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("libfoo:amd64"), stdout="libfoo\tamd64\tii \nlibfoo\ti386\tii \n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(sim_argv, stdout=fixture("apt/simulate-remove-multiarch.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 0 newly installed, 2 to remove and 0 not upgraded.",
        extra_changes=("remove libfoo:i386",),
    )


async def test_simulate_multiarch_foreign_removal_reports_native_extra() -> None:
    """Removing libfoo:i386 must report an extra removal of native libfoo:amd64."""
    adapter = AptAdapter()
    step = adapter.plan("remove", "libfoo:i386")[0]
    sim_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "libfoo:i386",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("libfoo:i386"), stdout="libfoo\tamd64\tii \nlibfoo\ti386\tii \n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(sim_argv, stdout=fixture("apt/simulate-remove-multiarch.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 0 newly installed, 2 to remove and 0 not upgraded.",
        extra_changes=("remove libfoo:amd64",),
    )


async def test_simulate_native_only_removal_reports_no_extras() -> None:
    """Removing only the native arch package reports empty extra_changes."""
    adapter = AptAdapter()
    step = adapter.plan("remove", "nano:amd64")[0]
    sim_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "nano:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("nano:amd64"), stdout=fixture("apt/dpkg-query-resolve-nano.tsv"))
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(sim_argv, stdout=fixture("apt/simulate-remove-native-only.txt"))

    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.",
        extra_changes=(),
    )


async def test_simulate_parses_purg_and_standalone_conf_and_all_arch() -> None:
    """Purg and standalone Conf lines are arch-aware; Arch:all removal has no false extras."""
    adapter = AptAdapter(native_arch="amd64")

    # Arch:all removal: dpkg resolves to tzdata:all, apt prints `Remv tzdata [...]`.
    tz_step = adapter.plan("remove", "tzdata")[0]
    tz_argv = ["apt-get", "--simulate", "-o", "Debug::NoLocking=1", "remove", "tzdata:all"]
    tz_runner = RecordingRunner()
    tz_runner.add(_resolve_query("tzdata"), stdout="tzdata\tall\tii \n")
    tz_runner.add(
        tz_argv,
        stdout=(
            "0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv tzdata [2026e-0+deb13u1]\n"
        ),
    )
    tz_sim = await adapter.simulate([tz_step], tz_runner)
    assert tz_sim.ok is True
    assert tz_sim.extra_changes == ()
    # Passed-in native_arch skips running dpkg --print-architecture.
    assert all(argv != _DPKG_NATIVE_ARCH_ARGV for argv, _ in tz_runner.calls)

    # Purg and standalone Conf report extra changes with arch, while Conf after Inst is not duped.
    step = adapter.plan("remove", "libfoo:amd64")[0]
    sim_argv = ["apt-get", "--simulate", "-o", "Debug::NoLocking=1", "remove", "libfoo:amd64"]
    runner = RecordingRunner()
    runner.add(_resolve_query("libfoo:amd64"), stdout="libfoo\tamd64\tii \n")
    runner.add(
        sim_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 2 to remove and 0 not upgraded.\n"
            "Remv libfoo [1.0-1]\n"
            "Purg libfoo:i386 [1.0-1]\n"
            "Inst helper (2.0-1 Debian:13/stable [amd64])\n"
            "Conf helper (2.0-1 Debian:13/stable [amd64])\n"
            "Conf orphan:i386 (1.2-1 Debian:13/stable [i386])\n"
        ),
    )
    sim = await adapter.simulate([step], runner)
    assert sim == SimResult(
        ok=True,
        summary="0 upgraded, 1 newly installed, 2 to remove and 0 not upgraded.",
        extra_changes=(
            "purge libfoo:i386",
            "install helper 2.0-1",
            "configure orphan:i386 1.2-1",
        ),
    )


async def test_simulate_caches_native_arch_per_runner() -> None:
    """`dpkg --print-architecture` is queried once and cached for repeated calls on a runner."""
    adapter = AptAdapter()
    step = adapter.plan("remove", "nano:amd64")[0]
    sim_argv = ["apt-get", "--simulate", "-o", "Debug::NoLocking=1", "remove", "nano:amd64"]
    runner = RecordingRunner()
    runner.add(_resolve_query("nano:amd64"), stdout=fixture("apt/dpkg-query-resolve-nano.tsv"))
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(sim_argv, stdout=fixture("apt/simulate-remove-native-only.txt"))

    assert (await adapter.simulate([step], runner)).ok is True
    assert (await adapter.simulate([step], runner)).ok is True
    arch_calls = [argv for argv, _ in runner.calls if argv == _DPKG_NATIVE_ARCH_ARGV]
    assert len(arch_calls) == 1


async def test_install_refuses_unconfigured_arch_armhf() -> None:
    """Install of `foo:armhf` is refused when armhf is neither native nor a foreign dpkg arch."""
    adapter = AptAdapter()
    step = adapter.plan("install", "foo:armhf")[0]
    runner = RecordingRunner()
    runner.add(_pkgnames_query("foo"), stdout="foo\n")
    runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    runner.add(
        _DPKG_FOREIGN_ARCHES_ARGV,
        stdout=fixture("apt/dpkg-print-foreign-architectures-i386.txt"),
    )

    sim = await adapter.simulate([step], runner)
    assert sim.ok is False
    assert "armhf" in sim.summary
    assert "not configured" in sim.summary
    assert runner.calls == [
        (_pkgnames_query("foo"), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
        (_DPKG_FOREIGN_ARCHES_ARGV, False),
    ]

    exec_runner = RecordingRunner()
    exec_runner.add(_pkgnames_query("foo"), stdout="foo\n")
    exec_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    exec_runner.add(_DPKG_FOREIGN_ARCHES_ARGV, stdout="")
    res = await adapter.execute(step, exec_runner)
    assert res.ok is False
    assert res.returncode == -1
    assert "armhf" in res.stderr
    assert all(argv[0] != "apt-get" for argv, _ in exec_runner.calls)


async def test_install_refuses_foreign_arch_with_none_candidate() -> None:
    """Install of `foo:i386` is refused when `apt-cache policy` reports `Candidate: (none)`."""
    adapter = AptAdapter()

    # Using real captured `apt-cache policy -- g++:i386` fixture.
    gpp_step = adapter.plan("install", "g++:i386")[0]
    gpp_runner = RecordingRunner()
    gpp_runner.add(_pkgnames_query("g++"), stdout="g++\n")
    gpp_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    gpp_runner.add(
        _DPKG_FOREIGN_ARCHES_ARGV,
        stdout=fixture("apt/dpkg-print-foreign-architectures-i386.txt"),
    )
    gpp_runner.add(
        _policy_query("g++:i386"),
        stdout=fixture("apt/apt-cache-policy-gpp-i386-none.txt"),
    )
    gpp_res = await adapter.execute(gpp_step, gpp_runner)
    assert gpp_res.ok is False
    assert gpp_res.returncode == -1
    assert "g++:i386" in gpp_res.stderr
    assert "candidate" in gpp_res.stderr.lower()
    assert all(argv[0] != "apt-get" for argv, _ in gpp_runner.calls)

    # Synthetic foo:i386 with Candidate: (none) refused in simulate as well.
    foo_step = adapter.plan("install", "foo:i386")[0]
    foo_runner = RecordingRunner()
    foo_runner.add(_pkgnames_query("foo"), stdout="foo\n")
    foo_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    foo_runner.add(
        _DPKG_FOREIGN_ARCHES_ARGV,
        stdout=fixture("apt/dpkg-print-foreign-architectures-i386.txt"),
    )
    foo_runner.add(_policy_query("foo:i386"), stdout=_policy_stdout("foo:i386", "(none)"))
    foo_sim = await adapter.simulate([foo_step], foo_runner)
    assert foo_sim.ok is False
    assert "foo:i386" in foo_sim.summary
    assert all(argv[0] != "apt-get" for argv, _ in foo_runner.calls)

    # Unrelated regex-fallback stanza or empty policy stdout must also be refused.
    regex_runner = RecordingRunner()
    regex_runner.add(_pkgnames_query("foo.bar"), stdout="foo.bar\n")
    regex_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    regex_runner.add(
        _DPKG_FOREIGN_ARCHES_ARGV,
        stdout=fixture("apt/dpkg-print-foreign-architectures-i386.txt"),
    )
    regex_runner.add(
        _policy_query("foo.bar:i386"),
        stdout=_policy_stdout("fooXbar:i386", "1.0-1"),
    )
    with pytest.raises(ValueError, match="no installation candidate"):
        await resolve_target(adapter.plan("install", "foo.bar:i386")[0], regex_runner)


async def test_install_accepts_valid_native_foreign_and_all_arch() -> None:
    """Install with valid configured arch and non-(none) candidate is accepted."""
    adapter = AptAdapter()

    # Native arch with captured `apt-cache policy -- nano:amd64` fixture.
    nano_step = adapter.plan("install", "nano:amd64")[0]
    nano_runner = RecordingRunner()
    nano_runner.add(_pkgnames_query("nano"), stdout=fixture("apt/apt-cache-pkgnames-nano.txt"))
    nano_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    nano_runner.add(
        _policy_query("nano:amd64"),
        stdout=fixture("apt/apt-cache-policy-nano-amd64.txt"),
    )
    nano_argv = ["apt-get", "install", "-y", "--no-install-recommends", "nano:amd64"]
    nano_runner.add(nano_argv)
    nano_res = await adapter.execute(nano_step, nano_runner)
    assert nano_res.ok is True
    assert nano_runner.calls == [
        (_pkgnames_query("nano"), False),
        (_DPKG_NATIVE_ARCH_ARGV, False),
        (_policy_query("nano:amd64"), False),
        (tuple(nano_argv), True),
    ]

    # Configured foreign arch with a real candidate.
    i386_step = adapter.plan("install", "foo:i386")[0]
    i386_runner = RecordingRunner()
    i386_runner.add(_pkgnames_query("foo"), stdout="foo\n")
    i386_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    i386_runner.add(
        _DPKG_FOREIGN_ARCHES_ARGV,
        stdout=fixture("apt/dpkg-print-foreign-architectures-i386.txt"),
    )
    i386_runner.add(_policy_query("foo:i386"), stdout=_policy_stdout("foo:i386", "1.2-3"))
    assert await resolve_target(i386_step, i386_runner) == "foo:i386"

    # Architecture `all` with a real candidate.
    all_step = adapter.plan("install", "tzdata:all")[0]
    all_runner = RecordingRunner()
    all_runner.add(_pkgnames_query("tzdata"), stdout="tzdata\n")
    all_runner.add(_DPKG_NATIVE_ARCH_ARGV, stdout=fixture("apt/dpkg-print-architecture.txt"))
    all_runner.add(_policy_query("tzdata:all"), stdout=_policy_stdout("tzdata", "2026f-0+deb13u1"))
    assert await resolve_target(all_step, all_runner) == "tzdata:all"


async def test_arch_verification_raises_command_failed_on_nonzero_exit() -> None:
    """Non-zero exit from dpkg or apt-cache policy raises CommandFailed."""
    adapter = AptAdapter()
    step = adapter.plan("install", "foo:i386")[0]

    bad_native = RecordingRunner()
    bad_native.add(_pkgnames_query("foo"), stdout="foo\n")
    bad_native.add(_DPKG_NATIVE_ARCH_ARGV, returncode=2, stderr="dpkg error")
    with pytest.raises(CommandFailed):
        await resolve_target(step, bad_native)

    bad_foreign = RecordingRunner()
    bad_foreign.add(_pkgnames_query("foo"), stdout="foo\n")
    bad_foreign.add(_DPKG_NATIVE_ARCH_ARGV, stdout="amd64\n")
    bad_foreign.add(_DPKG_FOREIGN_ARCHES_ARGV, returncode=2, stderr="dpkg error")
    with pytest.raises(CommandFailed):
        await resolve_target(step, bad_foreign)

    bad_policy = RecordingRunner()
    bad_policy.add(_pkgnames_query("foo"), stdout="foo\n")
    bad_policy.add(_DPKG_NATIVE_ARCH_ARGV, stdout="amd64\n")
    bad_policy.add(_DPKG_FOREIGN_ARCHES_ARGV, stdout="i386\n")
    bad_policy.add(_policy_query("foo:i386"), returncode=100, stderr="E: Could not open cache")
    with pytest.raises(CommandFailed):
        await resolve_target(step, bad_policy)


# --- Per-group expected-action simulate regressions ----------------------------------


async def test_simulate_mixed_install_removing_remove_target_reports_extra() -> None:
    """An install simulation that removes a remove-group target must report it as extra."""
    adapter = AptAdapter(native_arch="amd64")
    install_step = adapter.plan("install", "foo")[0]
    remove_step = adapter.plan("remove", "bar")[0]

    install_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "foo",
    ]
    remove_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "bar:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_pkgnames_query("foo"), stdout="foo\n")
    runner.add(_resolve_query("bar"), stdout="bar\tamd64\tii \n")
    runner.add(
        install_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv bar [1.0-1]\n"
            "Inst foo (2.0-1 Debian:13/stable [amd64])\n"
            "Conf foo (2.0-1 Debian:13/stable [amd64])\n"
        ),
    )
    runner.add(
        remove_argv,
        stdout=(
            "0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\nRemv bar [1.0-1]\n"
        ),
    )

    sim = await adapter.simulate([install_step, remove_step], runner)
    assert sim == SimResult(
        ok=True,
        summary=(
            "0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.; "
            "0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded."
        ),
        extra_changes=("remove bar:amd64",),
    )


async def test_simulate_mixed_remove_installing_install_target_reports_extra() -> None:
    """A remove simulation that installs an install-group target must report it as extra."""
    adapter = AptAdapter(native_arch="amd64")
    install_step = adapter.plan("install", "foo")[0]
    remove_step = adapter.plan("remove", "bar")[0]

    install_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "foo",
    ]
    remove_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "bar:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_pkgnames_query("foo"), stdout="foo\n")
    runner.add(_resolve_query("bar"), stdout="bar\tamd64\tii \n")
    runner.add(
        install_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
            "Inst foo (2.0-1 Debian:13/stable [amd64])\n"
            "Conf foo (2.0-1 Debian:13/stable [amd64])\n"
        ),
    )
    runner.add(
        remove_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv bar [1.0-1]\n"
            "Inst foo (2.0-1 Debian:13/stable [amd64])\n"
            "Conf foo (2.0-1 Debian:13/stable [amd64])\n"
        ),
    )

    sim = await adapter.simulate([install_step, remove_step], runner)
    assert sim == SimResult(
        ok=True,
        summary=(
            "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.; "
            "0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded."
        ),
        extra_changes=("install foo:amd64 2.0-1",),
    )


async def test_simulate_mixed_upgrade_and_labels_and_plain_no_extras() -> None:
    """Group scoping catches opposite actions in upgrade/remove while preserving labels."""
    adapter = AptAdapter(native_arch="amd64")

    # Plain mixed plan with no collateral changes reports empty extra_changes.
    plain_install = adapter.plan("install", "foo")[0]
    plain_remove = adapter.plan("remove", "bar")[0]
    plain_install_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "foo",
    ]
    plain_remove_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "bar:amd64",
    ]
    plain_runner = RecordingRunner()
    plain_runner.add(_pkgnames_query("foo"), stdout="foo\n")
    plain_runner.add(_resolve_query("bar"), stdout="bar\tamd64\tii \n")
    plain_runner.add(
        plain_install_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 0 to remove and 0 not upgraded.\n"
            "Inst foo (2.0-1 Debian:13/stable [amd64])\n"
            "Conf foo (2.0-1 Debian:13/stable [amd64])\n"
        ),
    )
    plain_runner.add(
        plain_remove_argv,
        stdout=(
            "0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\nRemv bar [1.0-1]\n"
        ),
    )
    plain_sim = await adapter.simulate([plain_install, plain_remove], plain_runner)
    assert plain_sim.ok is True
    assert plain_sim.extra_changes == ()

    # Mixed upgrade + remove: upgrade sim purges remove target + pulls native dep + removes i386.
    upg_step = adapter.plan("upgrade", "curl")[0]
    rm_step = adapter.plan("remove", "oldpkg")[0]
    upg_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--only-upgrade",
        "curl:amd64",
    ]
    rm_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "oldpkg:amd64",
    ]
    runner = RecordingRunner()
    runner.add(_resolve_query("curl"), stdout="curl\tamd64\tii \n")
    runner.add(_resolve_query("oldpkg"), stdout="oldpkg\tamd64\tii \n")
    runner.add(
        upg_argv,
        stdout=(
            "1 upgraded, 1 newly installed, 2 to remove and 0 not upgraded.\n"
            "Purg oldpkg [1.0-1]\n"
            "Remv libfoo:i386 [1.0-1]\n"
            "Inst libbar (1.2 Debian:13/stable [amd64])\n"
            "Inst curl [8.14.1-2] (8.14.1-3 Debian:13/stable [amd64])\n"
            "Conf libbar (1.2 Debian:13/stable [amd64])\n"
            "Conf curl (8.14.1-3 Debian:13/stable [amd64])\n"
        ),
    )
    runner.add(
        rm_argv,
        stdout=(
            "1 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv oldpkg [1.0-1]\n"
            "Inst curl [8.14.1-2] (8.14.1-3 Debian:13/stable [amd64])\n"
            "Conf curl (8.14.1-3 Debian:13/stable [amd64])\n"
        ),
    )

    sim = await adapter.simulate([upg_step, rm_step], runner)
    assert sim == SimResult(
        ok=True,
        summary=(
            "1 upgraded, 1 newly installed, 2 to remove and 0 not upgraded.; "
            "1 upgraded, 0 newly installed, 1 to remove and 0 not upgraded."
        ),
        extra_changes=(
            "purge oldpkg:amd64",
            "remove libfoo:i386",
            "install libbar 1.2",
            "upgrade curl:amd64 8.14.1-2 -> 8.14.1-3",
        ),
    )


async def test_simulate_same_target_opposite_action_and_remove_standalone_conf() -> None:
    """Opposite action on a group's own target or standalone Conf during remove is extra."""
    adapter = AptAdapter(native_arch="amd64")

    # Install sim removing its own target reports the removal as extra.
    inst_step = adapter.plan("install", "foo")[0]
    inst_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "install",
        "--no-install-recommends",
        "foo",
    ]
    inst_runner = RecordingRunner()
    inst_runner.add(_pkgnames_query("foo"), stdout="foo\n")
    inst_runner.add(
        inst_argv,
        stdout=(
            "0 upgraded, 1 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv foo [1.0-1]\n"
            "Inst foo (2.0-1 Debian:13/stable [amd64])\n"
            "Conf foo (2.0-1 Debian:13/stable [amd64])\n"
        ),
    )
    inst_sim = await adapter.simulate([inst_step], inst_runner)
    assert inst_sim.ok is True
    assert inst_sim.extra_changes == ("remove foo:amd64",)

    # Remove sim with a standalone Conf for its target reports configure as extra.
    rm_step = adapter.plan("remove", "bar")[0]
    rm_argv = [
        "apt-get",
        "--simulate",
        "-o",
        "Debug::NoLocking=1",
        "remove",
        "bar:amd64",
    ]
    rm_runner = RecordingRunner()
    rm_runner.add(_resolve_query("bar"), stdout="bar\tamd64\tii \n")
    rm_runner.add(
        rm_argv,
        stdout=(
            "0 upgraded, 0 newly installed, 1 to remove and 0 not upgraded.\n"
            "Remv bar [1.0-1]\n"
            "Conf bar (1.0-1 Debian:13/stable [amd64])\n"
        ),
    )
    rm_sim = await adapter.simulate([rm_step], rm_runner)
    assert rm_sim.ok is True
    assert rm_sim.extra_changes == ("configure bar:amd64 1.0-1",)
