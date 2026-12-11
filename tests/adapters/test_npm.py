from __future__ import annotations

import json
from pathlib import Path

import pytest

from overpkg.core.adapter import Adapter
from overpkg.core.adapters.npm import NpmAdapter
from overpkg.core.models import Cap, Installed, Scope, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

USER_HOME = Path("/home/user")
USER_PREFIX = Path("/home/user/.nvm/versions/node/v24.21.0")


def _fake_reader(files: dict[Path, str]):
    def _read(path: Path) -> str:
        if path not in files:
            raise FileNotFoundError(path)
        return files[path]

    return _read


def test_adapter_metadata_and_no_arg_construction() -> None:
    adapter = NpmAdapter()
    assert isinstance(adapter, Adapter)
    assert adapter.id == "npm"
    assert adapter.command == "npm"
    assert adapter.caps == (Cap.LIST | Cap.OUTDATED)


async def test_list_installed_real_fixtures_user_scope() -> None:
    runner = RecordingRunner()
    runner.add(["npm", "prefix", "-g"], fixture("npm/prefix-user.txt"))
    runner.add(["npm", "ls", "-g", "--json", "--depth=0"], fixture("npm/ls-g.json"))

    files = {
        USER_PREFIX / "lib/node_modules/corepack/package.json": fixture("npm/pkg-corepack.json"),
        USER_PREFIX / "lib/node_modules/npm/package.json": fixture("npm/pkg-npm.json"),
        USER_PREFIX / "lib/node_modules/rust-just/package.json": fixture("npm/pkg-rust-just.json"),
    }
    adapter = NpmAdapter(read_text=_fake_reader(files), home=USER_HOME)

    pkgs = await adapter.list_installed(runner)
    by_name = {p.name: p for p in pkgs}

    assert set(by_name) == {"corepack", "npm", "rust-just"}
    assert by_name["npm"] == Installed(
        manager="npm",
        name="npm",
        version="11.19.0",
        scope=Scope.USER,
        binaries=(USER_PREFIX / "bin/npm", USER_PREFIX / "bin/npx"),
        explicit=True,
        source=None,
    )
    assert by_name["rust-just"] == Installed(
        manager="npm",
        name="rust-just",
        version="1.59.0",
        scope=Scope.USER,
        binaries=(USER_PREFIX / "bin/just", USER_PREFIX / "bin/rust-just"),
        explicit=True,
        source=None,
    )
    assert by_name["corepack"].binaries == (
        USER_PREFIX / "bin/corepack",
        USER_PREFIX / "bin/pnpm",
        USER_PREFIX / "bin/pnpx",
        USER_PREFIX / "bin/yarn",
        USER_PREFIX / "bin/yarnpkg",
    )
    assert all(not root for _, root in runner.calls)


async def test_list_installed_exit_code_1_with_problems_scoped_linked_and_bins() -> None:
    runner = RecordingRunner()
    runner.add(["npm", "prefix", "-g"], "/usr/local\n")
    runner.add(
        ["npm", "ls", "-g", "--json", "--depth=0"],
        fixture("npm/ls-g-problems.json"),
        returncode=1,
        stderr="npm error code ELSPROBLEMS\n",
    )

    sys_prefix = Path("/usr/local")
    files = {
        # Scoped package with string bin -> binary name without scope
        sys_prefix / "lib/node_modules/@biomejs/biome/package.json": json.dumps(
            {"name": "@biomejs/biome", "bin": "./bin/biome"}
        ),
        # Scoped package with dict bin -> keys from dict
        sys_prefix / "lib/node_modules/@typescript/native-preview/package.json": json.dumps(
            {"name": "@typescript/native-preview", "bin": {"tsgo": "./bin/tsgo.js"}}
        ),
        # Unscoped linked package with string bin
        sys_prefix / "lib/node_modules/my-linked-cli/package.json": json.dumps(
            {"name": "my-linked-cli", "bin": "./cli.mjs"}
        ),
        # no-bin-pkg intentionally omitted to test missing package.json -> no binaries
    }
    adapter = NpmAdapter(read_text=_fake_reader(files), home=USER_HOME)

    pkgs = await adapter.list_installed(runner)
    by_name = {p.name: p for p in pkgs}

    # broken-missing and broken-invalid have no version and must be skipped
    assert set(by_name) == {
        "@biomejs/biome",
        "@typescript/native-preview",
        "my-linked-cli",
        "no-bin-pkg",
    }
    assert by_name["@biomejs/biome"] == Installed(
        manager="npm",
        name="@biomejs/biome",
        version="1.9.4",
        scope=Scope.SYSTEM,
        binaries=(sys_prefix / "bin/biome",),
        explicit=True,
        source=None,
    )
    assert by_name["@typescript/native-preview"] == Installed(
        manager="npm",
        name="@typescript/native-preview",
        version="7.0.0-dev.20260101.1",
        scope=Scope.SYSTEM,
        binaries=(sys_prefix / "bin/tsgo",),
        explicit=True,
        source=None,
    )
    assert by_name["my-linked-cli"] == Installed(
        manager="npm",
        name="my-linked-cli",
        version="0.2.0",
        scope=Scope.SYSTEM,
        binaries=(sys_prefix / "bin/my-linked-cli",),
        explicit=True,
        source="file:../../../../home/user/src/my-linked-cli",
    )
    assert by_name["no-bin-pkg"] == Installed(
        manager="npm",
        name="no-bin-pkg",
        version="1.0.0",
        scope=Scope.SYSTEM,
        binaries=(),
        explicit=True,
        source=None,
    )


