from __future__ import annotations

import shutil
from pathlib import Path
from typing import cast

import pytest

from overpkg.core.adapter import Unsupported
from overpkg.core.adapters.snap import (
    SnapAdapter,
    argv_for,
    validate_channel,
    validate_name,
)
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg


def _snap_pkg(
    name: str,
    version: str = "1.0",
    *,
    source: str | None = "latest/stable",
    explicit: bool = True,
    binaries: tuple[Path, ...] = (),
) -> Installed:
    return Installed(
        manager="snap",
        name=name,
        version=version,
        scope=Scope.SYSTEM,
        binaries=binaries,
        explicit=explicit,
        source=source,
    )


def test_constructible_with_no_args_id_and_caps() -> None:
    adapter = SnapAdapter()
    assert adapter.id == "snap"
    assert adapter.command == "snap"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE)
    assert Cap.PIN_VERSION not in adapter.caps
    assert Cap.SIMULATE not in adapter.caps


async def test_available_checks_snap_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = SnapAdapter()
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/snap" if cmd == "snap" else None)
    assert await adapter.available() is True

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert await adapter.available() is False


async def test_list_installed_parses_synthetic_fixture_and_binaries(tmp_path: Path) -> None:
    for entry in (
        "firefox",
        "firefox.geckodriver",
        "firefox-esr",
        "code",
        "lxd",
        "lxd.lxc",
        "lxd.migrate",
        "hello-local",
    ):
        (tmp_path / entry).touch()

    runner = RecordingRunner()
    runner.add(("snap", "list"), stdout=fixture("snap/list-synthetic.txt"))

    adapter = SnapAdapter(bin_dir=tmp_path)
    pkgs = await adapter.list_installed(runner)
    assert runner.calls == [(("snap", "list"), False)]

    by_name = {p.name: p for p in pkgs}
    assert set(by_name) == {
        "bare",
        "core22",
        "firefox",
        "gnome-42-2204",
        "code",
        "hello-local",
        "lxd",
        "snapd",
        "pc-kernel",
    }

    assert by_name["firefox"] == Installed(
        manager="snap",
        name="firefox",
        version="133.0.3-1",
        scope=Scope.SYSTEM,
        binaries=(tmp_path / "firefox", tmp_path / "firefox.geckodriver"),
        explicit=True,
        source="latest/stable/…",
    )
    assert by_name["lxd"] == Installed(
        manager="snap",
        name="lxd",
        version="5.21.2-34459c8",
        scope=Scope.SYSTEM,
        binaries=(tmp_path / "lxd", tmp_path / "lxd.lxc", tmp_path / "lxd.migrate"),
        explicit=True,
        source="5.21/stable",
    )
    assert by_name["code"] == Installed(
        manager="snap",
        name="code",
        version="f1a4fb10",
        scope=Scope.SYSTEM,
        binaries=(tmp_path / "code",),
        explicit=True,
        source="latest/stable",
    )
    assert by_name["hello-local"] == Installed(
        manager="snap",
        name="hello-local",
        version="2.10",
        scope=Scope.SYSTEM,
        binaries=(tmp_path / "hello-local",),
        explicit=True,
        source=None,
    )
    assert by_name["bare"] == Installed(
        manager="snap",
        name="bare",
        version="1.0",
        scope=Scope.SYSTEM,
        binaries=(),
        explicit=False,
        source="latest/stable",
    )
    assert by_name["core22"].explicit is False
    assert by_name["snapd"].explicit is False
    assert by_name["pc-kernel"].explicit is False
    assert by_name["gnome-42-2204"].explicit is True
    assert by_name["gnome-42-2204"].source == "latest/stable/…"


