from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path
from typing import Any, cast

import pytest

from overpkg.core.adapter import Adapter, Unsupported
from overpkg.core.adapters.mise import (
    MiseAdapter,
    _parse_ls_global,
    argv_for,
    remove_argvs,
    validate_name,
    validate_version,
)
from overpkg.core.models import Cap, Installed, Op, Scope, Step, StepResult, Update
from overpkg.core.runner import CommandFailed
from tests.fakes import RecordingRunner, fixture, pkg

_FIXTURE_DATA_DIR = "/home/user/.local/share/mise"
_FIXTURE_GLOBAL_CFG = "/home/user/.config/mise/config.toml"
_FIXTURE_PROJECT_CFG = "/home/user/work/app/mise.toml"


def _mise_pkg(
    name: str,
    version: str = "1.0.0",
    *,
    binaries: tuple[Path, ...] = (),
    explicit: bool = True,
    source: str | None = None,
) -> Installed:
    return Installed(
        manager="mise",
        name=name,
        version=version,
        scope=Scope.USER,
        binaries=binaries,
        explicit=explicit,
        source=source,
    )


def _touch_files(directory: Path, names: tuple[str, ...], *, executable: bool = False) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    mode = 0o755 if executable else 0o644
    for name in names:
        path = directory / name
        path.write_text("", encoding="utf-8")
        path.chmod(mode)


def test_metadata_caps_and_no_arg_construction() -> None:
    adapter = MiseAdapter()
    assert isinstance(adapter, Adapter)
    assert adapter.id == "mise"
    assert adapter.command == "mise"
    assert adapter.caps == (
        Cap.LIST | Cap.OUTDATED | Cap.INSTALL | Cap.REMOVE | Cap.UPGRADE | Cap.PIN_VERSION
    )
    assert Cap.SIMULATE not in adapter.caps


async def test_available_checks_mise_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    adapter = MiseAdapter()
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/mise" if cmd == "mise" else None)
    assert await adapter.available() is True

    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    assert await adapter.available() is False


async def test_simulate_is_unsupported() -> None:
    adapter = MiseAdapter()
    steps = adapter.plan("install", "node", "22.11.0")
    with pytest.raises(Unsupported):
        await adapter.simulate(steps, RecordingRunner())


def test_data_dir_resolution_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    explicit = tmp_path / "explicit"
    mise_env = tmp_path / "mise-env"
    xdg_env = tmp_path / "xdg-data"
    fake_home = tmp_path / "home"

    monkeypatch.setenv("MISE_DATA_DIR", str(mise_env))
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_env))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert MiseAdapter(data_dir=explicit)._data_dir() == explicit.absolute()
    assert MiseAdapter()._data_dir() == mise_env.absolute()

    monkeypatch.delenv("MISE_DATA_DIR")
    assert MiseAdapter()._data_dir() == (xdg_env / "mise").absolute()

    monkeypatch.delenv("XDG_DATA_HOME")
    assert MiseAdapter()._data_dir() == (fake_home / ".local" / "share" / "mise").absolute()


def test_global_config_resolution_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    explicit = tmp_path / "explicit.toml"
    mise_env = tmp_path / "custom-global.toml"
    xdg_env = tmp_path / "xdg-config"
    fake_home = tmp_path / "home"

    monkeypatch.setenv("MISE_GLOBAL_CONFIG_FILE", str(mise_env))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_env))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

    assert MiseAdapter(global_config=explicit)._global_config() == explicit.absolute()
    assert MiseAdapter()._global_config() == mise_env.absolute()

    monkeypatch.delenv("MISE_GLOBAL_CONFIG_FILE")
    assert MiseAdapter()._global_config() == (xdg_env / "mise" / "config.toml").absolute()

    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert (
        MiseAdapter()._global_config()
        == (fake_home / ".config" / "mise" / "config.toml").absolute()
    )


