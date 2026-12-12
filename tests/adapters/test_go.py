from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from overpkg.core.adapter import CommandResult, PartialFailure, Unsupported
from overpkg.core.adapters.go import (
    GoAdapter,
    argv_for,
    binary_name,
    escape_module_path,
    validate_name,
    validate_version,
)
from overpkg.core.http import HttpError
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

_GO_ENV = ("go", "env", "GOBIN", "GOPATH")


def _make_exec(path: Path) -> Path:
    path.write_bytes(b"#!/bin/sh\n")
    path.chmod(0o755)
    return path


def _go_pkg(
    name: str,
    version: str = "v0.22.0",
    *,
    source: str | None = "golang.org/x/tools/gopls",
) -> Installed:
    return Installed(
        manager="go",
        name=name,
        version=version,
        scope=Scope.USER,
        source=source,
    )


def test_constructible_with_no_args_and_caps() -> None:
    adapter = GoAdapter()
    assert adapter.id == "go"
    assert adapter.command == "go"
    assert adapter.caps == (
        Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE | Cap.PIN_VERSION
    )
    assert Cap.SIMULATE not in adapter.caps


async def test_available_checks_go_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        shutil, "which", lambda cmd: "/usr/local/go/bin/go" if cmd == "go" else None
    )
    assert await GoAdapter().available() is True

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert await GoAdapter().available() is False


@pytest.mark.parametrize(
    ("pkgpath", "expected"),
    [
        ("golang.org/x/tools/gopls", "gopls"),
        ("github.com/foo/bar/v2", "bar"),
        ("github.com/foo/bar/v12", "bar"),
        ("github.com/foo/bar/v2/cmd/baz", "baz"),
        ("example.com/v2", "example.com"),
        ("example.com", "example.com"),
        ("v2", "v2"),
    ],
)
def test_binary_name(pkgpath: str, expected: str) -> None:
    assert binary_name(pkgpath) == expected


@pytest.mark.parametrize("bad", ["", "a/..", "a/.", "/a", "a/", "a//b"])
def test_binary_name_rejects_invalid_paths(bad: str) -> None:
    with pytest.raises(ValueError):
        binary_name(bad)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("golang.org/x/tools/gopls", "golang.org/x/tools/gopls"),
        ("github.com/BurntSushi/toml", "github.com/!burnt!sushi/toml"),
        ("github.com/Azure/azure-sdk", "github.com/!azure/azure-sdk"),
        ("github.com/ABC/XYZ", "github.com/!a!b!c/!x!y!z"),
    ],
)
def test_escape_module_path(raw: str, expected: str) -> None:
    assert escape_module_path(raw) == expected


