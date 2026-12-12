from __future__ import annotations

import asyncio
import shutil
from collections.abc import Sequence
from pathlib import Path
from typing import cast

import pytest

from overpkg.core.adapter import CommandResult, PartialFailure, Unsupported
from overpkg.core.adapters.flatpak import (
    FlatpakAdapter,
    _parse_updates,
    _split_ref,
    argv_for,
    target_name,
    validate_name,
    validate_remote,
)
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

_LIST_ARGV = (
    "flatpak",
    "list",
    "--app",
    "--columns=application,version,branch,arch,origin,installation",
)
_UPDATES_USER_ARGV = (
    "flatpak",
    "remote-ls",
    "--updates",
    "--app",
    "--user",
    "--columns=application,version,branch,arch,origin",
)
_UPDATES_SYSTEM_ARGV = (
    "flatpak",
    "remote-ls",
    "--updates",
    "--app",
    "--system",
    "--columns=application,version,branch,arch,origin",
)


def _fp_pkg(
    name: str,
    version: str = "1.0.0",
    *,
    scope: Scope = Scope.USER,
    source: str | None = "flathub",
    arch: str | None = "x86_64",
    branch: str | None = "stable",
) -> Installed:
    return Installed(
        manager="flatpak",
        name=name,
        version=version,
        scope=scope,
        explicit=True,
        source=source,
        arch=arch,
        branch=branch,
    )


def test_constructible_with_no_args_id_and_caps() -> None:
    adapter = FlatpakAdapter()
    assert adapter.id == "flatpak"
    assert adapter.command == "flatpak"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE)
    assert Cap.PIN_VERSION not in adapter.caps
    assert Cap.SIMULATE not in adapter.caps


async def test_available_checks_flatpak_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = FlatpakAdapter()
    monkeypatch.setattr(
        shutil, "which", lambda cmd: "/usr/bin/flatpak" if cmd == "flatpak" else None
    )
    assert await adapter.available() is True

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert await adapter.available() is False


async def test_list_installed_captured_fixture(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout=fixture("flatpak/list-captured.tsv"))
    system_dir = tmp_path / "sys-flatpak"
    adapter = FlatpakAdapter(user_data_dir=tmp_path / "share", system_dir=system_dir)

    pkgs = await adapter.list_installed(runner)
    assert runner.calls == [(_LIST_ARGV, False)]
    assert len(pkgs) == 23

    by_name = {p.name: p for p in pkgs}
    assert by_name["com.bitwarden.desktop"] == Installed(
        manager="flatpak",
        name="com.bitwarden.desktop",
        version="2026.11.0",
        scope=Scope.SYSTEM,
        binaries=(system_dir / "exports" / "bin" / "com.bitwarden.desktop",),
        explicit=True,
        source="flathub",
        arch="x86_64",
        branch="stable",
    )
    assert by_name["org.gimp.GIMP"] == Installed(
        manager="flatpak",
        name="org.gimp.GIMP",
        version="3.2.8",
        scope=Scope.SYSTEM,
        binaries=(system_dir / "exports" / "bin" / "org.gimp.GIMP",),
        explicit=True,
        source="flathub",
        arch="x86_64",
        branch="stable",
    )
    assert by_name["org.raspberrypi.rpi-imager"] == Installed(
        manager="flatpak",
        name="org.raspberrypi.rpi-imager",
        version="2.0.12",
        scope=Scope.SYSTEM,
        binaries=(system_dir / "exports" / "bin" / "org.raspberrypi.rpi-imager",),
        explicit=True,
        source="flathub",
        arch="x86_64",
        branch="stable",
    )