async def test_list_installed_from_fixture_binaries_and_single_to_thread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data_dir = tmp_path / "mise-data"
    shims_dir = data_dir / "shims"
    _touch_files(shims_dir, ("node", "npm", "npx", "rg", "python3", "pip3", "unrelated-shim"))

    # Active node 22.11.0: corepack is executable in bin/ but has no matching shim.
    node_bin = data_dir / "installs/node/22.11.0/bin"
    _touch_files(node_bin, ("node", "npm", "npx", "corepack"), executable=True)
    # Inactive node 20.18.1: even with matching bin files, inactive entries report no binaries.
    _touch_files(data_dir / "installs/node/20.18.1/bin", ("node", "npm"), executable=True)
    # Active ripgrep
    rg_bin = data_dir / "installs/aqua-BurntSushi-ripgrep/14.1.1/bin"
    _touch_files(rg_bin, ("rg",), executable=True)
    # Active python (plus a subdirectory with a nested executable that must be ignored)
    py_bin = data_dir / "installs/python/3.13.1/bin"
    _touch_files(py_bin, ("python3", "pip3"), executable=True)
    _touch_files(py_bin / "subdir", ("nested",), executable=True)
    # npm:@biomejs/biome intentionally has no bin/ directory -> binaries == ()

    ls_json = fixture("mise/ls-installed-synthetic.json").replace(_FIXTURE_DATA_DIR, str(data_dir))
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], ls_json)

    real_to_thread = asyncio.to_thread
    thread_calls = 0

    async def counting_to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal thread_calls
        thread_calls += 1
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", counting_to_thread)

    adapter = MiseAdapter(data_dir=data_dir)
    pkgs = await adapter.list_installed(runner)

    assert thread_calls == 1
    assert runner.calls == [(("mise", "ls", "--installed", "--json"), False)]
    assert len(pkgs) == 5

    by_key = {(p.name, p.version): p for p in pkgs}
    assert by_key[("node", "22.11.0")] == Installed(
        manager="mise",
        name="node",
        version="22.11.0",
        scope=Scope.USER,
        binaries=(
            node_bin / "corepack",
            node_bin / "node",
            node_bin / "npm",
            node_bin / "npx",
            shims_dir / "node",
            shims_dir / "npm",
            shims_dir / "npx",
        ),
        explicit=True,
        source=_FIXTURE_GLOBAL_CFG,
    )
    assert by_key[("node", "20.18.1")] == Installed(
        manager="mise",
        name="node",
        version="20.18.1",
        scope=Scope.USER,
        binaries=(),
        explicit=False,
        source=None,
    )
    assert by_key[("aqua:BurntSushi/ripgrep", "14.1.1")] == Installed(
        manager="mise",
        name="aqua:BurntSushi/ripgrep",
        version="14.1.1",
        scope=Scope.USER,
        binaries=(rg_bin / "rg", shims_dir / "rg"),
        explicit=True,
        source=_FIXTURE_GLOBAL_CFG,
    )
    assert by_key[("python", "3.13.1")] == Installed(
        manager="mise",
        name="python",
        version="3.13.1",
        scope=Scope.USER,
        binaries=(
            py_bin / "pip3",
            py_bin / "python3",
            shims_dir / "pip3",
            shims_dir / "python3",
        ),
        explicit=True,
        source=_FIXTURE_PROJECT_CFG,
    )
    assert by_key[("npm:@biomejs/biome", "1.9.4")] == Installed(
        manager="mise",
        name="npm:@biomejs/biome",
        version="1.9.4",
        scope=Scope.USER,
        binaries=(),
        explicit=True,
        source=_FIXTURE_GLOBAL_CFG,
    )


async def test_list_installed_reports_real_executables_before_shims(tmp_path: Path) -> None:
    data_dir = tmp_path / "mise-data"
    install_dir = data_dir / "installs" / "rg" / "14.1.1"
    shims_dir = data_dir / "shims"
    _touch_files(install_dir / "bin", ("rg",), executable=True)
    _touch_files(shims_dir, ("rg",))

    payload = json.dumps(
        {
            "rg": [
                {
                    "version": "14.1.1",
                    "install_path": str(install_dir),
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                }
            ]
        }
    )
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], payload)

    pkgs = await MiseAdapter(data_dir=data_dir).list_installed(runner)
    assert pkgs == [
        _mise_pkg(
            "rg",
            "14.1.1",
            binaries=(install_dir / "bin" / "rg", shims_dir / "rg"),
            explicit=True,
            source=_FIXTURE_GLOBAL_CFG,
        )
    ]


async def test_list_installed_missing_install_dir_reports_only_shims(tmp_path: Path) -> None:
    data_dir = tmp_path / "mise-data"
    shims_dir = data_dir / "shims"
    _touch_files(shims_dir, ("rg", "fd", "oldtool"))

    payload = json.dumps(
        {
            "rg": [
                {
                    "version": "14.1.1",
                    "install_path": str(data_dir / "installs" / "rg" / "14.1.1"),
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                }
            ],
            "fd": [
                {
                    "version": "10.2.0",
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                }
            ],
            "oldtool": [
                {
                    "version": "1.0.0",
                    "install_path": str(data_dir / "installs" / "oldtool" / "1.0.0"),
                    "installed": True,
                    "active": False,
                }
            ],
        }
    )
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], payload)

    pkgs = await MiseAdapter(data_dir=data_dir).list_installed(runner)
    assert pkgs == [
        _mise_pkg(
            "rg",
            "14.1.1",
            binaries=(shims_dir / "rg",),
            explicit=True,
            source=_FIXTURE_GLOBAL_CFG,
        ),
        _mise_pkg(
            "fd",
            "10.2.0",
            binaries=(shims_dir / "fd",),
            explicit=True,
            source=_FIXTURE_GLOBAL_CFG,
        ),
        _mise_pkg("oldtool", "1.0.0", binaries=(), explicit=False, source=None),
    ]