async def test_list_installed_from_fixtures_using_gobin(tmp_path: Path) -> None:
    gopls_bin = _make_exec(tmp_path / "gopls")
    baz_bin = _make_exec(tmp_path / "baz")
    devel_bin = _make_exec(tmp_path / "mytool-devel")
    replaced_bin = _make_exec(tmp_path / "mytool-replaced")
    script_bin = _make_exec(tmp_path / "not-a-go-bin")
    non_exec = tmp_path / "README.txt"
    non_exec.write_text("notes", encoding="utf-8")
    (tmp_path / "subdir").mkdir()

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")
    runner.add(
        ("go", "version", "-m", str(baz_bin)), stdout=fixture("go/version-m-major-synthetic.txt")
    )
    runner.add(("go", "version", "-m", str(gopls_bin)), stdout=fixture("go/version-m-gopls.txt"))
    runner.add(
        ("go", "version", "-m", str(devel_bin)),
        stdout=fixture("go/version-m-devel-synthetic.txt"),
    )
    runner.add(
        ("go", "version", "-m", str(replaced_bin)),
        stdout=fixture("go/version-m-replaced-synthetic.txt"),
    )
    runner.add(
        ("go", "version", "-m", str(script_bin)),
        returncode=1,
        stderr="not-a-go-bin: Go buildinfo not found\n",
    )

    pkgs = await GoAdapter().list_installed(runner)
    assert pkgs == [
        Installed(
            manager="go",
            name="github.com/foo/bar/v2/cmd/baz",
            version="v2.3.1",
            scope=Scope.USER,
            binaries=(baz_bin,),
            explicit=True,
            source="github.com/foo/bar/v2",
        ),
        Installed(
            manager="go",
            name="golang.org/x/tools/gopls",
            version="v0.22.0",
            scope=Scope.USER,
            binaries=(gopls_bin,),
            explicit=True,
            source="golang.org/x/tools/gopls",
        ),
        Installed(
            manager="go",
            name="example.com/mytool",
            version="(devel)",
            scope=Scope.USER,
            binaries=(devel_bin,),
            explicit=True,
            source="example.com/mytool",
        ),
        Installed(
            manager="go",
            name="example.com/mytool/cmd/mytool",
            version="v1.2.3",
            scope=Scope.USER,
            binaries=(replaced_bin,),
            explicit=True,
            source="example.com/mytool",
        ),
    ]
    # Non-executable file and subdir were never passed to `go version -m`.
    inspected = [argv[3] for argv, _ in runner.calls if argv[:3] == ("go", "version", "-m")]
    assert inspected == [
        str(baz_bin),
        str(gopls_bin),
        str(devel_bin),
        str(replaced_bin),
        str(script_bin),
    ]


async def test_list_installed_falls_back_to_first_gopath_entry(tmp_path: Path) -> None:
    gopath1 = tmp_path / "go1"
    gopath2 = tmp_path / "go2"
    bin_dir = gopath1 / "bin"
    bin_dir.mkdir(parents=True)
    gopls_bin = _make_exec(bin_dir / "gopls")

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"\n{gopath1}{os.pathsep}{gopath2}\n")
    runner.add(("go", "version", "-m", str(gopls_bin)), stdout=fixture("go/version-m-gopls.txt"))

    pkgs = await GoAdapter().list_installed(runner)
    assert len(pkgs) == 1
    assert pkgs[0].binaries == (gopls_bin,)


async def test_list_installed_missing_or_empty_bin_dir_returns_empty(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist"
    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{missing}\n/home/user/go\n")
    assert await GoAdapter().list_installed(runner) == []

    empty = tmp_path / "empty-bin"
    empty.mkdir()
    runner2 = RecordingRunner()
    runner2.add(_GO_ENV, stdout=f"{empty}\n/home/user/go\n")
    assert await GoAdapter().list_installed(runner2) == []


async def test_list_installed_caps_concurrency_at_8(tmp_path: Path) -> None:
    for i in range(20):
        _make_exec(tmp_path / f"tool{i:02d}")

    in_flight = 0
    peak = 0
    gopls_out = fixture("go/version-m-gopls.txt")

    class SlowRunner:
        async def run(
            self, argv: object, *, root: bool = False, check: bool = False
        ) -> CommandResult:
            del root, check
            key = tuple(cast(tuple[str, ...], argv))
            if key == _GO_ENV:
                return CommandResult(key, 0, f"{tmp_path}\n/home/user/go\n", "")
            nonlocal in_flight, peak
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.01)
            in_flight -= 1
            return CommandResult(key, 0, gopls_out, "")

    pkgs = await GoAdapter().list_installed(SlowRunner())
    assert len(pkgs) == 20
    assert peak == 8


async def test_list_installed_go_env_failure_raises_command_failed() -> None:
    runner = RecordingRunner()
    runner.add(_GO_ENV, returncode=1, stderr="go: failed")
    with pytest.raises(CommandFailed):
        await GoAdapter().list_installed(runner)


@pytest.mark.parametrize(
    "bad_env",
    [
        "",
        "/only/one/line\n",
        "\n",
        "\n\n",
        "   \n   \n",
    ],
)
async def test_list_installed_malformed_go_env_raises_value_error(bad_env: str) -> None:
    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=bad_env)
    with pytest.raises(ValueError, match="go:"):
        await GoAdapter().list_installed(runner)


