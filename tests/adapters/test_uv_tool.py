from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from overpkg.core.adapter import Adapter
from overpkg.core.adapters.uv_tool import UvToolAdapter, _argv
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

LIST_ARGV = ("uv", "tool", "list", "--show-paths")
OUTDATED_ARGV = ("uv", "tool", "list", "--outdated")


def test_adapter_metadata_and_protocol() -> None:
    adapter = UvToolAdapter()
    assert isinstance(adapter, Adapter)
    assert adapter.id == "uv-tool"
    assert adapter.command == "uv"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE)
    assert Cap.SIMULATE not in adapter.caps


async def test_available_delegates_to_which(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = UvToolAdapter()
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/uv" if cmd == "uv" else None)
    assert await adapter.available() is True

    monkeypatch.setattr(shutil, "which", lambda cmd: None)
    assert await adapter.available() is False


async def test_list_installed_recorded_output() -> None:
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout=fixture("uv-tool/list-show-paths.txt"))

    pkgs = await UvToolAdapter().list_installed(runner)

    assert runner.calls == [(LIST_ARGV, False)]
    assert pkgs == [
        Installed(
            manager="uv-tool",
            name="graphifyy",
            version="0.9.76",
            scope=Scope.USER,
            binaries=(
                Path("/home/user/.local/bin/graphify"),
                Path("/home/user/.local/bin/graphify-mcp"),
            ),
            explicit=True,
            source=None,
        )
    ]


async def test_list_installed_preserves_symlink_path_unresolved(tmp_path: Path) -> None:
    target = tmp_path / "tools" / "ruff" / "bin" / "ruff"
    target.parent.mkdir(parents=True)
    target.write_text("#!/bin/sh\n", encoding="utf-8")
    link = tmp_path / "bin" / "ruff"
    link.parent.mkdir(parents=True)
    link.symlink_to(target)

    stdout = f"ruff v0.6.0 ({tmp_path / 'tools' / 'ruff'})\n- ruff ({link})\n"
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout=stdout)

    pkgs = await UvToolAdapter().list_installed(runner)

    assert len(pkgs) == 1
    assert pkgs[0].binaries == (link,)
    assert pkgs[0].binaries[0] != target


async def test_list_installed_edge_cases() -> None:
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout=fixture("uv-tool/list-show-paths-edge-cases.txt"))

    pkgs = await UvToolAdapter().list_installed(runner)

    assert pkgs == [
        Installed(
            manager="uv-tool",
            name="graphifyy",
            version="0.9.76",
            scope=Scope.USER,
            binaries=(
                Path("/home/user/.local/bin/graphify"),
                Path("/home/user/.local/bin/graphify-mcp"),
            ),
            explicit=True,
        ),
        Installed(
            manager="uv-tool",
            name="empty-plugin",
            version="1.2.0",
            scope=Scope.USER,
            binaries=(),
            explicit=True,
        ),
        Installed(
            manager="uv-tool",
            name="ruff",
            version="0.6.0",
            scope=Scope.USER,
            binaries=(Path("/home/user/.local/bin/ruff"),),
            explicit=True,
        ),
        Installed(
            manager="uv-tool",
            name="black",
            version="24.10.0",
            scope=Scope.USER,
            binaries=(
                Path("/home/user/.local/bin/black"),
                Path("/home/user/.local/bin/blackd"),
            ),
            explicit=True,
        ),
    ]


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("", "No tools installed\n"),
        (fixture("uv-tool/list-show-paths-empty.txt"), ""),
        ("warning: `/home/user/.local/bin` is not on your PATH\nNo tools installed\n", ""),
    ],
)
async def test_list_installed_empty(stdout: str, stderr: str) -> None:
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout=stdout, stderr=stderr)

    assert await UvToolAdapter().list_installed(runner) == []