async def test_list_installed_mixed_synthetic_fixture(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout=fixture("flatpak/list-mixed-synthetic.tsv"))
    user_data = tmp_path / "xdg-data"
    system_dir = tmp_path / "var-flatpak"
    adapter = FlatpakAdapter(user_data_dir=user_data, system_dir=system_dir)

    pkgs = await adapter.list_installed(runner)
    # Custom installation "extra" is skipped -> 5 remaining rows.
    assert pkgs == [
        Installed(
            manager="flatpak",
            name="org.gimp.GIMP",
            version="3.2.8",
            scope=Scope.SYSTEM,
            binaries=(system_dir / "exports" / "bin" / "org.gimp.GIMP",),
            explicit=True,
            source="flathub",
            arch="x86_64",
            branch="stable",
        ),
        Installed(
            manager="flatpak",
            name="org.gimp.GIMP",
            version="3.2.6",
            scope=Scope.USER,
            binaries=(user_data / "flatpak" / "exports" / "bin" / "org.gimp.GIMP",),
            explicit=True,
            source="flathub",
            arch="x86_64",
            branch="stable",
        ),
        Installed(
            manager="flatpak",
            name="org.gimp.GIMP",
            version="3.2.9-beta",
            scope=Scope.USER,
            binaries=(user_data / "flatpak" / "exports" / "bin" / "org.gimp.GIMP",),
            explicit=True,
            source="flathub-beta",
            arch="x86_64",
            branch="beta",
        ),
        Installed(
            manager="flatpak",
            name="com.spotify.Client",
            version="1.2.45",
            scope=Scope.USER,
            binaries=(user_data / "flatpak" / "exports" / "bin" / "com.spotify.Client",),
            explicit=True,
            source="flathub",
            arch="x86_64",
            branch="stable",
        ),
        Installed(
            manager="flatpak",
            name="org.example.Nightly",
            version="master",
            scope=Scope.USER,
            binaries=(user_data / "flatpak" / "exports" / "bin" / "org.example.Nightly",),
            explicit=True,
            source="flathub-beta",
            arch="x86_64",
            branch="master",
        ),
    ]


async def test_list_installed_uses_xdg_data_home_and_falls_back_to_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout="com.spotify.Client\t1.2.45\tstable\tx86_64\tflathub\tuser\n")

    xdg_dir = tmp_path / "custom-share"
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_dir))
    pkgs = await FlatpakAdapter().list_installed(runner)
    assert pkgs[0].binaries == (xdg_dir / "flatpak" / "exports" / "bin" / "com.spotify.Client",)

    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "fake-home")
    pkgs_default = await FlatpakAdapter().list_installed(runner)
    assert pkgs_default[0].binaries == (
        tmp_path
        / "fake-home"
        / ".local"
        / "share"
        / "flatpak"
        / "exports"
        / "bin"
        / "com.spotify.Client",
    )


async def test_list_installed_empty_output() -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout="\n  \n")
    assert await FlatpakAdapter().list_installed(runner) == []


async def test_list_installed_nonzero_exit_raises_command_failed() -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, returncode=1, stderr="flatpak error")
    with pytest.raises(CommandFailed):
        await FlatpakAdapter().list_installed(runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "not-tab-separated\n",
        "org.gimp.GIMP\t3.2.8\tstable\tx86_64\tflathub\n",
        "org.gimp.GIMP\t3.2.8\tstable\tx86_64\tflathub\tsystem\textra\n",
        "\t3.2.8\tstable\tx86_64\tflathub\tsystem\n",
        "not_a_valid_id\t3.2.8\tstable\tx86_64\tflathub\tsystem\n",
        "org.gimp.GIMP\t\t\tx86_64\tflathub\tsystem\n",
        "org.gimp.GIMP\t3.2.8\tstable\tx86_64\tflathub\t\n",
    ],
)
async def test_list_installed_malformed_raises_value_error(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout=bad_stdout)
    with pytest.raises(ValueError, match="flatpak:"):
        await FlatpakAdapter().list_installed(runner)


async def test_outdated_captured_fixtures_handles_same_version_new_build(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout=fixture("flatpak/list-captured.tsv"))
    runner.add(_UPDATES_SYSTEM_ARGV, stdout=fixture("flatpak/updates-system-captured.tsv"))
    adapter = FlatpakAdapter(user_data_dir=tmp_path / "share", system_dir=tmp_path / "sys")

    installed = await adapter.list_installed(runner)
    updates = await adapter.outdated(installed, runner)

    # Only system packages exist, so --user must not be called.
    assert runner.calls == [(_LIST_ARGV, False), (_UPDATES_SYSTEM_ARGV, False)]
    assert [(u.package.name, u.latest) for u in updates] == [
        ("com.bitwarden.desktop", "2026.11.0 (new build)"),
        ("dev.deedles.Trayscale", "v0.21.0 (new build)"),
        ("org.gimp.GIMP", "3.2.8 (new build)"),
    ]