@pytest.mark.parametrize(
    "bad_output",
    [
        "",
        "garbage without colon\n",
        "\tpath\tgolang.org/x/tools/gopls\n\tmod\tgolang.org/x/tools/gopls\tv0.22.0\n",
        "/bin/x: go1.26.4\n\tmod\tgolang.org/x/tools/gopls\tv0.22.0\th1:abc=\n",
        "/bin/x: go1.26.4\n\tpath\tgolang.org/x/tools/gopls\n",
        "/bin/x: go1.26.4\n\tpath\t\n\tmod\tgolang.org/x/tools/gopls\tv0.22.0\n",
        "/bin/x: go1.26.4\n\tpath\tgolang.org/x/tools/gopls\n\tmod\tgolang.org/x/tools/gopls\n",
        "/bin/x: go1.26.4\n\tpath\tgolang.org/x/tools/gopls\n\tmod\t\tv0.22.0\n",
        "/bin/x: go1.26.4\nnot-tab-indented\n\tpath\ta\n\tmod\ta\tv1.0.0\n",
    ],
)
async def test_list_installed_malformed_version_m_raises_value_error(
    tmp_path: Path, bad_output: str
) -> None:
    bin_file = _make_exec(tmp_path / "broken")
    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")
    runner.add(("go", "version", "-m", str(bin_file)), stdout=bad_output)
    with pytest.raises(ValueError, match="go:"):
        await GoAdapter().list_installed(runner)


async def test_outdated_finds_updates_and_escapes_module_paths() -> None:
    requested: list[str] = []
    responses: dict[str, Any] = {
        "https://proxy.golang.org/golang.org/x/tools/gopls/@latest": json.loads(
            fixture("go/proxy-latest-gopls.json")
        ),
        "https://proxy.golang.org/github.com/!burnt!sushi/toml/@latest": {
            "Version": "v1.7.0",
            "Time": "2026-11-20T15:00:00Z",
        },
        "https://proxy.golang.org/example.com/current/@latest": {
            "Version": "v1.0.0",
        },
        "https://proxy.golang.org/example.com/ahead/@latest": {
            "Version": "v1.0.0",
        },
    }

    async def fake_fetch(url: str) -> Any:
        requested.append(url)
        return responses[url]

    gopls = _go_pkg("golang.org/x/tools/gopls", "v0.22.0", source="golang.org/x/tools/gopls")
    toml_tool = _go_pkg(
        "github.com/BurntSushi/toml/cmd/tomlv", "v1.6.0", source="github.com/BurntSushi/toml"
    )
    current = _go_pkg("example.com/current", "v1.0.0", source="example.com/current")
    ahead = _go_pkg("example.com/ahead", "v2.0.0", source="example.com/ahead")
    devel = _go_pkg("example.com/mytool", "(devel)", source="example.com/mytool")
    no_source = _go_pkg("example.com/nosource", "v1.0.0", source=None)
    other_mgr = pkg("ripgrep", manager="cargo", version="14.1.0")

    adapter = GoAdapter(fetch_json=fake_fetch)
    updates = await adapter.outdated(
        [gopls, toml_tool, current, ahead, devel, no_source, other_mgr],
        RecordingRunner(),
    )

    assert updates == [
        Update(package=gopls, latest="v0.23.0"),
        Update(package=toml_tool, latest="v1.7.0"),
    ]
    assert requested == [
        "https://proxy.golang.org/golang.org/x/tools/gopls/@latest",
        "https://proxy.golang.org/github.com/!burnt!sushi/toml/@latest",
        "https://proxy.golang.org/example.com/current/@latest",
        "https://proxy.golang.org/example.com/ahead/@latest",
    ]