async def test_list_installed_raises_on_failed_command() -> None:
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout="", returncode=2, stderr="error: corrupted receipt")

    with pytest.raises(CommandFailed, match="corrupted receipt"):
        await UvToolAdapter().list_installed(runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "not a valid uv output\n",
        "- orphan (/home/user/.local/bin/orphan)\n",
        "graphifyy v0.9.76 (/home/user/.local/share/uv/tools/graphifyy)\n- graphify\n",
        "graphifyy v0.9.76\n",
        "graphifyy (/home/user/.local/share/uv/tools/graphifyy)\n",
        "graphifyy v0.9.76 (/home/user/.local/share/uv/tools/graphifyy)\nNo tools installed\n",
    ],
)
async def test_list_installed_raises_on_unparseable_output(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(LIST_ARGV, stdout=bad_stdout)

    with pytest.raises(ValueError):
        await UvToolAdapter().list_installed(runner)


async def test_outdated_recorded_output() -> None:
    runner = RecordingRunner()
    runner.add(OUTDATED_ARGV, stdout=fixture("uv-tool/list-outdated.txt"))
    installed = Installed(
        manager="uv-tool",
        name="graphifyy",
        version="0.9.76",
        scope=Scope.USER,
        binaries=(
            Path("/home/user/.local/bin/graphify"),
            Path("/home/user/.local/bin/graphify-mcp"),
        ),
    )

    updates = await UvToolAdapter().outdated([installed], runner)

    assert runner.calls == [(OUTDATED_ARGV, False)]
    assert updates == [Update(package=installed, latest="0.9.129")]


async def test_outdated_ignores_other_managers_without_running_uv() -> None:
    runner = RecordingRunner()
    foreign = [pkg("ruff", manager="pipx", version="0.5.0"), pkg("git", manager="apt")]

    assert await UvToolAdapter().outdated(foreign, runner) == []
    assert runner.calls == []


async def test_outdated_mixed_edge_cases() -> None:
    runner = RecordingRunner()
    runner.add(OUTDATED_ARGV, stdout=fixture("uv-tool/list-outdated-mixed.txt"))

    p_graphifyy = pkg("graphifyy", manager="uv-tool", version="0.9.76")
    p_empty = pkg("empty-plugin", manager="uv-tool", version="1.2.0")
    p_ruff = pkg("ruff", manager="uv-tool", version="0.6.0")
    p_norm = pkg("My_Tool", manager="uv-tool", version="1.0.0")
    p_already_latest = pkg("my-tool", manager="uv-tool", version="2.0.0")
    p_foreign = pkg("graphifyy", manager="pipx", version="0.9.76")

    updates = await UvToolAdapter().outdated(
        [p_graphifyy, p_empty, p_ruff, p_norm, p_already_latest, p_foreign],
        runner,
    )

    assert updates == [
        Update(package=p_graphifyy, latest="0.9.129"),
        Update(package=p_empty, latest="1.3.0a1"),
        Update(package=p_norm, latest="2.0.0"),
    ]


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "No tools installed\n",
        "warning: offline cache used\n",
    ],
)
async def test_outdated_empty_output(stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(OUTDATED_ARGV, stdout=stdout)

    updates = await UvToolAdapter().outdated(
        [pkg("graphifyy", manager="uv-tool", version="0.9.76")], runner
    )

    assert updates == []


async def test_outdated_raises_on_failed_command() -> None:
    runner = RecordingRunner()
    runner.add(OUTDATED_ARGV, stdout="", returncode=1, stderr="error: network failure")

    with pytest.raises(CommandFailed, match="network failure"):
        await UvToolAdapter().outdated(
            [pkg("graphifyy", manager="uv-tool", version="0.9.76")], runner
        )


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "unexpected garbage\n",
        "- orphan\n",
        "graphifyy v0.9.76 [latest: not-a-version]\n",
        "graphifyy v0.9.76 [latest: 0.9.129]\nNo tools installed\n",
    ],
)
async def test_outdated_raises_on_unparseable_output(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(OUTDATED_ARGV, stdout=bad_stdout)

    with pytest.raises(ValueError):
        await UvToolAdapter().outdated(
            [pkg("graphifyy", manager="uv-tool", version="0.9.76")], runner
        )


@pytest.mark.parametrize(
    ("op", "name", "version", "expected_argv"),
    [
        ("install", "ruff", None, ["uv", "tool", "install", "ruff"]),
        ("install", "ruff", "0.6.0", ["uv", "tool", "install", "ruff==0.6.0"]),
        ("upgrade", "ruff", None, ["uv", "tool", "upgrade", "ruff"]),
        ("upgrade", "ruff", "0.6.0", ["uv", "tool", "upgrade", "ruff"]),
        ("remove", "ruff", None, ["uv", "tool", "uninstall", "ruff"]),
        ("remove", "ruff", "0.6.0", ["uv", "tool", "uninstall", "ruff"]),
    ],
)
def test_plan_and_argv_for_every_op(
    op: Op, name: str, version: str | None, expected_argv: list[str]
) -> None:
    adapter = UvToolAdapter()
    steps = adapter.plan(op, name, version)
    assert steps == [
        Step(
            manager="uv-tool",
            op=op,
            name=name,
            version=version,
            scope=Scope.USER,
            needs_root=False,
        )
    ]
    assert _argv(steps[0]) == expected_argv


@pytest.mark.parametrize("name", ["ruff", "pre-commit", "zope.interface"])
def test_plan_accepts_valid_names(name: str) -> None:
    steps = UvToolAdapter().plan("install", name)
    assert len(steps) == 1
    assert steps[0].name == name
    assert steps[0].scope is Scope.USER
    assert steps[0].needs_root is False


@pytest.mark.parametrize(
    "bad_name",
    [
        "-g",
        "--prefix=/",
        "a b",
        "x;y",
        "",
        "../x",
        "@scope/../x",
        "@/x",
        "a" * 101,
    ],
)
def test_plan_and_argv_reject_invalid_names(bad_name: str) -> None:
    adapter = UvToolAdapter()
    with pytest.raises(ValueError):
        adapter.plan("install", bad_name)
    with pytest.raises(ValueError):
        _argv(Step("uv-tool", "install", bad_name, None, Scope.USER, needs_root=False))


@pytest.mark.parametrize("bad_version", ["1.0 x", "-1", ">=1", "", "1" * 65])
def test_plan_and_argv_reject_invalid_versions(bad_version: str) -> None:
    adapter = UvToolAdapter()
    with pytest.raises(ValueError):
        adapter.plan("install", "ruff", bad_version)
    with pytest.raises(ValueError):
        _argv(Step("uv-tool", "install", "ruff", bad_version, Scope.USER, needs_root=False))


async def test_execute_runs_expected_argv_without_root() -> None:
    adapter = UvToolAdapter()
    step = adapter.plan("install", "ruff", "0.6.0")[0]
    runner = RecordingRunner()
    expected = ("uv", "tool", "install", "ruff==0.6.0")
    runner.add(expected, stdout="Installed 1 executable: ruff\n")

    res = await adapter.execute(step, runner)

    assert runner.calls == [(expected, False)]
    assert res == StepResult(
        step=step,
        ok=True,
        returncode=0,
        stdout="Installed 1 executable: ruff\n",
        stderr="",
    )


async def test_execute_nonzero_exit_returns_failed_step_result() -> None:
    adapter = UvToolAdapter()
    step = adapter.plan("remove", "ruff")[0]
    runner = RecordingRunner()
    expected = ("uv", "tool", "uninstall", "ruff")
    runner.add(expected, stdout="", returncode=2, stderr="error: `ruff` is not installed\n")

    res = await adapter.execute(step, runner)

    assert runner.calls == [(expected, False)]
    assert res.ok is False
    assert res.returncode == 2
    assert res.stderr == "error: `ruff` is not installed\n"


async def test_execute_rejects_needs_root_or_wrong_manager() -> None:
    adapter = UvToolAdapter()
    runner = RecordingRunner()

    root_step = Step("uv-tool", "install", "ruff", None, Scope.USER, needs_root=True)
    with pytest.raises(ValueError):
        await adapter.execute(root_step, runner)

    wrong_mgr_step = Step("pipx", "install", "ruff", None, Scope.USER, needs_root=False)
    with pytest.raises(ValueError):
        await adapter.execute(wrong_mgr_step, runner)

    assert runner.calls == []


def test_inverse_steps() -> None:
    adapter = UvToolAdapter()

    install_step = adapter.plan("install", "ruff", "0.6.0")[0]
    assert adapter.inverse(install_step, None) == [
        Step("uv-tool", "remove", "ruff", None, Scope.USER, needs_root=False)
    ]

    before = pkg("ruff", manager="uv-tool", version="0.5.0")
    remove_step = adapter.plan("remove", "ruff")[0]
    assert adapter.inverse(remove_step, before) == [
        Step("uv-tool", "install", "ruff", "0.5.0", Scope.USER, needs_root=False)
    ]

    upgrade_step = adapter.plan("upgrade", "ruff")[0]
    assert adapter.inverse(upgrade_step, before) == [
        Step("uv-tool", "install", "ruff", "0.5.0", Scope.USER, needs_root=False)
    ]
    assert adapter.inverse(upgrade_step, None) == []