async def test_outdated_mixed_scopes_matches_name_and_scope(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(_LIST_ARGV, stdout=fixture("flatpak/list-mixed-synthetic.tsv"))
    runner.add(_UPDATES_USER_ARGV, stdout=fixture("flatpak/updates-user-synthetic.tsv"))
    runner.add(_UPDATES_SYSTEM_ARGV, stdout=fixture("flatpak/updates-system-captured.tsv"))
    adapter = FlatpakAdapter(user_data_dir=tmp_path / "share", system_dir=tmp_path / "sys")

    installed = await adapter.list_installed(runner)
    updates = await adapter.outdated(installed, runner)

    by_key = {
        (u.package.scope, u.package.name, u.package.arch, u.package.branch): u.latest
        for u in updates
    }
    assert by_key == {
        (Scope.USER, "com.spotify.Client", "x86_64", "stable"): "1.2.50",
        (Scope.USER, "org.example.Nightly", "x86_64", "master"): "master (new build)",
        (Scope.USER, "org.gimp.GIMP", "x86_64", "beta"): "3.2.10-beta",
        (Scope.SYSTEM, "org.gimp.GIMP", "x86_64", "stable"): "3.2.8 (new build)",
    }
    # User stable copy of org.gimp.GIMP must NOT be matched by system stable or user beta updates.
    assert (Scope.USER, "org.gimp.GIMP", "x86_64", "stable") not in by_key


async def test_outdated_stable_and_beta_same_scope_produce_two_updates_and_distinct_steps() -> None:
    stable = _fp_pkg("org.gimp.GIMP", "3.2.6", scope=Scope.USER, source="flathub", branch="stable")
    beta = _fp_pkg(
        "org.gimp.GIMP", "3.2.9-beta", scope=Scope.USER, source="flathub-beta", branch="beta"
    )
    runner = RecordingRunner()
    runner.add(
        _UPDATES_USER_ARGV,
        stdout=(
            "org.gimp.GIMP\t3.2.8\tstable\tx86_64\tflathub\n"
            "org.gimp.GIMP\t3.2.8\tstable\tx86_64\tflathub\n"
            "org.gimp.GIMP\t3.2.10-beta\tbeta\tx86_64\tflathub-beta\n"
        ),
    )

    adapter = FlatpakAdapter()
    updates = await adapter.outdated([stable, beta], runner)
    assert updates == [
        Update(package=stable, latest="3.2.8"),
        Update(package=beta, latest="3.2.10-beta"),
    ]

    steps = [
        adapter.plan("upgrade", adapter.target_for(u.package), u.latest, scope=u.package.scope)[0]
        for u in updates
    ]
    assert steps == [
        Step("flatpak", "upgrade", "org.gimp.GIMP/x86_64/stable", None, Scope.USER, False, False),
        Step("flatpak", "upgrade", "org.gimp.GIMP/x86_64/beta", None, Scope.USER, False, False),
    ]
    assert [argv_for(s) for s in steps] == [
        ("flatpak", "update", "-y", "--noninteractive", "--user", "org.gimp.GIMP/x86_64/stable"),
        ("flatpak", "update", "-y", "--noninteractive", "--user", "org.gimp.GIMP/x86_64/beta"),
    ]


async def test_outdated_nothing_outdated_and_ignores_other_managers() -> None:
    runner = RecordingRunner()
    adapter = FlatpakAdapter()

    assert await adapter.outdated([pkg("ripgrep", manager="apt")], runner) == []
    assert runner.calls == []

    user_pkg = _fp_pkg("com.spotify.Client", "1.2.45", scope=Scope.USER)
    runner.add(_UPDATES_USER_ARGV, stdout="")
    updates = await adapter.outdated([pkg("ripgrep", manager="apt"), user_pkg], runner)
    assert updates == []
    assert runner.calls == [(_UPDATES_USER_ARGV, False)]


async def test_outdated_runs_user_and_system_concurrently() -> None:
    in_flight = 0
    peak = 0
    both_started = asyncio.Event()

    class ConcurrentRunner:
        async def run(
            self, argv: Sequence[str], *, root: bool = False, check: bool = False
        ) -> CommandResult:
            del root, check
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            if in_flight == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), timeout=1.0)
            in_flight -= 1
            return CommandResult(tuple(argv), 0, "", "")

    pkgs = [
        _fp_pkg("com.spotify.Client", "1.0.0", scope=Scope.USER),
        _fp_pkg("org.gimp.GIMP", "3.2.8", scope=Scope.SYSTEM),
    ]
    assert await FlatpakAdapter().outdated(pkgs, ConcurrentRunner()) == []
    assert peak == 2