async def test_outdated_nothing_outdated_or_no_targets() -> None:
    async def should_not_fetch(url: str) -> Any:
        raise AssertionError(f"unexpected fetch: {url}")

    adapter = GoAdapter(fetch_json=should_not_fetch)
    assert (
        await adapter.outdated(
            [
                pkg("ripgrep", manager="apt", version="1.0.0"),
                _go_pkg("example.com/dev", "(devel)", source="example.com/dev"),
                _go_pkg("example.com/nosrc", "v1.0.0", source=None),
            ],
            RecordingRunner(),
        )
        == []
    )


async def test_outdated_caps_concurrency_at_8() -> None:
    in_flight = 0
    peak = 0

    async def fake_fetch(_url: str) -> Any:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return {"Version": "v2.0.0"}

    pkgs = [
        _go_pkg(f"example.com/tool{i:02d}", "v1.0.0", source=f"example.com/tool{i:02d}")
        for i in range(20)
    ]
    updates = await GoAdapter(fetch_json=fake_fetch).outdated(pkgs, RecordingRunner())
    assert len(updates) == 20
    assert peak == 8


async def test_outdated_wraps_fetch_error_as_partial_failure_keeping_good_updates() -> None:
    async def fake_fetch(url: str) -> Any:
        if "broken" in url:
            raise HttpError(f"GET {url}: HTTP Error 503")
        return {"Version": "v0.23.0"}

    good = _go_pkg("golang.org/x/tools/gopls", "v0.22.0", source="golang.org/x/tools/gopls")
    bad = _go_pkg("example.com/broken", "v1.0.0", source="example.com/broken")

    with pytest.raises(PartialFailure) as exc_info:
        await GoAdapter(fetch_json=fake_fetch).outdated([good, bad], RecordingRunner())

    assert exc_info.value.updates == (Update(package=good, latest="v0.23.0"),)
    assert len(exc_info.value.errors) == 1
    assert "go: failed to fetch proxy for example.com/broken" in exc_info.value.errors[0]


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-dict",
        ["v1.0.0"],
        {},
        {"Version": ""},
        {"Version": 123},
        {"Version": "not-semver"},
    ],
)
async def test_outdated_malformed_proxy_payload_raises_partial_failure(bad_payload: Any) -> None:
    async def fake_fetch(_url: str) -> Any:
        return bad_payload

    target = _go_pkg("golang.org/x/tools/gopls", "v0.22.0", source="golang.org/x/tools/gopls")
    with pytest.raises(PartialFailure) as exc_info:
        await GoAdapter(fetch_json=fake_fetch).outdated([target], RecordingRunner())
    assert exc_info.value.updates == ()
    assert len(exc_info.value.errors) == 1


async def test_outdated_non_semver_installed_version_raises_partial_failure() -> None:
    async def fake_fetch(_url: str) -> Any:
        return {"Version": "v1.2.0"}

    target = _go_pkg("example.com/tool", "not-semver", source="example.com/tool")
    with pytest.raises(PartialFailure, match="invalid semver"):
        await GoAdapter(fetch_json=fake_fetch).outdated([target], RecordingRunner())