async def test_list_installed_ignores_non_executable_files_and_handles_symlinks(
    tmp_path: Path,
) -> None:
    data_dir = tmp_path / "mise-data"
    install_dir = data_dir / "installs" / "rg" / "14.1.1"
    bin_dir = install_dir / "bin"
    shims_dir = data_dir / "shims"
    targets_dir = tmp_path / "targets"

    _touch_files(bin_dir, ("rg",), executable=True)
    _touch_files(bin_dir, ("README.txt", "nonexec-shimmed"), executable=False)
    _touch_files(bin_dir / "nested-dir", ("inner",), executable=True)

    _touch_files(targets_dir, ("real-exec",), executable=True)
    _touch_files(targets_dir, ("real-nonexec",), executable=False)
    target_subdir = targets_dir / "subdir"
    target_subdir.mkdir()

    (bin_dir / "rg-link").symlink_to(targets_dir / "real-exec")
    (bin_dir / "nonexec-link").symlink_to(targets_dir / "real-nonexec")
    (bin_dir / "broken-link").symlink_to(targets_dir / "does-not-exist")
    (bin_dir / "dir-link").symlink_to(target_subdir)

    _touch_files(shims_dir, ("rg", "rg-link", "nonexec-shimmed"))

    payload = json.dumps(
        {
            "rg": [
                {
                    "version": "14.1.1",
                    "install_path": str(install_dir),
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                }
            ]
        }
    )
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], payload)

    pkgs = await MiseAdapter(data_dir=data_dir).list_installed(runner)
    assert pkgs == [
        _mise_pkg(
            "rg",
            "14.1.1",
            binaries=(
                bin_dir / "rg",
                bin_dir / "rg-link",
                shims_dir / "rg",
                shims_dir / "rg-link",
            ),
            explicit=True,
            source=_FIXTURE_GLOBAL_CFG,
        )
    ]


async def test_list_installed_path_activation_without_shims_dir(tmp_path: Path) -> None:
    data_dir = tmp_path / "mise-data"
    install_dir = data_dir / "installs" / "rg" / "14.1.1"
    _touch_files(install_dir / "bin", ("rg",), executable=True)

    payload = json.dumps(
        {
            "rg": [
                {
                    "version": "14.1.1",
                    "install_path": str(install_dir),
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                }
            ]
        }
    )
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], payload)

    pkgs = await MiseAdapter(data_dir=data_dir).list_installed(runner)
    assert pkgs == [
        _mise_pkg(
            "rg",
            "14.1.1",
            binaries=(install_dir / "bin" / "rg",),
            explicit=True,
            source=_FIXTURE_GLOBAL_CFG,
        )
    ]


async def test_list_installed_skips_uninstalled_and_handles_missing_shims_dir(
    tmp_path: Path,
) -> None:
    payload = json.dumps(
        {
            "node": [
                {
                    "version": "22.11.0",
                    "install_path": str(tmp_path / "installs/node/22.11.0"),
                    "source": {"type": "mise.toml", "path": _FIXTURE_GLOBAL_CFG},
                    "installed": True,
                    "active": True,
                },
                {
                    "version": "18.20.0",
                    "source": {"type": "mise.toml", "path": "/home/user/old/mise.toml"},
                    "installed": False,
                    "active": False,
                },
            ],
            "ruby": [
                {
                    "version": "3.3.0",
                    "source": {"type": "env"},
                    "installed": True,
                    "active": True,
                }
            ],
        }
    )
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], payload)

    pkgs = await MiseAdapter(data_dir=tmp_path / "missing-data-dir").list_installed(runner)
    assert pkgs == [
        _mise_pkg("node", "22.11.0", binaries=(), explicit=True, source=_FIXTURE_GLOBAL_CFG),
        _mise_pkg("ruby", "3.3.0", binaries=(), explicit=True, source=None),
    ]


async def test_list_installed_empty_fixture(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], fixture("mise/ls-empty-synthetic.json"))
    assert await MiseAdapter(data_dir=tmp_path).list_installed(runner) == []