async def test_outdated_partial_failure_keeps_other_scope_on_command_error() -> None:
    runner = RecordingRunner()
    runner.add(_UPDATES_USER_ARGV, stdout="com.spotify.Client\t1.2.50\tstable\tx86_64\tflathub\n")
    runner.add(_UPDATES_SYSTEM_ARGV, returncode=1, stderr="system remote unreachable")

    user_pkg = _fp_pkg("com.spotify.Client", "1.2.45", scope=Scope.USER)
    sys_pkg = _fp_pkg("org.gimp.GIMP", "3.2.8", scope=Scope.SYSTEM)

    with pytest.raises(PartialFailure) as exc_info:
        await FlatpakAdapter().outdated([user_pkg, sys_pkg], runner)

    assert exc_info.value.updates == (Update(package=user_pkg, latest="1.2.50"),)
    assert len(exc_info.value.errors) == 1
    assert "--system" in exc_info.value.errors[0]


async def test_outdated_partial_failure_keeps_other_scope_on_parse_error() -> None:
    runner = RecordingRunner()
    runner.add(_UPDATES_USER_ARGV, stdout="garbage-line\n")
    runner.add(_UPDATES_SYSTEM_ARGV, stdout="org.gimp.GIMP\t3.3.0\tstable\tx86_64\tflathub\n")

    user_pkg = _fp_pkg("com.spotify.Client", "1.2.45", scope=Scope.USER)
    sys_pkg = _fp_pkg("org.gimp.GIMP", "3.2.8", scope=Scope.SYSTEM)

    with pytest.raises(PartialFailure) as exc_info:
        await FlatpakAdapter().outdated([user_pkg, sys_pkg], runner)

    assert exc_info.value.updates == (Update(package=sys_pkg, latest="3.3.0"),)
    assert len(exc_info.value.errors) == 1
    assert "flatpak:" in exc_info.value.errors[0]


def test_parse_updates_returns_appid_arch_branch_version() -> None:
    stdout = "org.gimp.GIMP\t3.3.0\tbeta\tx86_64\tflathub-beta\n"
    assert _parse_updates(stdout) == [("org.gimp.GIMP", "x86_64", "beta", "3.3.0")]


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "not-tsv\n",
        "org.gimp.GIMP\t3.3.0\tstable\tflathub\n",
        "org.gimp.GIMP\t3.3.0\tstable\tx86_64\tflathub\textra\n",
        "\t3.3.0\tstable\tx86_64\tflathub\n",
        "badid\t3.3.0\tstable\tx86_64\tflathub\n",
        "org.gimp.GIMP\t3.3.0\t\tx86_64\tflathub\n",
        "org.gimp.GIMP\t3.3.0\tstable\t\tflathub\n",
        "org.gimp.GIMP\t3.3.0\tstable\tx86_64\t\n",
    ],
)
def test_parse_updates_malformed_raises_value_error(bad_stdout: str) -> None:
    with pytest.raises(ValueError, match="flatpak:"):
        _parse_updates(bad_stdout)


def test_target_name_and_target_for_helpers() -> None:
    adapter = FlatpakAdapter()
    sys_pkg = _fp_pkg(
        "org.gimp.GIMP",
        "3.2.8",
        scope=Scope.SYSTEM,
        source="flathub",
        arch="x86_64",
        branch="stable",
    )
    user_pkg = _fp_pkg(
        "org.example.Nightly",
        "master",
        scope=Scope.USER,
        source="flathub-beta",
        arch="x86_64",
        branch="beta",
    )
    no_ref = _fp_pkg(
        "org.example.App",
        "1.0",
        scope=Scope.USER,
        source=None,
        arch=None,
        branch=None,
    )
    partial_ref = _fp_pkg(
        "org.example.Partial",
        "1.0",
        scope=Scope.USER,
        source="flathub",
        arch="x86_64",
        branch=None,
    )

    assert target_name(sys_pkg) == "system:org.gimp.GIMP/x86_64/stable"
    assert target_name(sys_pkg, with_remote=True) == "system:flathub/org.gimp.GIMP/x86_64/stable"
    assert target_name(user_pkg) == "user:org.example.Nightly/x86_64/beta"
    assert (
        target_name(user_pkg, with_remote=True)
        == "user:flathub-beta/org.example.Nightly/x86_64/beta"
    )
    assert target_name(no_ref) == "user:org.example.App"
    assert target_name(no_ref, with_remote=True) == "user:flathub/org.example.App"
    assert target_name(partial_ref, with_remote=True) == "user:flathub/org.example.Partial"

    assert adapter.target_for(sys_pkg) == "org.gimp.GIMP/x86_64/stable"
    assert adapter.target_for(user_pkg) == "org.example.Nightly/x86_64/beta"
    assert adapter.target_for(no_ref) == "org.example.App"
    assert adapter.target_for(partial_ref) == "org.example.Partial"