def test_plan_and_argv_for_all_ops() -> None:
    adapter = GoAdapter()
    name = "golang.org/x/tools/gopls"

    install_latest = adapter.plan("install", name)
    assert install_latest == [
        Step(
            manager="go",
            op="install",
            name=name,
            version="latest",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
    assert argv_for(install_latest[0]) == ("go", "install", f"{name}@latest")

    install_pinned = adapter.plan("install", name, version="v0.22.0")
    assert install_pinned == [
        Step(
            manager="go",
            op="install",
            name=name,
            version="v0.22.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
    assert argv_for(install_pinned[0]) == ("go", "install", f"{name}@v0.22.0")

    upgrade_latest = adapter.plan("upgrade", name)
    assert upgrade_latest == [
        Step(
            manager="go",
            op="upgrade",
            name=name,
            version="latest",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
    assert argv_for(upgrade_latest[0]) == ("go", "install", f"{name}@latest")

    upgrade_pinned = adapter.plan("upgrade", name, version="v0.23.0-rc.1+build.2")
    assert upgrade_pinned == [
        Step(
            manager="go",
            op="upgrade",
            name=name,
            version="v0.23.0-rc.1+build.2",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
    assert argv_for(upgrade_pinned[0]) == ("go", "install", f"{name}@v0.23.0-rc.1+build.2")

    remove_unpinned = adapter.plan("remove", name)
    assert remove_unpinned == [
        Step(
            manager="go",
            op="remove",
            name=name,
            version=None,
            scope=Scope.USER,
            needs_root=False,
            reversible=False,
        )
    ]
    with pytest.raises(ValueError, match="remove has no argv"):
        argv_for(remove_unpinned[0])

    remove_pinned = adapter.plan("remove", name, version="v0.22.0")
    assert remove_pinned == [
        Step(
            manager="go",
            op="remove",
            name=name,
            version="v0.22.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=False,
        )
    ]
    with pytest.raises(ValueError, match="remove has no argv"):
        argv_for(remove_pinned[0])


def test_plan_rejects_unknown_op() -> None:
    adapter = GoAdapter()
    with pytest.raises(Unsupported):
        adapter.plan(cast(Op, "purge"), "golang.org/x/tools/gopls")


def test_argv_for_rejects_wrong_manager_op_and_missing_version() -> None:
    wrong_mgr = Step(
        manager="cargo",
        op="install",
        name="golang.org/x/tools/gopls",
        version="latest",
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="unexpected step manager"):
        argv_for(wrong_mgr)

    no_version = Step(
        manager="go",
        op="install",
        name="golang.org/x/tools/gopls",
        version=None,
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="requires a version"):
        argv_for(no_version)

    bad_op = Step(
        manager="go",
        op=cast(Op, "purge"),
        name="golang.org/x/tools/gopls",
        version="latest",
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="unsupported op"):
        argv_for(bad_op)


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
        "example.com/foo\n",
        "localhost/foo",
        "example.c/foo",
        "-example.com/foo",
        "Example.com/foo",
        "example.com/",
        "example.com//foo",
        "example.com/.",
        "example.com/..",
        "example.com/./foo",
        "example.com/../foo",
        "example.com/foo&bar",
        "example.com/foo*bar",
        "example.com/foo?bar",
        "example.com/foo\\bar",
        "a" * 505 + ".com/tool",
    ],
)
def test_invalid_package_names_rejected_by_plan_and_argv_for(bad_name: str) -> None:
    adapter = GoAdapter()
    with pytest.raises(ValueError, match="go: invalid package name"):
        validate_name(bad_name)
    for op in ("install", "upgrade", "remove"):
        with pytest.raises(ValueError, match="go: invalid package name"):
            adapter.plan(cast(Op, op), bad_name)

    hand_built = Step(
        manager="go",
        op="install",
        name=bad_name,
        version="latest",
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="go: invalid package name"):
        argv_for(hand_built)


@pytest.mark.parametrize(
    "bad_version",
    [
        "",
        "-rf",
        "1.0.0",
        "v1.0",
        "(devel)",
        "a b",
        "a;b",
        "$(x)",
        "v1.0.0\n",
        "v1.0.0|id",
        "`x`",
        "latest ",
    ],
)
def test_invalid_versions_rejected_by_plan_and_argv_for(bad_version: str) -> None:
    adapter = GoAdapter()
    with pytest.raises(ValueError, match="go: invalid version"):
        validate_version(bad_version)
    for op in ("install", "upgrade", "remove"):
        with pytest.raises(ValueError, match="go: invalid version"):
            adapter.plan(cast(Op, op), "golang.org/x/tools/gopls", version=bad_version)

    hand_built = Step(
        manager="go",
        op="install",
        name="golang.org/x/tools/gopls",
        version=bad_version,
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="go: invalid version"):
        argv_for(hand_built)


async def test_execute_install_and_upgrade_success_and_failure() -> None:
    adapter = GoAdapter()
    name = "golang.org/x/tools/gopls"

    step_ok = adapter.plan("install", name, version="v0.22.0")[0]
    runner = RecordingRunner()
    runner.add(("go", "install", f"{name}@v0.22.0"), stdout="installed\n", returncode=0)
    res_ok = await adapter.execute(step_ok, runner)
    assert res_ok == StepResult(
        step=step_ok, ok=True, returncode=0, stdout="installed\n", stderr=""
    )
    assert runner.calls == [(("go", "install", f"{name}@v0.22.0"), False)]

    step_fail = adapter.plan("upgrade", name)[0]
    runner2 = RecordingRunner()
    runner2.add(
        ("go", "install", f"{name}@latest"),
        stdout="partial",
        stderr="go: network disabled\n",
        returncode=1,
    )
    res_fail = await adapter.execute(step_fail, runner2)
    assert res_fail == StepResult(
        step=step_fail,
        ok=False,
        returncode=1,
        stdout="partial",
        stderr="go: network disabled\n",
    )
    assert runner2.calls == [(("go", "install", f"{name}@latest"), False)]


async def test_execute_remove_deletes_binary_in_gobin(tmp_path: Path) -> None:
    adapter = GoAdapter()
    target = _make_exec(tmp_path / "bar")
    step = adapter.plan("remove", "github.com/foo/bar/v2", version="v2.3.1")[0]

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")
    runner.add(
        ("go", "version", "-m", str(target)),
        stdout=(
            f"{target}: go1.24.4\n\tpath\tgithub.com/foo/bar/v2\n"
            "\tmod\tgithub.com/foo/bar/v2\tv2.3.1\th1:x=\n"
        ),
    )

    res = await adapter.execute(step, runner)
    assert res == StepResult(step=step, ok=True, returncode=0, stdout=f"removed {target}")
    assert not target.exists()
    assert [argv for argv, _ in runner.calls] == [_GO_ENV, ("go", "version", "-m", str(target))]


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("", 1),  # not a Go binary
        ("x: go1.24.4\n\tpath\tgithub.com/other/bar\n\tmod\tgithub.com/other/bar\tv1.0.0\n", 0),
        ("garbage\n", 0),
    ],
)
async def test_execute_remove_refuses_foreign_binary(
    tmp_path: Path, stdout: str, returncode: int
) -> None:
    adapter = GoAdapter()
    target = _make_exec(tmp_path / "bar")
    step = adapter.plan("remove", "github.com/foo/bar/v2", version="v2.3.1")[0]

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")
    runner.add(("go", "version", "-m", str(target)), stdout=stdout, returncode=returncode)

    res = await adapter.execute(step, runner)
    assert res.ok is False
    assert "refusing" in res.stderr
    assert target.exists()


async def test_execute_remove_missing_binary(tmp_path: Path) -> None:
    adapter = GoAdapter()
    step = adapter.plan("remove", "golang.org/x/tools/gopls")[0]
    expected_path = tmp_path / "gopls"

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")

    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step,
        ok=False,
        returncode=1,
        stderr=f"go: {expected_path} not found",
    )


async def test_execute_remove_oserror_returns_failed_step_result(tmp_path: Path) -> None:
    adapter = GoAdapter()
    # A directory at the binary path causes Path.unlink to raise IsADirectoryError (an OSError).
    dir_target = tmp_path / "gopls"
    dir_target.mkdir()
    step = adapter.plan("remove", "golang.org/x/tools/gopls")[0]

    runner = RecordingRunner()
    runner.add(_GO_ENV, stdout=f"{tmp_path}\n/home/user/go\n")
    runner.add(("go", "version", "-m", str(dir_target)), stdout=fixture("go/version-m-gopls.txt"))

    res = await adapter.execute(step, runner)
    assert res.ok is False
    assert res.returncode == 1
    assert res.stderr != ""
    assert dir_target.is_dir()


async def test_execute_remove_go_env_failure_returns_failed_step_result() -> None:
    adapter = GoAdapter()
    step = adapter.plan("remove", "golang.org/x/tools/gopls")[0]
    runner = RecordingRunner()
    runner.add(_GO_ENV, returncode=2, stderr="go: broken env\n")

    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step, ok=False, returncode=2, stdout="", stderr="go: broken env\n"
    )


async def test_execute_rejects_wrong_manager_and_invalid_remove_name() -> None:
    adapter = GoAdapter()
    wrong_mgr = Step(
        manager="npm",
        op="remove",
        name="golang.org/x/tools/gopls",
        version=None,
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="unexpected step manager"):
        await adapter.execute(wrong_mgr, RecordingRunner())

    bad_remove = Step(
        manager="go",
        op="remove",
        name="../escape",
        version=None,
        scope=Scope.USER,
        needs_root=False,
    )
    with pytest.raises(ValueError, match="go: invalid package name"):
        await adapter.execute(bad_remove, RecordingRunner())


def test_inverse_all_cases() -> None:
    adapter = GoAdapter()
    name = "golang.org/x/tools/gopls"
    prev = _go_pkg(name, "v0.21.0", source=name)
    devel = _go_pkg("example.com/mytool", "(devel)", source="example.com/mytool")
    dirty = _go_pkg("example.com/mytool", "v1.2.3+dirty", source="example.com/mytool")
    pseudo_dirty = _go_pkg(
        "example.com/mytool",
        "v0.0.0-20240101000000-abcdef123456+dirty",
        source="example.com/mytool",
    )
    latest_pkg = _go_pkg("example.com/mytool", "latest", source="example.com/mytool")
    incompat = _go_pkg("example.com/legacy", "v2.0.0+incompatible", source="example.com/legacy")
    pseudo = _go_pkg(
        "example.com/pseudo",
        "v0.0.0-20240101000000-abcdef123456",
        source="example.com/pseudo",
    )

    # install, before is None -> remove with step's version (reversible=False)
    install_step = adapter.plan("install", name, version="v0.22.0")[0]
    assert adapter.inverse(install_step, None) == [
        Step(
            manager="go",
            op="remove",
            name=name,
            version="v0.22.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=False,
        )
    ]

    # install, before is given -> install before.version
    assert adapter.inverse(install_step, prev) == [
        Step(
            manager="go",
            op="install",
            name=name,
            version="v0.21.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]

    # install/remove/upgrade with non-reinstallable before versions -> []
    for bad_before in (devel, dirty, pseudo_dirty, latest_pkg):
        assert adapter.inverse(adapter.plan("install", bad_before.name)[0], bad_before) == []
        assert adapter.inverse(adapter.plan("remove", bad_before.name)[0], bad_before) == []
        assert adapter.inverse(adapter.plan("upgrade", bad_before.name)[0], bad_before) == []

    # install/remove/upgrade with +incompatible and pseudo-version -> reinstallable
    for good_before in (incompat, pseudo):
        expected = [
            Step(
                manager="go",
                op="install",
                name=good_before.name,
                version=good_before.version,
                scope=Scope.USER,
                needs_root=False,
                reversible=True,
            )
        ]
        assert (
            adapter.inverse(adapter.plan("install", good_before.name)[0], good_before) == expected
        )
        assert adapter.inverse(adapter.plan("remove", good_before.name)[0], good_before) == expected
        assert (
            adapter.inverse(adapter.plan("upgrade", good_before.name)[0], good_before) == expected
        )

    # remove, before is None -> []
    remove_step = adapter.plan("remove", name)[0]
    assert adapter.inverse(remove_step, None) == []

    # remove, before is given -> install before.version
    assert adapter.inverse(remove_step, prev) == [
        Step(
            manager="go",
            op="install",
            name=name,
            version="v0.21.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]

    # upgrade, before is None -> []
    upgrade_step = adapter.plan("upgrade", name)[0]
    assert adapter.inverse(upgrade_step, None) == []

    # upgrade, before is given -> install before.version
    assert adapter.inverse(upgrade_step, prev) == [
        Step(
            manager="go",
            op="install",
            name=name,
            version="v0.21.0",
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