async def test_list_installed_nonzero_exit_raises_command_failed(tmp_path: Path) -> None:
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], "", returncode=1, stderr="mise error")
    with pytest.raises(CommandFailed):
        await MiseAdapter(data_dir=tmp_path).list_installed(runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "",
        "{not json",
        "[]",
        '{"node": "not-a-list"}',
        '{"node": ["not-an-object"]}',
        '{"node": [{}]}',
        '{"node": [{"version": 22}]}',
        '{"node": [{"version": ""}]}',
        '{"node": [{"version": "22.11.0", "installed": "true"}]}',
        '{"node": [{"version": "22.11.0", "active": "yes"}]}',
        '{"node": [{"version": "22.11.0", "install_path": 123}]}',
        '{"node": [{"version": "22.11.0", "source": "not-an-object"}]}',
        '{"node": [{"version": "22.11.0", "source": {"path": 123}}]}',
        '{"": [{"version": "1.0.0"}]}',
    ],
)
async def test_list_installed_malformed_output_raises_value_error(
    tmp_path: Path, bad_stdout: str
) -> None:
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--installed", "--json"], bad_stdout)
    with pytest.raises(ValueError, match="mise:"):
        await MiseAdapter(data_dir=tmp_path).list_installed(runner)


async def test_outdated_from_fixture_matches_version_and_ignores_other_managers() -> None:
    runner = RecordingRunner()
    runner.add(["mise", "outdated", "--json"], fixture("mise/outdated-synthetic.json"))

    node_active = _mise_pkg("node", "22.11.0", binaries=(Path("/shims/node"),), explicit=True)
    node_inactive = _mise_pkg("node", "20.18.1", binaries=(), explicit=False)
    rg = _mise_pkg("aqua:BurntSushi/ripgrep", "14.1.1", binaries=(Path("/shims/rg"),))
    python_pkg = _mise_pkg("python", "3.13.1")
    apt_node = pkg("node", "apt", "22.11.0")

    updates = await MiseAdapter().outdated(
        [node_active, node_inactive, rg, python_pkg, apt_node], runner
    )

    assert updates == [
        Update(package=node_active, latest="22.12.0"),
        Update(package=rg, latest="14.1.2"),
    ]
    assert runner.calls == [(("mise", "outdated", "--json"), False)]


async def test_outdated_falls_back_to_only_active_version_when_current_missing() -> None:
    runner = RecordingRunner()
    runner.add(
        ["mise", "outdated", "--json"],
        json.dumps(
            {
                "node": {"name": "node", "requested": "22", "current": None, "latest": "22.12.0"},
                "python": {"name": "python", "requested": "3.13", "latest": "3.13.2"},
                "ambiguous": {"name": "ambiguous", "latest": "2.0.0"},
                "inactive-only": {"name": "inactive-only", "latest": "2.0.0"},
                "untracked": {"name": "untracked", "current": "1.0.0", "latest": "2.0.0"},
            }
        ),
    )

    node_active = _mise_pkg("node", "22.11.0", binaries=(Path("/shims/node"),), explicit=True)
    node_inactive = _mise_pkg("node", "20.18.1", binaries=(), explicit=False)
    python_active_no_bins = _mise_pkg("python", "3.13.1", binaries=(), explicit=True)
    python_inactive = _mise_pkg("python", "3.12.0", binaries=(), explicit=False)
    amb_1 = _mise_pkg("ambiguous", "1.0.0", binaries=(Path("/shims/a"),), explicit=True)
    amb_2 = _mise_pkg("ambiguous", "1.1.0", binaries=(Path("/shims/b"),), explicit=True)
    inactive_only = _mise_pkg("inactive-only", "1.0.0", binaries=(), explicit=False)

    updates = await MiseAdapter().outdated(
        [
            node_active,
            node_inactive,
            python_active_no_bins,
            python_inactive,
            amb_1,
            amb_2,
            inactive_only,
        ],
        runner,
    )

    assert updates == [
        Update(package=node_active, latest="22.12.0"),
        Update(package=python_active_no_bins, latest="3.13.2"),
    ]


async def test_outdated_skips_when_no_mise_packages() -> None:
    runner = RecordingRunner()
    updates = await MiseAdapter().outdated([pkg("node", "apt", "22.11.0")], runner)
    assert updates == []
    assert runner.calls == []


@pytest.mark.parametrize(
    "stdout",
    [
        "",
        "   \n",
        fixture("mise/outdated-empty-synthetic.json"),
    ],
)
async def test_outdated_empty_outputs_return_empty(stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(["mise", "outdated", "--json"], stdout)
    assert await MiseAdapter().outdated([_mise_pkg("node", "22.11.0")], runner) == []


async def test_outdated_nonzero_exit_raises_command_failed() -> None:
    runner = RecordingRunner()
    runner.add(["mise", "outdated", "--json"], "", returncode=1, stderr="offline")
    with pytest.raises(CommandFailed):
        await MiseAdapter().outdated([_mise_pkg("node", "22.11.0")], runner)


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "{not json",
        "[]",
        '{"node": "not-an-object"}',
        '{"node": {"current": "22.11.0"}}',
        '{"node": {"current": "22.11.0", "latest": ""}}',
        '{"node": {"current": "22.11.0", "latest": "   "}}',
        '{"node": {"current": "22.11.0", "latest": 22}}',
        '{"node": {"current": 22, "latest": "22.12.0"}}',
    ],
)
async def test_outdated_malformed_output_raises_value_error(bad_stdout: str) -> None:
    runner = RecordingRunner()
    runner.add(["mise", "outdated", "--json"], bad_stdout)
    with pytest.raises(ValueError, match="mise:"):
        await MiseAdapter().outdated([_mise_pkg("node", "22.11.0")], runner)