def test_split_ref_valid_and_invalid() -> None:
    assert _split_ref("org.gimp.GIMP") == ("org.gimp.GIMP", None, None)
    assert _split_ref("org.gimp.GIMP/x86_64/beta") == ("org.gimp.GIMP", "x86_64", "beta")
    assert _split_ref("org.gimp.GIMP/aarch64/23.08-rc.1_foo") == (
        "org.gimp.GIMP",
        "aarch64",
        "23.08-rc.1_foo",
    )

    for bad in (
        "",
        "org.gimp.GIMP/x86_64",
        "org.gimp.GIMP/x86_64/beta/extra",
        "org.gimp.GIMP//beta",
        "org.gimp.GIMP/x86_64/",
        "org.gimp.GIMP/x86-64/beta",
        "org.gimp.GIMP/x86_64/beta;rm",
        "org.gimp.GIMP/x86_64/beta space",
        "badid/x86_64/beta",
    ):
        with pytest.raises(ValueError, match="flatpak:"):
            _split_ref(bad)


@pytest.mark.parametrize(
    ("op", "name", "version", "expected_step", "expected_argv"),
    [
        (
            "install",
            "org.gimp.GIMP",
            None,
            Step("flatpak", "install", "flathub/org.gimp.GIMP", None, Scope.USER, False, True),
            ("flatpak", "install", "-y", "--noninteractive", "--user", "flathub", "org.gimp.GIMP"),
        ),
        (
            "install",
            "user:flathub-beta/org.gimp.GIMP",
            "ignored",
            Step("flatpak", "install", "flathub-beta/org.gimp.GIMP", None, Scope.USER, False, True),
            (
                "flatpak",
                "install",
                "-y",
                "--noninteractive",
                "--user",
                "flathub-beta",
                "org.gimp.GIMP",
            ),
        ),
        (
            "install",
            "system:org.gimp.GIMP",
            None,
            Step("flatpak", "install", "flathub/org.gimp.GIMP", None, Scope.SYSTEM, True, True),
            (
                "flatpak",
                "install",
                "-y",
                "--noninteractive",
                "--system",
                "flathub",
                "org.gimp.GIMP",
            ),
        ),
        (
            "install",
            "system:fedora/org.gimp.GIMP",
            None,
            Step("flatpak", "install", "fedora/org.gimp.GIMP", None, Scope.SYSTEM, True, True),
            ("flatpak", "install", "-y", "--noninteractive", "--system", "fedora", "org.gimp.GIMP"),
        ),
        (
            "install",
            "user:flathub-beta/org.gimp.GIMP/x86_64/beta",
            None,
            Step(
                "flatpak",
                "install",
                "flathub-beta/org.gimp.GIMP/x86_64/beta",
                None,
                Scope.USER,
                False,
                True,
            ),
            (
                "flatpak",
                "install",
                "-y",
                "--noninteractive",
                "--user",
                "flathub-beta",
                "org.gimp.GIMP/x86_64/beta",
            ),
        ),
        (
            "install",
            "system:flathub/org.gimp.GIMP/x86_64/stable",
            None,
            Step(
                "flatpak",
                "install",
                "flathub/org.gimp.GIMP/x86_64/stable",
                None,
                Scope.SYSTEM,
                True,
                True,
            ),
            (
                "flatpak",
                "install",
                "-y",
                "--noninteractive",
                "--system",
                "flathub",
                "org.gimp.GIMP/x86_64/stable",
            ),
        ),
        (
            "upgrade",
            "org.gimp.GIMP",
            "3.3.0",
            Step("flatpak", "upgrade", "org.gimp.GIMP", None, Scope.USER, False, False),
            ("flatpak", "update", "-y", "--noninteractive", "--user", "org.gimp.GIMP"),
        ),
        (
            "upgrade",
            "system:com.bitwarden.desktop",
            "2026.11.0 (new build)",
            Step(
                "flatpak",
                "upgrade",
                "com.bitwarden.desktop",
                None,
                Scope.SYSTEM,
                True,
                False,
            ),
            ("flatpak", "update", "-y", "--noninteractive", "--system", "com.bitwarden.desktop"),
        ),
        (
            "upgrade",
            "user:org.gimp.GIMP/x86_64/beta",
            "3.2.10-beta (new build)",
            Step(
                "flatpak",
                "upgrade",
                "org.gimp.GIMP/x86_64/beta",
                None,
                Scope.USER,
                False,
                False,
            ),
            ("flatpak", "update", "-y", "--noninteractive", "--user", "org.gimp.GIMP/x86_64/beta"),
        ),
        (
            "remove",
            "org.gimp.GIMP",
            "3.2.8",
            Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.USER, False, True),
            ("flatpak", "uninstall", "-y", "--noninteractive", "--user", "org.gimp.GIMP"),
        ),
        (
            "remove",
            "system:org.gimp.GIMP",
            None,
            Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.SYSTEM, True, True),
            ("flatpak", "uninstall", "-y", "--noninteractive", "--system", "org.gimp.GIMP"),
        ),
        (
            "remove",
            "system:org.gimp.GIMP/x86_64/beta",
            None,
            Step("flatpak", "remove", "org.gimp.GIMP/x86_64/beta", None, Scope.SYSTEM, True, True),
            (
                "flatpak",
                "uninstall",
                "-y",
                "--noninteractive",
                "--system",
                "org.gimp.GIMP/x86_64/beta",
            ),
        ),
    ],
)
def test_plan_and_argv_for_all_ops_and_scopes(
    op: Op,
    name: str,
    version: str | None,
    expected_step: Step,
    expected_argv: tuple[str, ...],
) -> None:
    adapter = FlatpakAdapter()
    steps = adapter.plan(op, name, version)
    assert steps == [expected_step]
    assert argv_for(steps[0]) == expected_argv