async def test_list_installed_explicit_comma_notes_and_defensive_names(tmp_path: Path) -> None:
    stdout = "\n".join(
        [
            "Name        Version  Rev  Tracking       Publisher   Notes",
            "core        16-2.61  1    latest/stable  canonical✓  -",
            "core24      2024111  2    latest/stable  canonical✓  -",
            "bare        1.0      3    latest/stable  canonical✓  -",
            "snapd       2.66     4    latest/stable  canonical✓  -",
            "coreutils   9.5      5    latest/stable  canonical✓  -",
            "pc-gadget   24-0.4   6    24/stable      canonical✓  gadget,disabled",
            "custom-base 1.0      7    latest/stable  canonical✓  disabled,base",
            "my-core     1.0      8    latest/stable  canonical✓  core",
            "editor      1.2      9    latest/stable  vendor      classic,disabled",
        ]
    )
    runner = RecordingRunner()
    runner.add(("snap", "list"), stdout=stdout)

    pkgs = await SnapAdapter(bin_dir=tmp_path).list_installed(runner)
    explicit_by_name = {p.name: p.explicit for p in pkgs}
    assert explicit_by_name == {
        "core": False,
        "core24": False,
        "bare": False,
        "snapd": False,
        "coreutils": True,
        "pc-gadget": False,
        "custom-base": False,
        "my-core": False,
        "editor": True,
    }