async def test_list_installed_default_read_text_with_tmp_path_and_unreadable_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    prefix = tmp_path / ".npm-global"
    scoped_dir = prefix / "lib/node_modules/@acme/tool"
    scoped_dir.mkdir(parents=True)
    (scoped_dir / "package.json").write_text(
        json.dumps({"name": "@acme/tool", "bin": "./index.js"}), encoding="utf-8"
    )
    corrupt_dir = prefix / "lib/node_modules/corrupt-pkg"
    corrupt_dir.mkdir(parents=True)
    (corrupt_dir / "package.json").write_text("{not-json", encoding="utf-8")

    runner = RecordingRunner()
    runner.add(["npm", "prefix", "-g"], f"{prefix}\n")
    runner.add(
        ["npm", "ls", "-g", "--json", "--depth=0"],
        json.dumps(
            {
                "dependencies": {
                    "@acme/tool": {
                        "version": "1.2.3",
                        "resolved": "https://registry.npmjs.org/@acme/tool/-/tool-1.2.3.tgz",
                    },
                    "corrupt-pkg": {"version": "0.1.0"},
                }
            }
        ),
    )

    pkgs = await NpmAdapter().list_installed(runner)
    by_name = {p.name: p for p in pkgs}

    assert by_name["@acme/tool"].scope is Scope.USER
    assert by_name["@acme/tool"].binaries == (prefix / "bin/tool",)
    assert by_name["@acme/tool"].source is None
    assert by_name["corrupt-pkg"].binaries == ()


async def test_list_installed_empty_dependencies() -> None:
    runner = RecordingRunner()
    runner.add(["npm", "prefix", "-g"], "/usr/local\n")
    runner.add(["npm", "ls", "-g", "--json", "--depth=0"], "{}\n")

    assert await NpmAdapter(home=USER_HOME).list_installed(runner) == []


async def test_list_installed_errors() -> None:
    adapter = NpmAdapter(home=USER_HOME)

    # prefix command fails
    runner_prefix_fail = RecordingRunner()
    runner_prefix_fail.add(["npm", "prefix", "-g"], "", returncode=1, stderr="boom")
    with pytest.raises(CommandFailed):
        await adapter.list_installed(runner_prefix_fail)

    # prefix returns empty output
    runner_prefix_empty = RecordingRunner()
    runner_prefix_empty.add(["npm", "prefix", "-g"], "   \n")
    with pytest.raises(ValueError, match="empty"):
        await adapter.list_installed(runner_prefix_empty)

    # ls returns invalid JSON with exit 0
    runner_bad_json = RecordingRunner()
    runner_bad_json.add(["npm", "prefix", "-g"], "/usr/local\n")
    runner_bad_json.add(["npm", "ls", "-g", "--json", "--depth=0"], "not json")
    with pytest.raises(ValueError, match="invalid JSON"):
        await adapter.list_installed(runner_bad_json)

    # ls returns invalid JSON with exit 1
    runner_ls_fail = RecordingRunner()
    runner_ls_fail.add(["npm", "prefix", "-g"], "/usr/local\n")
    runner_ls_fail.add(
        ["npm", "ls", "-g", "--json", "--depth=0"],
        "",
        returncode=1,
        stderr="fatal npm error",
    )
    with pytest.raises(CommandFailed):
        await adapter.list_installed(runner_ls_fail)

    # ls returns npm JSON error payload with exit 1
    runner_ls_err_obj = RecordingRunner()
    runner_ls_err_obj.add(["npm", "prefix", "-g"], "/usr/local\n")
    runner_ls_err_obj.add(
        ["npm", "ls", "-g", "--json", "--depth=0"],
        json.dumps({"error": {"code": "ENOENT", "summary": "prefix not found"}}),
        returncode=1,
    )
    with pytest.raises(CommandFailed):
        await adapter.list_installed(runner_ls_err_obj)