@pytest.mark.parametrize("scope", [Scope.USER, Scope.SYSTEM])
@pytest.mark.parametrize(
    ("op", "target", "version"),
    [
        ("install", "org.gimp.GIMP", None),
        ("install", "flathub/org.gimp.GIMP", None),
        ("install", "flathub-beta/org.gimp.GIMP/x86_64/beta", None),
        ("upgrade", "org.gimp.GIMP", None),
        ("upgrade", "org.gimp.GIMP", "3.0.4 (new build)"),
        ("upgrade", "org.gimp.GIMP/x86_64/beta", "3.2.10-beta"),
        ("remove", "org.gimp.GIMP", None),
        ("remove", "org.gimp.GIMP/x86_64/beta", None),
    ],
)
def test_plan_round_trip(op: Op, target: str, version: str | None, scope: Scope) -> None:
    adapter = FlatpakAdapter()
    steps = adapter.plan(op, target, version, scope=scope)
    assert len(steps) == 1
    step = steps[0]
    assert adapter.plan(step.op, step.name, step.version, scope=step.scope) == [step]


def test_plan_unknown_op_raises_unsupported() -> None:
    adapter = FlatpakAdapter()
    with pytest.raises(Unsupported):
        adapter.plan(cast(Op, "reinstall"), "org.gimp.GIMP")


def test_validate_name_accepts_max_length_255_and_rejects_256() -> None:
    app_255 = "com.example." + "a" * (255 - len("com.example."))
    assert len(app_255) == 255
    assert validate_name(app_255) == app_255

    app_256 = app_255 + "a"
    assert len(app_256) == 256
    with pytest.raises(ValueError, match="flatpak:"):
        validate_name(app_256)


_BAD_NAMES = [
    "",
    "-rf",
    "a b",
    "a;b",
    "$(x)",
    "a\nb",
    "a|b",
    "`x`",
    "org.gimp",
    "single",
    "1org.gimp.GIMP",
    "org.1gimp.GIMP",
    "org.-gimp.GIMP",
    "org.gimp.GIMP\n",
    "org.gimp.GIMP;rm",
    "org.gimp.GIMP&",
    "org.gimp.GIMP'x'",
    'org.gimp.GIMP"x"',
    "org.gimp.GIMP\\x",
    "org.gimp.GIMP*",
    "org.gimp.GIMP?",
    "com.example." + "a" * 244,
]