async def test_list_installed_missing_bin_dir_returns_empty_binaries(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(("snap", "list"), stdout=fixture("snap/list-synthetic.txt"))

    missing_dir = tmp_path / "does-not-exist"
    pkgs = await SnapAdapter(bin_dir=missing_dir).list_installed(runner)
    assert pkgs
    assert all(p.binaries == () for p in pkgs)


async def test_list_installed_empty_output(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(
        ("snap", "list"),
        stdout="",
        stderr=fixture("snap/list-empty-synthetic.txt"),
        returncode=0,
    )
    assert await SnapAdapter(bin_dir=tmp_path).list_installed(runner) == []


async def test_list_installed_nonzero_exit_raises_command_failed(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(("snap", "list"), returncode=1, stderr="error: cannot communicate with server")
    with pytest.raises(CommandFailed):
        await SnapAdapter(bin_dir=tmp_path).list_installed(runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "garbage output\n",
        "  Name Version Rev Tracking Publisher Notes\nfirefox 1.0 1 latest/stable mozilla -\n",
        "Name Version Rev\nfirefox 1.0 1\n",
        "Name Version Rev Size Publisher Notes\nfirefox 1.0 1 10MB mozilla -\n",
        "Pkg Version Rev Tracking Publisher Notes\nfirefox 1.0 1 latest/stable mozilla -\n",
        "Name Version Rev Tracking Publisher Notes\nfirefox 1.0 1\n",
        "Name Version Rev Tracking Publisher Notes\nfirefox 1.0 1 latest/stable mozilla - extra\n",
    ],
)
async def test_list_installed_malformed_raises_value_error(tmp_path: Path, bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(("snap", "list"), stdout=bad_stdout)
    with pytest.raises(ValueError, match=r"^snap:"):
        await SnapAdapter(bin_dir=tmp_path).list_installed(runner)


async def test_outdated_parses_refresh_list_and_ignores_unknown_and_other_managers() -> None:
    runner = RecordingRunner()
    runner.add(("snap", "refresh", "--list"), stdout=fixture("snap/refresh-list-synthetic.txt"))

    firefox = _snap_pkg("firefox", "133.0.3-1", source="latest/stable/…")
    code = _snap_pkg("code", "f1a4fb10")
    lxd = _snap_pkg("lxd", "5.21.2-34459c8", source="5.21/stable")
    apt_firefox = pkg("firefox", manager="apt", version="130.0")

    updates = await SnapAdapter().outdated([firefox, code, lxd, apt_firefox], runner)
    assert runner.calls == [(("snap", "refresh", "--list"), False)]
    assert updates == [
        Update(package=firefox, latest="134.0-1"),
        Update(package=code, latest="a2b3c4d5"),
    ]


async def test_outdated_up_to_date_empty_stdout_and_sentinel_stdout() -> None:
    firefox = _snap_pkg("firefox", "133.0.3-1")

    runner_stderr = RecordingRunner()
    runner_stderr.add(
        ("snap", "refresh", "--list"),
        stdout="",
        stderr=fixture("snap/refresh-uptodate-synthetic.txt"),
    )
    assert await SnapAdapter().outdated([firefox], runner_stderr) == []

    runner_stdout = RecordingRunner()
    runner_stdout.add(
        ("snap", "refresh", "--list"),
        stdout=fixture("snap/refresh-uptodate-synthetic.txt"),
    )
    assert await SnapAdapter().outdated([firefox], runner_stdout) == []


async def test_outdated_ignores_non_snap_packages_without_running_command() -> None:
    runner = RecordingRunner()
    updates = await SnapAdapter().outdated([pkg("firefox", manager="apt", version="1.0")], runner)
    assert updates == []
    assert runner.calls == []


async def test_outdated_nonzero_exit_raises_command_failed() -> None:
    runner = RecordingRunner()
    runner.add(("snap", "refresh", "--list"), returncode=1, stderr="error: store unreachable")
    with pytest.raises(CommandFailed):
        await SnapAdapter().outdated([_snap_pkg("firefox")], runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "garbage\n",
        "All snaps up to date.\nextra line\n",
        "Name Version Rev Tracking Publisher Notes\nfirefox 1.0 1 latest/stable mozilla -\n",
        "Name Version Rev\nfirefox 1.0 1\n",
        "Name Version Rev Size Publisher Notes\nfirefox 1.0 1 10MB\n",
        "Name Version Rev Size Publisher Notes\nfirefox 1.0 1 10MB mozilla - extra\n",
    ],
)
async def test_outdated_malformed_raises_value_error(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(("snap", "refresh", "--list"), stdout=bad_stdout)
    with pytest.raises(ValueError, match=r"^snap:"):
        await SnapAdapter().outdated([_snap_pkg("firefox")], runner)


def test_plan_and_argv_for_all_ops() -> None:
    adapter = SnapAdapter()

    # install without channel
    steps = adapter.plan("install", "firefox")
    assert steps == [
        Step(
            manager="snap",
            op="install",
            name="firefox",
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
            reversible=True,
        )
    ]
    assert argv_for(steps[0]) == ("snap", "install", "firefox")

    # install with channel
    for channel in ("latest/stable", "5.21/stable", "edge", "latest/stable/ubuntu-24.04"):
        ch_steps = adapter.plan("install", "lxd", channel)
        assert ch_steps == [
            Step(
                manager="snap",
                op="install",
                name="lxd",
                version=channel,
                scope=Scope.SYSTEM,
                needs_root=True,
                reversible=True,
            )
        ]
        assert argv_for(ch_steps[0]) == ("snap", "install", "lxd", f"--channel={channel}")

    # upgrade without version
    up_steps = adapter.plan("upgrade", "firefox")
    assert up_steps == [
        Step(
            manager="snap",
            op="upgrade",
            name="firefox",
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
            reversible=False,
        )
    ]
    assert argv_for(up_steps[0]) == ("snap", "refresh", "firefox")

    # upgrade with informational version -> version is ignored and Step carries None
    up_ver_steps = adapter.plan("upgrade", "firefox", "128.0")
    assert up_ver_steps == [
        Step(
            manager="snap",
            op="upgrade",
            name="firefox",
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
            reversible=False,
        )
    ]
    assert argv_for(up_ver_steps[0]) == ("snap", "refresh", "firefox")

    # remove (drops any passed version)
    rm_steps = adapter.plan("remove", "firefox", "133.0.3-1")
    assert rm_steps == [
        Step(
            manager="snap",
            op="remove",
            name="firefox",
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
            reversible=True,
        )
    ]
    assert argv_for(rm_steps[0]) == ("snap", "remove", "firefox")


@pytest.mark.parametrize(
    ("op", "name", "version"),
    [
        ("install", "firefox", None),
        ("install", "firefox", "latest/stable"),
        ("install", "lxd", "3.x/edge"),
        ("upgrade", "firefox", None),
        ("upgrade", "firefox", "128.0"),
        ("remove", "firefox", None),
    ],
)
def test_plan_round_trip(op: Op, name: str, version: str | None) -> None:
    adapter = SnapAdapter()
    steps = adapter.plan(op, name, version)
    assert len(steps) == 1
    step = steps[0]
    assert adapter.plan(step.op, step.name, step.version, scope=step.scope) == [step]


def test_plan_unknown_op_raises_unsupported() -> None:
    adapter = SnapAdapter()
    with pytest.raises(Unsupported):
        adapter.plan(cast(Op, "purge"), "firefox")


@pytest.mark.parametrize("good_name", ["a", "0a", "a0", "core22", "gnome-42-2204", "a" * 40])
def test_validate_name_accepts_valid_names(good_name: str) -> None:
    assert validate_name(good_name) == good_name


@pytest.mark.parametrize(
    "bad_name",
    [
        "",
        "-rf",
        "a b",
        "a;b",
        "$(x)",
        "a\nb",
        "a|b",
        "`x`",
        "firefox\n",
        "12345",
        "1-2",
        "Firefox",
        "foo-",
        "foo--bar",
        "a" * 41,
        "foo_bar",
        "foo.bar",
    ],
)
def test_bad_name_rejected_by_plan_and_argv_for(bad_name: str) -> None:
    adapter = SnapAdapter()
    with pytest.raises(ValueError, match=r"^snap:"):
        validate_name(bad_name)
    for op in ("install", "remove", "upgrade"):
        with pytest.raises(ValueError, match=r"^snap:"):
            adapter.plan(op, bad_name)
        step = Step(
            manager="snap",
            op=op,
            name=bad_name,
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
        )
        with pytest.raises(ValueError, match=r"^snap:"):
            argv_for(step)


@pytest.mark.parametrize(
    "bad_channel",
    [
        "",
        "-rf",
        "a b",
        "a;b",
        "$(x)",
        "a\nb",
        "a|b",
        "`x`",
        "latest/stable\n",
        "latest/",
        "/stable",
        "latest//stable",
        "a/b/c/d",
        "Latest/stable",
        "latest/stable/…",
    ],
)
def test_bad_channel_rejected_by_plan_and_argv_for(bad_channel: str) -> None:
    adapter = SnapAdapter()
    with pytest.raises(ValueError, match=r"^snap:"):
        validate_channel(bad_channel)
    with pytest.raises(ValueError, match=r"^snap:"):
        adapter.plan("install", "firefox", bad_channel)
    step = Step(
        manager="snap",
        op="install",
        name="firefox",
        version=bad_channel,
        scope=Scope.SYSTEM,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(step)


@pytest.mark.parametrize(
    "version",
    [
        "128.0",
        "134.0-1+git.1~rc1:2",
        "",
        "-rf",
        "a;b",
        "latest/stable",
    ],
)
def test_upgrade_plan_drops_version_and_argv_for_rejects_version(version: str) -> None:
    adapter = SnapAdapter()
    steps = adapter.plan("upgrade", "firefox", version)
    assert steps == [
        Step(
            manager="snap",
            op="upgrade",
            name="firefox",
            version=None,
            scope=Scope.SYSTEM,
            needs_root=True,
            reversible=False,
        )
    ]
    step = Step(
        manager="snap",
        op="upgrade",
        name="firefox",
        version=version,
        scope=Scope.SYSTEM,
        needs_root=True,
        reversible=False,
    )
    with pytest.raises(ValueError, match="upgrade steps carry no version"):
        argv_for(step)


def test_argv_for_rejects_wrong_manager_scope_root_op_or_remove_version() -> None:
    wrong_mgr = Step(
        manager="apt",
        op="install",
        name="firefox",
        version=None,
        scope=Scope.SYSTEM,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(wrong_mgr)

    wrong_scope = Step(
        manager="snap",
        op="install",
        name="firefox",
        version=None,
        scope=Scope.USER,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(wrong_scope)

    wrong_root = Step(
        manager="snap",
        op="install",
        name="firefox",
        version=None,
        scope=Scope.SYSTEM,
        needs_root=False,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(wrong_root)

    wrong_op = Step(
        manager="snap",
        op=cast(Op, "revert"),
        name="firefox",
        version=None,
        scope=Scope.SYSTEM,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(wrong_op)

    remove_with_version = Step(
        manager="snap",
        op="remove",
        name="firefox",
        version="1.0",
        scope=Scope.SYSTEM,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        argv_for(remove_with_version)


async def test_execute_success_and_failure_and_root_flag() -> None:
    adapter = SnapAdapter()
    install_step = adapter.plan("install", "firefox", "latest/stable")[0]

    runner_ok = RecordingRunner()
    runner_ok.add(
        ("snap", "install", "firefox", "--channel=latest/stable"),
        stdout="firefox 133.0.3-1 from Mozilla✓ installed\n",
        stderr="",
        returncode=0,
    )
    res_ok = await adapter.execute(install_step, runner_ok)
    assert res_ok == StepResult(
        step=install_step,
        ok=True,
        returncode=0,
        stdout="firefox 133.0.3-1 from Mozilla✓ installed\n",
        stderr="",
    )
    assert runner_ok.calls == [(("snap", "install", "firefox", "--channel=latest/stable"), True)]

    upgrade_step = adapter.plan("upgrade", "firefox", "134.0-1")[0]
    runner_fail = RecordingRunner()
    runner_fail.add(
        ("snap", "refresh", "firefox"),
        stdout="",
        stderr="error: cannot refresh firefox: running\n",
        returncode=1,
    )
    res_fail = await adapter.execute(upgrade_step, runner_fail)
    assert res_fail == StepResult(
        step=upgrade_step,
        ok=False,
        returncode=1,
        stdout="",
        stderr="error: cannot refresh firefox: running\n",
    )
    assert runner_fail.calls == [(("snap", "refresh", "firefox"), True)]


def test_inverse_all_cases() -> None:
    adapter = SnapAdapter()

    # install, before None -> remove
    install_step = adapter.plan("install", "firefox", "latest/stable")[0]
    assert adapter.inverse(install_step, None) == adapter.plan("remove", "firefox")

    # install, before present -> [] (snap cannot pin versions)
    before_ff = _snap_pkg("firefox", "133.0.3-1", source="latest/stable")
    assert adapter.inverse(install_step, before_ff) == []

    # remove, before None -> []
    remove_step = adapter.plan("remove", "firefox")[0]
    assert adapter.inverse(remove_step, None) == []

    # remove, before with valid channel -> install with that channel
    before_lxd = _snap_pkg("lxd", "5.21.2-34459c8", source="5.21/stable")
    assert adapter.inverse(adapter.plan("remove", "lxd")[0], before_lxd) == adapter.plan(
        "install", "lxd", "5.21/stable"
    )

    # remove, before with truncated "/…" -> stripped to valid channel
    before_trunc_slash = _snap_pkg("firefox", "133.0.3-1", source="latest/stable/…")
    assert adapter.inverse(remove_step, before_trunc_slash) == adapter.plan(
        "install", "firefox", "latest/stable"
    )

    # remove, before with trailing "…" -> stripped to valid channel
    before_trunc_ellipsis = _snap_pkg("firefox", "133.0.3-1", source="latest/stable…")
    assert adapter.inverse(remove_step, before_trunc_ellipsis) == adapter.plan(
        "install", "firefox", "latest/stable"
    )

    # remove, before with source None -> install with no channel
    before_local = _snap_pkg("hello-local", "2.10", source=None)
    assert adapter.inverse(adapter.plan("remove", "hello-local")[0], before_local) == adapter.plan(
        "install", "hello-local", None
    )

    # remove, before with invalid channel even after stripping -> install with no channel
    for bad_source in ("bad;channel", "…", "/…", "a/b/c/d"):
        before_bad = _snap_pkg("firefox", "133.0.3-1", source=bad_source)
        assert adapter.inverse(remove_step, before_bad) == adapter.plan("install", "firefox", None)

    # upgrade -> always []
    upgrade_step = adapter.plan("upgrade", "firefox", "134.0-1")[0]
    assert adapter.inverse(upgrade_step, None) == []
    assert adapter.inverse(upgrade_step, before_ff) == []

    # wrong manager -> ValueError
    wrong_step = Step(
        manager="apt",
        op="install",
        name="firefox",
        version=None,
        scope=Scope.SYSTEM,
        needs_root=True,
    )
    with pytest.raises(ValueError, match=r"^snap:"):
        adapter.inverse(wrong_step, None)