async def test_outdated_real_fixture_exit_code_1() -> None:
    runner = RecordingRunner()
    runner.add(["npm", "outdated", "-g", "--json"], fixture("npm/outdated-g.json"), returncode=1)

    corepack = pkg("corepack", "npm", "0.36.0")
    npm_pkg = pkg("npm", "npm", "11.19.0")
    rust_just = pkg("rust-just", "npm", "1.59.0")
    apt_pkg = pkg("npm", "apt", "9.2.0")

    updates = await NpmAdapter().outdated([corepack, npm_pkg, rust_just, apt_pkg], runner)

    assert updates == [
        Update(package=corepack, latest="0.37.0"),
        Update(package=npm_pkg, latest="12.2.3"),
    ]
    assert all(not root for _, root in runner.calls)


async def test_outdated_skips_same_version_and_untracked_and_other_managers() -> None:
    runner = RecordingRunner()
    runner.add(
        ["npm", "outdated", "-g", "--json"], fixture("npm/outdated-g-edge.json"), returncode=1
    )

    biome = pkg("@biomejs/biome", "npm", "1.9.4")
    same = pkg("same-version", "npm", "3.0.0")
    other = pkg("untracked-pkg", "apt", "1.0.0")

    updates = await NpmAdapter().outdated([biome, same, other], runner)

    assert updates == [Update(package=biome, latest="2.0.0")]


async def test_outdated_ignores_when_no_npm_packages() -> None:
    runner = RecordingRunner()
    updates = await NpmAdapter().outdated([pkg("ripgrep", "apt", "14.1.0")], runner)
    assert updates == []
    assert runner.calls == []


@pytest.mark.parametrize("stdout", ["", "   \n", "{}\n"])
async def test_outdated_empty_output_returns_empty(stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(["npm", "outdated", "-g", "--json"], stdout, returncode=0)

    updates = await NpmAdapter().outdated([pkg("npm", "npm", "11.19.0")], runner)
    assert updates == []


async def test_outdated_errors() -> None:
    adapter = NpmAdapter()
    installed = [pkg("npm", "npm", "11.19.0")]

    # Invalid JSON on exit 0
    runner_bad_json = RecordingRunner()
    runner_bad_json.add(["npm", "outdated", "-g", "--json"], "{bad json", returncode=0)
    with pytest.raises(ValueError, match="invalid JSON"):
        await adapter.outdated(installed, runner_bad_json)

    # Invalid JSON on exit 1
    runner_bad_json_rc1 = RecordingRunner()
    runner_bad_json_rc1.add(
        ["npm", "outdated", "-g", "--json"],
        "npm ERR! network",
        returncode=1,
        stderr="network error",
    )
    with pytest.raises(CommandFailed):
        await adapter.outdated(installed, runner_bad_json_rc1)

    # Empty output on exit 1 indicates failure, not "no updates"
    runner_empty_rc1 = RecordingRunner()
    runner_empty_rc1.add(["npm", "outdated", "-g", "--json"], "", returncode=1, stderr="EAI_AGAIN")
    with pytest.raises(CommandFailed):
        await adapter.outdated(installed, runner_empty_rc1)

    # Unexpected exit code 2 even with JSON
    runner_rc2 = RecordingRunner()
    runner_rc2.add(["npm", "outdated", "-g", "--json"], "{}", returncode=2, stderr="bad option")
    with pytest.raises(CommandFailed):
        await adapter.outdated(installed, runner_rc2)

    # npm JSON error object on exit 1
    runner_err_obj = RecordingRunner()
    runner_err_obj.add(
        ["npm", "outdated", "-g", "--json"],
        json.dumps({"error": {"code": "ENOTFOUND", "summary": "offline"}}),
        returncode=1,
    )
    with pytest.raises(CommandFailed):
        await adapter.outdated(installed, runner_err_obj)


async def test_outdated_ignores_older_latest_tag() -> None:
    runner = RecordingRunner()
    runner.add(
        ["npm", "outdated", "-g", "--json"],
        stdout='{"demo": {"current": "2.0.0-beta.1", "wanted": "2.0.0-beta.1", "latest": "1.9.0"}}',
        returncode=1,
    )
    installed = Installed("npm", "demo", "2.0.0-beta.1", Scope.USER)
    assert await NpmAdapter().outdated([installed], runner) == []