@pytest.mark.parametrize(
    ("op", "name", "version", "expected_argv"),
    [
        ("install", "node", None, ("mise", "use", "--global", "node@latest")),
        ("install", "node", "22.11.0", ("mise", "use", "--global", "node@22.11.0")),
        ("install", "node", "lts", ("mise", "use", "--global", "node@lts")),
        (
            "install",
            "aqua:BurntSushi/ripgrep",
            "14.1.1",
            ("mise", "use", "--global", "aqua:BurntSushi/ripgrep@14.1.1"),
        ),
        (
            "install",
            "npm:@biomejs/biome",
            "1.9.4-rc.1",
            ("mise", "use", "--global", "npm:@biomejs/biome@1.9.4-rc.1"),
        ),
        ("upgrade", "node", None, ("mise", "upgrade", "node")),
        ("upgrade", "node", "22.12.0", ("mise", "upgrade", "node")),
        (
            "upgrade",
            "aqua:BurntSushi/ripgrep",
            "14.1.2",
            ("mise", "upgrade", "aqua:BurntSushi/ripgrep"),
        ),
    ],
)
def test_plan_and_argv_for_install_and_upgrade(
    op: Op, name: str, version: str | None, expected_argv: tuple[str, ...]
) -> None:
    adapter = MiseAdapter()
    steps = adapter.plan(op, name, version)
    assert steps == [
        Step(
            manager="mise",
            op=op,
            name=name,
            version=version,
            scope=Scope.USER,
            needs_root=False,
            reversible=True,
        )
    ]
    assert argv_for(steps[0]) == expected_argv


@pytest.mark.parametrize(
    ("name", "version"),
    [
        ("node", "20.18.1"),
        ("node", None),
        ("npm:@biomejs/biome", None),
    ],
)
def test_plan_remove_is_marked_non_reversible_and_argv_for_rejects_remove(
    name: str, version: str | None
) -> None:
    adapter = MiseAdapter()
    steps = adapter.plan("remove", name, version)
    assert steps == [
        Step(
            manager="mise",
            op="remove",
            name=name,
            version=version,
            scope=Scope.USER,
            needs_root=False,
            reversible=False,
        )
    ]
    with pytest.raises(ValueError, match="remove_argvs"):
        argv_for(steps[0])


def test_remove_argvs_all_four_branches_from_fixture() -> None:
    adapter = MiseAdapter()
    global_requests = _parse_ls_global(fixture("mise/ls-global-synthetic.json"))
    assert global_requests == {
        "node": ("22",),
        "aqua:BurntSushi/ripgrep": ("latest",),
        "npm:@biomejs/biome": ("1.9.4",),
    }

    # 1) version V matching requested_version literally -> mise unuse --global tool@V
    assert remove_argvs(adapter.plan("remove", "node", "22")[0], global_requests) == [
        ("mise", "unuse", "--global", "node@22")
    ]
    assert remove_argvs(
        adapter.plan("remove", "aqua:BurntSushi/ripgrep", "latest")[0], global_requests
    ) == [("mise", "unuse", "--global", "aqua:BurntSushi/ripgrep@latest")]
    assert remove_argvs(
        adapter.plan("remove", "npm:@biomejs/biome", "1.9.4")[0], global_requests
    ) == [("mise", "unuse", "--global", "npm:@biomejs/biome@1.9.4")]

    # 2) version V not matching literally (resolved version != fuzzy request, or tool absent)
    #    -> mise uninstall tool@V
    assert remove_argvs(adapter.plan("remove", "node", "22.11.0")[0], global_requests) == [
        ("mise", "uninstall", "node@22.11.0")
    ]
    assert remove_argvs(adapter.plan("remove", "python", "3.13.1")[0], global_requests) == [
        ("mise", "uninstall", "python@3.13.1")
    ]

    # 3) no version, tool requested globally -> unuse --global --no-prune then uninstall --all
    assert remove_argvs(adapter.plan("remove", "node", None)[0], global_requests) == [
        ("mise", "unuse", "--global", "--no-prune", "node"),
        ("mise", "uninstall", "--all", "node"),
    ]

    # 4) no version, tool not in global config -> uninstall --all only
    assert remove_argvs(adapter.plan("remove", "python", None)[0], global_requests) == [
        ("mise", "uninstall", "--all", "python")
    ]


