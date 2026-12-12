from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from overpkg.core.adapter import Adapter, PartialFailure
from overpkg.core.adapters.pipx import PipxAdapter, _argv, _is_newer, _parse_version
from overpkg.core.http import HttpError
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

BIN_DIR = Path("/home/user/.local/bin")


def test_adapter_metadata_and_no_arg_construction() -> None:
    adapter = PipxAdapter()
    assert isinstance(adapter, Adapter)
    assert adapter.id == "pipx"
    assert adapter.command == "pipx"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE)
    assert Cap.SIMULATE not in adapter.caps


async def test_list_installed_real_fixture() -> None:
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list.json"))

    adapter = PipxAdapter(bin_dir=BIN_DIR)
    pkgs = await adapter.list_installed(runner)

    assert runner.calls == [(("pipx", "list", "--json"), False)]
    assert len(pkgs) == 1
    ansible = pkgs[0]
    assert ansible.manager == "pipx"
    assert ansible.name == "ansible"
    assert ansible.version == "13.5.0"
    assert ansible.scope is Scope.USER
    assert ansible.explicit is True
    assert ansible.source is None
    assert ansible.binaries == (
        BIN_DIR / "ansible-community",
        BIN_DIR / "ansible",
        BIN_DIR / "ansible-config",
        BIN_DIR / "ansible-console",
        BIN_DIR / "ansible-doc",
        BIN_DIR / "ansible-galaxy",
        BIN_DIR / "ansible-inventory",
        BIN_DIR / "ansible-playbook",
        BIN_DIR / "ansible-pull",
        BIN_DIR / "ansible-test",
        BIN_DIR / "ansible-vault",
    )


async def test_list_installed_does_not_resolve_symlinks(tmp_path: Path) -> None:
    venv_bin = tmp_path / "venvs" / "ansible" / "bin"
    venv_bin.mkdir(parents=True)
    target = venv_bin / "ansible-community"
    target.write_text("#!/bin/sh\n", encoding="utf-8")

    exposed_dir = tmp_path / "exposed_bin"
    exposed_dir.mkdir()
    link = exposed_dir / "ansible-community"
    link.symlink_to(target)

    listing = fixture("pipx/list.json").replace(
        "/home/user/.local/share/pipx/venvs", str(tmp_path / "venvs")
    )
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=listing)

    pkgs = await PipxAdapter(bin_dir=exposed_dir).list_installed(runner)
    assert link in pkgs[0].binaries
    assert target not in pkgs[0].binaries


async def test_list_installed_skips_foreign_file_pipx_did_not_install(tmp_path: Path) -> None:
    exposed_dir = tmp_path / "exposed_bin"
    exposed_dir.mkdir()
    foreign = exposed_dir / "ansible-community"
    foreign.write_text("#!/bin/sh\necho mine\n", encoding="utf-8")

    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list.json"))

    pkgs = await PipxAdapter(bin_dir=exposed_dir).list_installed(runner)
    assert foreign not in pkgs[0].binaries


async def test_list_installed_keeps_healthy_venvs_when_pipx_exits_1() -> None:
    runner = RecordingRunner()
    runner.add(
        ["pipx", "list", "--json"],
        stdout=fixture("pipx/list.json"),
        returncode=1,
        stderr="venv broken-tool has an invalid python interpreter",
    )
    with pytest.raises(PartialFailure, match="invalid python interpreter") as info:
        await PipxAdapter(bin_dir=BIN_DIR).list_installed(runner)
    assert [p.name for p in info.value.packages] == ["ansible"]


async def test_outdated_keeps_other_updates_when_one_lookup_fails() -> None:
    async def fetch(url: str) -> Any:
        if "missing" in url:
            raise HttpError(f"GET {url}: HTTP Error 404: Not Found")
        return {"info": {"version": "2.0.0"}}

    pkgs = [pkg("missing", "pipx", "1.0.0"), pkg("present", "pipx", "1.0.0")]
    with pytest.raises(PartialFailure, match="missing") as info:
        await PipxAdapter(fetch_json=fetch).outdated(pkgs, RecordingRunner())
    assert [(u.package.name, u.latest) for u in info.value.updates] == [("present", "2.0.0")]


async def test_list_installed_uses_pipx_bin_dir_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    custom_bin = tmp_path / "custom-pipx-bin"
    monkeypatch.setenv("PIPX_BIN_DIR", str(custom_bin))

    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list.json"))

    pkgs = await PipxAdapter().list_installed(runner)
    assert pkgs[0].binaries[0] == custom_bin / "ansible-community"