@pytest.mark.parametrize("bad_name", _BAD_NAMES)
@pytest.mark.parametrize("op", ["install", "upgrade", "remove"])
def test_plan_and_argv_for_reject_bad_names(bad_name: str, op: Op) -> None:
    adapter = FlatpakAdapter()
    with pytest.raises(ValueError, match="flatpak:"):
        adapter.plan(op, bad_name)

    step_name = f"flathub/{bad_name}" if op == "install" else bad_name
    hand_built = Step("flatpak", op, step_name, None, Scope.USER, False)
    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(hand_built)


@pytest.mark.parametrize(
    "bad_remote",
    [
        "",
        "-rf",
        ".hidden",
        "a b",
        "a;b",
        "$(x)",
        "a\nb",
        "a|b",
        "`x`",
        "flathub/sub",
        "flathub:extra",
    ],
)
def test_bad_remote_rejected_by_validate_plan_and_argv_for(bad_remote: str) -> None:
    with pytest.raises(ValueError, match="flatpak:"):
        validate_remote(bad_remote)

    adapter = FlatpakAdapter()
    with pytest.raises(ValueError, match="flatpak:"):
        adapter.plan("install", f"{bad_remote}/org.gimp.GIMP")

    hand_built = Step("flatpak", "install", f"{bad_remote}/org.gimp.GIMP", None, Scope.USER, False)
    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(hand_built)


@pytest.mark.parametrize(
    ("op", "bad_target"),
    [
        ("install", "extra:org.gimp.GIMP"),
        ("install", ":org.gimp.GIMP"),
        ("install", "user:system:org.gimp.GIMP"),
        ("install", "flathub/sub/org.gimp.GIMP"),
        ("install", "flathub/org.gimp.GIMP/x86_64/beta/extra"),
        ("install", "flathub/org.gimp.GIMP/x86-64/beta"),
        ("install", "flathub/org.gimp.GIMP/x86_64/"),
        ("remove", "flathub/org.gimp.GIMP"),
        ("upgrade", "flathub/org.gimp.GIMP"),
        ("remove", "org.gimp.GIMP/x86-64/beta"),
        ("upgrade", "org.gimp.GIMP/x86_64/beta;rm"),
        ("remove", "org.gimp.GIMP/x86_64/beta/extra"),
        ("remove", "extra:org.gimp.GIMP"),
    ],
)
def test_plan_rejects_bad_scope_and_remote_shapes(op: Op, bad_target: str) -> None:
    with pytest.raises(ValueError, match="flatpak:"):
        FlatpakAdapter().plan(op, bad_target)


def test_argv_for_rejects_wrong_manager_root_mismatch_missing_remote_and_op() -> None:
    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(Step("apt", "remove", "org.gimp.GIMP", None, Scope.SYSTEM, True))

    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.USER, True))

    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.SYSTEM, False))

    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(Step("flatpak", "install", "org.gimp.GIMP", None, Scope.USER, False))

    with pytest.raises(ValueError, match="flatpak:"):
        argv_for(Step("flatpak", cast(Op, "purge"), "org.gimp.GIMP", None, Scope.USER, False))


async def test_execute_success_failure_and_root_flag() -> None:
    adapter = FlatpakAdapter()
    user_step = adapter.plan("install", "org.gimp.GIMP")[0]
    sys_step = adapter.plan("remove", "system:org.gimp.GIMP")[0]

    runner = RecordingRunner()
    runner.add(
        ("flatpak", "install", "-y", "--noninteractive", "--user", "flathub", "org.gimp.GIMP"),
        stdout="Installed org.gimp.GIMP\n",
        stderr="",
        returncode=0,
    )
    runner.add(
        ("flatpak", "uninstall", "-y", "--noninteractive", "--system", "org.gimp.GIMP"),
        stdout="",
        stderr="error: Not installed\n",
        returncode=1,
    )

    res_ok = await adapter.execute(user_step, runner)
    assert res_ok == StepResult(
        step=user_step,
        ok=True,
        returncode=0,
        stdout="Installed org.gimp.GIMP\n",
        stderr="",
    )

    res_fail = await adapter.execute(sys_step, runner)
    assert res_fail == StepResult(
        step=sys_step,
        ok=False,
        returncode=1,
        stdout="",
        stderr="error: Not installed\n",
    )

    assert runner.calls == [
        (
            ("flatpak", "install", "-y", "--noninteractive", "--user", "flathub", "org.gimp.GIMP"),
            False,
        ),
        (
            ("flatpak", "uninstall", "-y", "--noninteractive", "--system", "org.gimp.GIMP"),
            True,
        ),
    ]