def test_remove_argvs_validates_manager_op_name_and_version() -> None:
    wrong_mgr = Step("apt", "remove", "node", None, Scope.USER, False, False)
    with pytest.raises(ValueError, match="mise:"):
        remove_argvs(wrong_mgr, {})

    wrong_op = Step("mise", "install", "node", None, Scope.USER, False, True)
    with pytest.raises(ValueError, match="remove"):
        remove_argvs(wrong_op, {})

    bad_name = Step("mise", "remove", "node;id", None, Scope.USER, False, False)
    with pytest.raises(ValueError, match="mise: invalid package name"):
        remove_argvs(bad_name, {})

    bad_version = Step("mise", "remove", "node", "1;2", Scope.USER, False, False)
    with pytest.raises(ValueError, match="mise: invalid version"):
        remove_argvs(bad_version, {})


def test_plan_rejects_unknown_op_and_argv_for_rejects_bad_manager_or_op() -> None:
    adapter = MiseAdapter()
    with pytest.raises(Unsupported):
        adapter.plan(cast(Op, "purge"), "node")

    wrong_mgr = Step("apt", "install", "node", "22.11.0", Scope.USER, False, True)
    with pytest.raises(ValueError, match="mise:"):
        argv_for(wrong_mgr)

    bad_op = Step("mise", cast(Op, "purge"), "node", None, Scope.USER, False, True)
    with pytest.raises(ValueError, match="mise:"):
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
        "a&b",
        "a>b",
        "a\\b",
        "node\n",
        "aqua:foo/../bar",
        "foo..bar",
        "aqua:",
        ":ripgrep",
        "a:b:c",
        "node@22",
        "a" * 201,
    ],
)
def test_invalid_name_rejected_by_validate_plan_and_argv_for(bad_name: str) -> None:
    adapter = MiseAdapter()
    with pytest.raises(ValueError, match="mise: invalid package name"):
        validate_name(bad_name)
    with pytest.raises(ValueError, match="mise: invalid package name"):
        adapter.plan("install", bad_name)
    hand_built = Step("mise", "install", bad_name, None, Scope.USER, False, True)
    with pytest.raises(ValueError, match="mise: invalid package name"):
        argv_for(hand_built)


@pytest.mark.parametrize(
    "bad_version",
    [
        "",
        "-rf",
        "1 2",
        "1;2",
        "$(x)",
        "1\n2",
        "1|2",
        "`x`",
        "1.0\n",
        "1..2",
        "1/2",
        "1:2",
        "a" * 201,
    ],
)
def test_invalid_version_rejected_by_validate_plan_and_argv_for(bad_version: str) -> None:
    adapter = MiseAdapter()
    with pytest.raises(ValueError, match="mise: invalid version"):
        validate_version(bad_version)
    with pytest.raises(ValueError, match="mise: invalid version"):
        adapter.plan("install", "node", bad_version)
    hand_built = Step("mise", "install", "node", bad_version, Scope.USER, False, True)
    with pytest.raises(ValueError, match="mise: invalid version"):
        argv_for(hand_built)


async def test_execute_maps_zero_and_nonzero_results_and_root_flag() -> None:
    adapter = MiseAdapter()
    step = adapter.plan("install", "node", "22.11.0")[0]

    runner_ok = RecordingRunner()
    runner_ok.add(
        ["mise", "use", "--global", "node@22.11.0"],
        stdout="installed node@22.11.0\n",
        returncode=0,
        stderr="",
    )
    res_ok = await adapter.execute(step, runner_ok)
    assert res_ok == StepResult(
        step=step,
        ok=True,
        returncode=0,
        stdout="installed node@22.11.0\n",
        stderr="",
    )
    assert runner_ok.calls == [(("mise", "use", "--global", "node@22.11.0"), False)]

    runner_fail = RecordingRunner()
    runner_fail.add(
        ["mise", "use", "--global", "node@22.11.0"],
        stdout="partial",
        returncode=1,
        stderr="download failed",
    )
    res_fail = await adapter.execute(step, runner_fail)
    assert res_fail == StepResult(
        step=step,
        ok=False,
        returncode=1,
        stdout="partial",
        stderr="download failed",
    )
    assert runner_fail.calls == [(("mise", "use", "--global", "node@22.11.0"), False)]