async def test_list_installed_default_bin_dir_uses_home(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("PIPX_BIN_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))

    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list.json"))

    pkgs = await PipxAdapter().list_installed(runner)
    assert pkgs[0].binaries[0] == tmp_path / ".local" / "bin" / "ansible-community"


async def test_list_installed_empty() -> None:
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list_empty.json"))

    pkgs = await PipxAdapter(bin_dir=BIN_DIR).list_installed(runner)
    assert pkgs == []


async def test_list_installed_mixed_fixture() -> None:
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=fixture("pipx/list_mixed.json"))

    pkgs = await PipxAdapter(bin_dir=BIN_DIR).list_installed(runner)
    by_name = {p.name: p for p in pkgs}

    # Injected package `flake8-bugbear` must NOT appear as a separate entry.
    assert set(by_name) == {
        "black",
        "flake8",
        "local-tool",
        "my-git-tool",
        "pep508-url-tool",
        "ruff",
        "wheel-tool",
    }

    # PyPI packages (plain, pinned, extras) have source=None.
    assert by_name["ruff"].source is None
    assert by_name["ruff"].binaries == (BIN_DIR / "ruff",)

    # `flake8` has include_dependencies=false, so `pycodestyle` is NOT exposed.
    assert by_name["flake8"].source is None
    assert by_name["flake8"].binaries == (BIN_DIR / "flake8",)

    # Suffixed install applies pipx suffix to exposed binary names.
    assert by_name["black"].source is None
    assert by_name["black"].version == "24.10.0"
    assert by_name["black"].binaries == (BIN_DIR / "black-3.11", BIN_DIR / "blackd-3.11")

    # Non-PyPI specs keep their source string.
    assert by_name["my-git-tool"].source == "git+https://github.com/example/my-git-tool.git@main"
    assert (
        by_name["wheel-tool"].source
        == "https://example.com/wheels/wheel_tool-0.4.0-py3-none-any.whl"
    )
    assert (
        by_name["pep508-url-tool"].source == "pep508-url-tool @ https://example.com/pep508.tar.gz"
    )
    assert by_name["local-tool"].source == "/home/user/src/local-tool"


async def test_list_installed_raises_on_nonzero_exit() -> None:
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], returncode=1, stderr="pipx broke")

    with pytest.raises(CommandFailed, match="pipx broke"):
        await PipxAdapter(bin_dir=BIN_DIR).list_installed(runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "not json",
        "[]",
        '{"pipx_spec_version": "0.1"}',
        '{"venvs": []}',
        '{"venvs": {"x": {}}}',
        '{"venvs": {"x": {"metadata": {"main_package": {"package_version": "1.0"}}}}}',
        '{"venvs": {"x": {"metadata": {"main_package": {"package": "x"}}}}}',
        (
            '{"venvs": {"x": {"metadata": {"main_package": '
            '{"package": "x", "package_version": "1.0", "app_paths": [123]}}}}}'
        ),
    ],
)
async def test_list_installed_raises_on_unparseable_output(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(["pipx", "list", "--json"], stdout=bad_stdout)

    with pytest.raises(ValueError, match="pipx:"):
        await PipxAdapter(bin_dir=BIN_DIR).list_installed(runner)


async def test_outdated_filters_manager_and_source_and_compares() -> None:
    seen_urls: list[str] = []
    responses: dict[str, Any] = {
        "https://pypi.org/pypi/ansible/json": json.loads(fixture("pipx/pypi_ansible.json")),
        "https://pypi.org/pypi/ruff/json": {"info": {"version": "0.9.1"}},
        "https://pypi.org/pypi/black/json": {"info": {"version": "24.8.0"}},
    }

    async def fake_fetch(url: str) -> Any:
        seen_urls.append(url)
        return responses[url]

    installed = [
        pkg("ansible", "pipx", "13.5.0"),  # outdated -> 13.6.0
        pkg("ruff", "pipx", "0.9.1"),  # up to date
        pkg("black", "pipx", "24.10.0"),  # newer than PyPI (not outdated)
        Installed(
            manager="pipx",
            name="my-git-tool",
            version="0.1.0",
            scope=Scope.USER,
            source="git+https://github.com/example/my-git-tool.git",
        ),  # skipped because source is not None
        pkg("ripgrep", "cargo", "14.0.0"),  # skipped because manager != pipx
    ]

    adapter = PipxAdapter(fetch_json=fake_fetch)
    updates = await adapter.outdated(installed, RecordingRunner())

    assert sorted(seen_urls) == [
        "https://pypi.org/pypi/ansible/json",
        "https://pypi.org/pypi/black/json",
        "https://pypi.org/pypi/ruff/json",
    ]
    assert updates == [Update(package=installed[0], latest="13.6.0")]


async def test_outdated_empty_targets_makes_no_requests() -> None:
    called = False

    async def fake_fetch(url: str) -> Any:
        nonlocal called
        called = True
        return {}

    adapter = PipxAdapter(fetch_json=fake_fetch)
    result = await adapter.outdated([pkg("rg", "cargo", "14.0.0")], RecordingRunner())
    assert result == []
    assert not called


async def test_outdated_raises_with_package_name_on_fetch_failure() -> None:
    async def failing_fetch(url: str) -> Any:
        raise HttpError(f"GET {url}: HTTP Error 404: Not Found")

    adapter = PipxAdapter(fetch_json=failing_fetch)
    with pytest.raises(PartialFailure, match="no-such-pkg"):
        await adapter.outdated([pkg("no-such-pkg", "pipx", "1.0.0")], RecordingRunner())


@pytest.mark.parametrize(
    "bad_payload",
    [
        [],
        {},
        {"info": "bad"},
        {"info": {}},
        {"info": {"version": ""}},
        {"info": {"version": "not-a-version"}},
    ],
)
async def test_outdated_raises_with_package_name_on_invalid_pypi_payload(bad_payload: Any) -> None:
    async def fake_fetch(url: str) -> Any:
        return bad_payload

    adapter = PipxAdapter(fetch_json=fake_fetch)
    with pytest.raises(PartialFailure, match="broken-pkg"):
        await adapter.outdated([pkg("broken-pkg", "pipx", "1.0.0")], RecordingRunner())


async def test_outdated_bounds_concurrency_to_eight() -> None:
    in_flight = 0
    max_in_flight = 0

    async def slow_fetch(url: str) -> Any:
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {"info": {"version": "2.0.0"}}

    pkgs = [pkg(f"tool-{i}", "pipx", "1.0.0") for i in range(20)]
    updates = await PipxAdapter(fetch_json=slow_fetch).outdated(pkgs, RecordingRunner())

    assert len(updates) == 20
    assert 1 < max_in_flight <= 8


@pytest.mark.parametrize(
    ("older", "newer"),
    [
        ("0.0.0", "0.0.1"),
        ("1.0.0", "1.0.1"),
        ("1.9.0", "1.10.0"),
        ("1.0", "1.0.1"),
        ("1.0.dev0", "1.0.dev1"),
        ("1.0.dev1", "1.0a0"),
        ("1.0a0.dev0", "1.0a0"),
        ("1.0a0", "1.0a0.post0.dev0"),
        ("1.0a0.post0.dev0", "1.0a0.post0"),
        ("1.0a0.post0", "1.0a1"),
        ("1.0alpha1", "1.0beta1"),
        ("1.0b1", "1.0rc1"),
        ("1.0-rc.1", "1.0"),
        ("1.0", "1.0.post0.dev0"),
        ("1.0.post0.dev0", "1.0.post0"),
        ("1.0.post0", "1.0.post1"),
        ("1.0.post1", "1.0.1.dev0"),
        ("2.0", "1!1.0"),
        ("1.0", "1.0+abc"),
        ("1.0+abc", "1.0+1"),
        ("1.0+1", "1.0+2"),
    ],
)
def test_pep440_ordering(older: str, newer: str) -> None:
    assert _is_newer(newer, older) is True
    assert _is_newer(older, newer) is False


@pytest.mark.parametrize(
    ("a", "b"),
    [
        ("1.0", "1.0.0"),
        ("v1.2.3", "1.2.3"),
        ("1.0a", "1.0a0"),
        ("1.0alpha1", "1.0a01"),
        ("1.0c1", "1.0rc1"),
        ("1.0pre1", "1.0preview1"),
        ("1.0-1", "1.0.post1"),
        ("1.0.r2", "1.0.rev2"),
        ("1.0.dev", "1.0.dev0"),
    ],
)
def test_pep440_equality_not_newer(a: str, b: str) -> None:
    assert _parse_version(a) == _parse_version(b)
    assert _is_newer(a, b) is False
    assert _is_newer(b, a) is False


def test_pep440_invalid_version_raises() -> None:
    with pytest.raises(ValueError, match="invalid PEP 440 version"):
        _parse_version("not-a-version")


@pytest.mark.parametrize(
    ("op", "name", "version", "expected_argv"),
    [
        ("install", "ansible-core", None, ["pipx", "install", "ansible-core"]),
        (
            "install",
            "ansible-core",
            "2.18.0",
            ["pipx", "install", "--force", "ansible-core==2.18.0"],
        ),
        ("upgrade", "ansible-core", None, ["pipx", "upgrade", "ansible-core"]),
        ("upgrade", "ansible-core", "2.18.1", ["pipx", "upgrade", "ansible-core"]),
        ("remove", "ansible-core", None, ["pipx", "uninstall", "ansible-core"]),
        ("remove", "ansible-core", "2.18.0", ["pipx", "uninstall", "ansible-core"]),
    ],
)
def test_plan_step_fields_and_argv(
    op: Op, name: str, version: str | None, expected_argv: list[str]
) -> None:
    adapter = PipxAdapter()
    steps = adapter.plan(op, name, version)
    assert steps == [Step("pipx", op, name, version, Scope.USER, needs_root=False)]
    assert steps[0].scope is Scope.USER
    assert steps[0].needs_root is False
    assert _argv(steps[0]) == expected_argv


@pytest.mark.parametrize("name", ["ansible-core", "zope.interface", "Black", "a", "a" * 100])
def test_plan_accepts_typical_package_names(name: str) -> None:
    adapter = PipxAdapter()
    step = adapter.plan("install", name)[0]
    assert step.name == name
    assert _argv(step) == ["pipx", "install", name]


@pytest.mark.parametrize(
    "bad_name",
    ["-v", "--index-url=x", "a b", "x;y", "", "../x", "a/b", "a" * 101],
)
def test_plan_and_argv_reject_invalid_names(bad_name: str) -> None:
    adapter = PipxAdapter()
    with pytest.raises(ValueError, match="pipx:"):
        adapter.plan("install", bad_name)
    bad_step = Step("pipx", "install", bad_name, None, Scope.USER, needs_root=False)
    with pytest.raises(ValueError, match="pipx:"):
        _argv(bad_step)


@pytest.mark.parametrize("bad_version", ["1.0 x", "-1", ">=1", "", "1" * 65])
def test_plan_and_argv_reject_invalid_versions(bad_version: str) -> None:
    adapter = PipxAdapter()
    with pytest.raises(ValueError, match="pipx:"):
        adapter.plan("install", "ansible-core", bad_version)
    bad_step = Step("pipx", "install", "ansible-core", bad_version, Scope.USER, needs_root=False)
    with pytest.raises(ValueError, match="pipx:"):
        _argv(bad_step)


async def test_execute_maps_exit_codes_and_never_uses_root() -> None:
    adapter = PipxAdapter()

    ok_step = adapter.plan("install", "Black", "24.10.0")[0]
    ok_argv = _argv(ok_step)
    ok_runner = RecordingRunner()
    ok_runner.add(ok_argv, stdout="installed package black 24.10.0", returncode=0)

    ok_result = await adapter.execute(ok_step, ok_runner)
    assert ok_runner.calls == [(tuple(ok_argv), False)]
    assert ok_result == StepResult(
        step=ok_step,
        ok=True,
        returncode=0,
        stdout="installed package black 24.10.0",
        stderr="",
    )

    fail_step = adapter.plan("upgrade", "Black")[0]
    fail_argv = _argv(fail_step)
    fail_runner = RecordingRunner()
    fail_runner.add(fail_argv, returncode=101, stderr="Fatal error from pip")

    fail_result = await adapter.execute(fail_step, fail_runner)
    assert fail_runner.calls == [(tuple(fail_argv), False)]
    assert fail_result == StepResult(
        step=fail_step,
        ok=False,
        returncode=101,
        stdout="",
        stderr="Fatal error from pip",
    )


async def test_execute_rejects_needs_root_and_wrong_manager() -> None:
    adapter = PipxAdapter()
    runner = RecordingRunner()

    root_step = Step("pipx", "install", "Black", None, Scope.USER, needs_root=True)
    with pytest.raises(ValueError, match="root"):
        await adapter.execute(root_step, runner)

    other_step = Step("cargo", "install", "Black", None, Scope.USER, needs_root=False)
    with pytest.raises(ValueError, match="cargo"):
        await adapter.execute(other_step, runner)

    assert runner.calls == []


def test_inverse_for_install_remove_and_upgrade() -> None:
    adapter = PipxAdapter()
    before = pkg("Black", "pipx", "1.2.3")

    install_step = adapter.plan("install", "Black", "24.10.0")[0]
    assert adapter.inverse(install_step, None) == [
        Step("pipx", "remove", "Black", None, Scope.USER, needs_root=False)
    ]

    remove_step = adapter.plan("remove", "Black")[0]
    assert adapter.inverse(remove_step, before) == [
        Step("pipx", "install", "Black", "1.2.3", Scope.USER, needs_root=False)
    ]

    upgrade_step = adapter.plan("upgrade", "Black")[0]
    rollback = adapter.inverse(upgrade_step, before)
    assert rollback == [Step("pipx", "install", "Black", "1.2.3", Scope.USER, needs_root=False)]
    assert _argv(rollback[0]) == ["pipx", "install", "--force", "Black==1.2.3"]
    assert adapter.inverse(upgrade_step, None) == []