def test_inverse_all_cases() -> None:
    adapter = FlatpakAdapter()

    # install, before=None -> remove same appid & scope
    inst_user = adapter.plan("install", "flathub-beta/org.gimp.GIMP")[0]
    assert adapter.inverse(inst_user, None) == [
        Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.USER, False, True)
    ]

    # install with 4-part ref, before=None -> remove same <appid>/<arch>/<branch>
    inst_ref = adapter.plan("install", "user:flathub-beta/org.gimp.GIMP/x86_64/beta")[0]
    assert adapter.inverse(inst_ref, None) == [
        Step("flatpak", "remove", "org.gimp.GIMP/x86_64/beta", None, Scope.USER, False, True)
    ]

    inst_sys = adapter.plan("install", "system:flathub/org.gimp.GIMP")[0]
    assert adapter.inverse(inst_sys, None) == [
        Step("flatpak", "remove", "org.gimp.GIMP", None, Scope.SYSTEM, True, True)
    ]

    # install, before given -> [] (no PIN_VERSION)
    prior = _fp_pkg(
        "org.gimp.GIMP",
        "3.2.8",
        scope=Scope.SYSTEM,
        source="flathub",
        arch="x86_64",
        branch="stable",
    )
    assert adapter.inverse(inst_sys, prior) == []

    # remove, before given -> install from before.source with arch/branch in before.scope
    rem_sys = adapter.plan("remove", "system:org.gimp.GIMP/x86_64/stable")[0]
    assert adapter.inverse(rem_sys, prior) == [
        Step(
            "flatpak",
            "install",
            "flathub/org.gimp.GIMP/x86_64/stable",
            None,
            Scope.SYSTEM,
            True,
            True,
        )
    ]

    prior_custom = _fp_pkg(
        "org.example.Nightly",
        "master",
        scope=Scope.USER,
        source="flathub-beta",
        arch="x86_64",
        branch="beta",
    )
    rem_user = adapter.plan("remove", "org.example.Nightly/x86_64/beta")[0]
    assert adapter.inverse(rem_user, prior_custom) == [
        Step(
            "flatpak",
            "install",
            "flathub-beta/org.example.Nightly/x86_64/beta",
            None,
            Scope.USER,
            False,
            True,
        )
    ]

    prior_no_source_or_ref = _fp_pkg(
        "org.example.App", "1.0", scope=Scope.USER, source=None, arch=None, branch=None
    )
    assert adapter.inverse(
        adapter.plan("remove", "org.example.App")[0], prior_no_source_or_ref
    ) == [Step("flatpak", "install", "flathub/org.example.App", None, Scope.USER, False, True)]

    # remove, before=None -> []
    assert adapter.inverse(rem_sys, None) == []

    # upgrade -> [] whether before is None or given
    upg = adapter.plan("upgrade", "system:org.gimp.GIMP", "3.3.0")[0]
    assert adapter.inverse(upg, None) == []
    assert adapter.inverse(upg, prior) == []

    # wrong manager -> ValueError
    with pytest.raises(ValueError, match="flatpak:"):
        adapter.inverse(Step("apt", "remove", "org.gimp.GIMP", None, Scope.SYSTEM, True), prior)


@pytest.mark.parametrize("ver", ["3.3.0", "3.0.4 (new build)", "", "1.0;rm"])
def test_upgrade_plan_drops_version_and_argv_for_rejects_version(ver: str) -> None:
    step = FlatpakAdapter().plan("upgrade", "system:org.gimp.GIMP", ver)[0]
    assert step.version is None
    assert argv_for(step) == (
        "flatpak",
        "update",
        "-y",
        "--noninteractive",
        "--system",
        "org.gimp.GIMP",
    )

    forged = Step("flatpak", "upgrade", "org.gimp.GIMP", ver, Scope.SYSTEM, True, False)
    with pytest.raises(ValueError, match="upgrade steps carry no version"):
        argv_for(forged)