async def test_execute_remove_two_command_path_combines_output() -> None:
    adapter = MiseAdapter()
    step = adapter.plan("remove", "node", None)[0]
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--global", "--json"], fixture("mise/ls-global-synthetic.json"))
    runner.add(
        ["mise", "unuse", "--global", "--no-prune", "node"],
        stdout="removed from config\n",
        stderr="note1\n",
    )
    runner.add(
        ["mise", "uninstall", "--all", "node"],
        stdout="removed installs\n",
        stderr="note2\n",
    )

    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step,
        ok=True,
        returncode=0,
        stdout="removed from config\nremoved installs\n",
        stderr="note1\nnote2\n",
    )
    assert runner.calls == [
        (("mise", "ls", "--global", "--json"), False),
        (("mise", "unuse", "--global", "--no-prune", "node"), False),
        (("mise", "uninstall", "--all", "node"), False),
    ]


async def test_execute_remove_stops_when_first_command_fails() -> None:
    adapter = MiseAdapter()
    step = adapter.plan("remove", "node", None)[0]
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--global", "--json"], fixture("mise/ls-global-synthetic.json"))
    runner.add(
        ["mise", "unuse", "--global", "--no-prune", "node"],
        stdout="partial\n",
        returncode=2,
        stderr="config write failed\n",
    )
    # Note: uninstall --all is intentionally NOT registered; RecordingRunner would raise KeyError.

    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step,
        ok=False,
        returncode=2,
        stdout="partial\n",
        stderr="config write failed\n",
    )
    assert runner.calls == [
        (("mise", "ls", "--global", "--json"), False),
        (("mise", "unuse", "--global", "--no-prune", "node"), False),
    ]


async def test_execute_remove_second_command_failure_combines_output() -> None:
    adapter = MiseAdapter()
    step = adapter.plan("remove", "node", None)[0]
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--global", "--json"], fixture("mise/ls-global-synthetic.json"))
    runner.add(
        ["mise", "unuse", "--global", "--no-prune", "node"],
        stdout="unuse ok\n",
        stderr="",
    )
    runner.add(
        ["mise", "uninstall", "--all", "node"],
        stdout="partial uninstall\n",
        returncode=3,
        stderr="permission denied\n",
    )

    res = await adapter.execute(step, runner)
    assert res == StepResult(
        step=step,
        ok=False,
        returncode=3,
        stdout="unuse ok\npartial uninstall\n",
        stderr="permission denied\n",
    )


@pytest.mark.parametrize(
    "bad_stdout",
    [
        "",
        "{not json",
        "[]",
        '{"": []}',
        '{"node": "not-a-list"}',
        '{"node": ["not-an-object"]}',
        '{"node": [{"requested_version": 22}]}',
    ],
)
async def test_execute_remove_malformed_ls_global_raises_value_error(bad_stdout: str) -> None:
    adapter = MiseAdapter()
    step = adapter.plan("remove", "node", None)[0]
    runner = RecordingRunner()
    runner.add(["mise", "ls", "--global", "--json"], bad_stdout)
    with pytest.raises(ValueError, match="mise:"):
        await adapter.execute(step, runner)


async def test_execute_remove_single_command_paths_and_ls_global_failure() -> None:
    adapter = MiseAdapter()
    ls_global = fixture("mise/ls-global-synthetic.json")

    # Literal match on version -> unuse --global tool@V
    step_unuse = adapter.plan("remove", "aqua:BurntSushi/ripgrep", "latest")[0]
    runner_unuse = RecordingRunner()
    runner_unuse.add(["mise", "ls", "--global", "--json"], ls_global)
    runner_unuse.add(
        ["mise", "unuse", "--global", "aqua:BurntSushi/ripgrep@latest"],
        stdout="unused\n",
    )
    res_unuse = await adapter.execute(step_unuse, runner_unuse)
    assert res_unuse == StepResult(step=step_unuse, ok=True, returncode=0, stdout="unused\n")
    assert runner_unuse.calls == [
        (("mise", "ls", "--global", "--json"), False),
        (("mise", "unuse", "--global", "aqua:BurntSushi/ripgrep@latest"), False),
    ]

    # Non-matching version -> uninstall tool@V
    step_uninstall = adapter.plan("remove", "node", "22.11.0")[0]
    runner_uninstall = RecordingRunner()
    runner_uninstall.add(["mise", "ls", "--global", "--json"], ls_global)
    runner_uninstall.add(["mise", "uninstall", "node@22.11.0"], stdout="uninstalled\n")
    res_uninstall = await adapter.execute(step_uninstall, runner_uninstall)
    assert res_uninstall == StepResult(
        step=step_uninstall, ok=True, returncode=0, stdout="uninstalled\n"
    )

    # Tool not in global config, no version -> uninstall --all tool
    step_project = adapter.plan("remove", "python", None)[0]
    runner_project = RecordingRunner()
    runner_project.add(["mise", "ls", "--global", "--json"], ls_global)
    runner_project.add(["mise", "uninstall", "--all", "python"], stdout="uninstalled all\n")
    res_project = await adapter.execute(step_project, runner_project)
    assert res_project == StepResult(
        step=step_project, ok=True, returncode=0, stdout="uninstalled all\n"
    )

    # `mise ls --global --json` non-zero exit -> failed StepResult (does not raise)
    runner_ls_fail = RecordingRunner()
    runner_ls_fail.add(
        ["mise", "ls", "--global", "--json"],
        stdout="",
        returncode=1,
        stderr="mise: broken config\n",
    )
    res_ls_fail = await adapter.execute(step_project, runner_ls_fail)
    assert res_ls_fail == StepResult(
        step=step_project,
        ok=False,
        returncode=1,
        stdout="",
        stderr="mise: broken config\n",
    )


def test_inverse_all_cases(tmp_path: Path) -> None:
    global_cfg = tmp_path / ".config" / "mise" / "config.toml"
    project_cfg = tmp_path / "work" / "app" / "mise.toml"
    adapter = MiseAdapter(global_config=global_cfg)

    global_node = _mise_pkg("node", "22.11.0", source=str(global_cfg))
    # Equivalent unnormalized path (with `..`) and symlink resolve to the same global config.
    global_cfg.parent.mkdir(parents=True, exist_ok=True)
    global_cfg.write_text("", encoding="utf-8")
    symlink_cfg = tmp_path / "linked-config.toml"
    symlink_cfg.symlink_to(global_cfg)
    global_node_unnormalized = _mise_pkg(
        "node",
        "22.11.0",
        source=str(tmp_path / ".config" / "mise" / "sub" / ".." / "config.toml"),
    )
    global_node_symlink = _mise_pkg("node", "22.11.0", source=str(symlink_cfg))
    project_node = _mise_pkg("node", "22.11.0", source=str(project_cfg))
    unconfigured_node = _mise_pkg("node", "22.11.0", explicit=False, source=None)

    # install (before is None): version None or "latest" -> remove @latest (unuses literal "latest")
    inv_none = adapter.inverse(adapter.plan("install", "node", None)[0], None)
    assert inv_none == adapter.plan("remove", "node", "latest")

    inv_latest = adapter.inverse(adapter.plan("install", "node", "latest")[0], None)
    assert inv_latest == adapter.plan("remove", "node", "latest")

    # install (before is None): specific version -> remove that literal version
    inv_pinned = adapter.inverse(adapter.plan("install", "node", "22.11.0")[0], None)
    assert inv_pinned == adapter.plan("remove", "node", "22.11.0")

    # install (before is given): reinstall only when before came from global config
    install_new = adapter.plan("install", "node", "22.12.0")[0]
    inv_reinstall = adapter.inverse(install_new, global_node)
    assert inv_reinstall == adapter.plan("install", "node", "22.11.0")
    assert argv_for(inv_reinstall[0]) == ("mise", "use", "--global", "node@22.11.0")
    assert adapter.inverse(install_new, global_node_unnormalized) == adapter.plan(
        "install", "node", "22.11.0"
    )
    assert adapter.inverse(install_new, project_node) == []
    assert adapter.inverse(install_new, unconfigured_node) == []

    # remove: global config -> re-pin resolved before.version; project / no source / None -> []
    remove_step = adapter.plan("remove", "node", None)[0]
    inv_remove = adapter.inverse(remove_step, global_node)
    assert inv_remove == adapter.plan("install", "node", "22.11.0")
    assert argv_for(inv_remove[0]) == ("mise", "use", "--global", "node@22.11.0")
    assert adapter.inverse(remove_step, global_node_unnormalized) == adapter.plan(
        "install", "node", "22.11.0"
    )
    assert adapter.inverse(remove_step, global_node_symlink) == adapter.plan(
        "install", "node", "22.11.0"
    )
    assert adapter.inverse(remove_step, project_node) == []
    assert adapter.inverse(remove_step, unconfigured_node) == []
    assert adapter.inverse(adapter.plan("remove", "node", "22.11.0")[0], None) == []

    # upgrade: global config -> re-pin resolved before.version; project / no source / None -> []
    upgrade_step = adapter.plan("upgrade", "node", "22.12.0")[0]
    inv_upgrade = adapter.inverse(upgrade_step, global_node)
    assert inv_upgrade == adapter.plan("install", "node", "22.11.0")
    assert argv_for(inv_upgrade[0]) == ("mise", "use", "--global", "node@22.11.0")
    assert adapter.inverse(upgrade_step, project_node) == []
    assert adapter.inverse(upgrade_step, unconfigured_node) == []
    assert adapter.inverse(adapter.plan("upgrade", "node", None)[0], None) == []

    # wrong manager -> ValueError
    wrong_mgr = Step("apt", "install", "node", None, Scope.USER, False, True)
    with pytest.raises(ValueError, match="mise:"):
        adapter.inverse(wrong_mgr, None)
