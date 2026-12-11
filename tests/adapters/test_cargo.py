from __future__ import annotations

import asyncio
import json
import shutil
from pathlib import Path

import pytest

from overpkg.core.adapter import PartialFailure
from overpkg.core.adapters.cargo import CargoAdapter
from overpkg.core.http import HttpError
from overpkg.core.models import Cap, Installed, Scope, Update
from tests.fakes import RecordingRunner, fixture, pkg


def _cargo_pkg(
    name: str,
    version: str = "1.0.0",
    *,
    source: str | None = "crates.io",
) -> Installed:
    return Installed(
        manager="cargo",
        name=name,
        version=version,
        scope=Scope.USER,
        source=source,
    )


def _ndjson(*entries: dict[str, object]) -> str:
    return "\n".join(json.dumps(e) for e in entries) + "\n"


def test_constructible_with_no_args_and_caps() -> None:
    adapter = CargoAdapter()
    assert adapter.id == "cargo"
    assert adapter.caps == Cap.LIST | Cap.OUTDATED


async def test_available_with_crates2_file_without_cargo_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    (tmp_path / ".crates2.json").write_text('{"installs": {}}', encoding="utf-8")
    adapter = CargoAdapter(cargo_home=tmp_path)
    assert await adapter.available() is True


async def test_available_with_cargo_on_path_without_crates2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda cmd: "/usr/bin/cargo" if cmd == "cargo" else None)
    adapter = CargoAdapter(cargo_home=tmp_path)
    assert await adapter.available() is True


async def test_unavailable_without_file_or_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shutil, "which", lambda _cmd: None)
    adapter = CargoAdapter(cargo_home=tmp_path)
    assert await adapter.available() is False


async def test_cargo_home_defaults_to_env_var(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cargo_home = tmp_path / "custom-cargo"
    cargo_home.mkdir()
    (cargo_home / ".crates2.json").write_text(fixture("cargo/crates2.json"), encoding="utf-8")
    monkeypatch.setenv("CARGO_HOME", str(cargo_home))

    pkgs = await CargoAdapter().list_installed(RecordingRunner())
    assert len(pkgs) == 5
    assert pkgs[0].binaries[0].parent == cargo_home / "bin"


async def test_list_installed_all_source_kinds_and_no_subprocess(tmp_path: Path) -> None:
    (tmp_path / ".crates2.json").write_text(fixture("cargo/crates2.json"), encoding="utf-8")
    runner = RecordingRunner()
    adapter = CargoAdapter(cargo_home=tmp_path)

    pkgs = await adapter.list_installed(runner)
    assert runner.calls == []

    by_name = {p.name: p for p in pkgs}
    assert set(by_name) == {"wasm-tools", "ripgrep", "foo", "bar", "corp-cli"}

    # Classic crates.io git-index registry -> normalized to "crates.io"
    assert by_name["wasm-tools"] == Installed(
        manager="cargo",
        name="wasm-tools",
        version="1.245.1",
        scope=Scope.USER,
        binaries=(tmp_path / "bin" / "wasm-tools",),
        explicit=True,
        source="crates.io",
    )

    # Sparse crates.io registry -> normalized to "crates.io"
    assert by_name["ripgrep"] == Installed(
        manager="cargo",
        name="ripgrep",
        version="14.1.0",
        scope=Scope.USER,
        binaries=(tmp_path / "bin" / "rg",),
        explicit=True,
        source="crates.io",
    )

    # Git-sourced crate with multiple binaries -> raw source string preserved
    assert by_name["foo"] == Installed(
        manager="cargo",
        name="foo",
        version="0.1.0",
        scope=Scope.USER,
        binaries=(tmp_path / "bin" / "foo", tmp_path / "bin" / "foo-ctl"),
        explicit=True,
        source="git+https://github.com/example/foo?branch=main#0123456789abcdef0123456789abcdef01234567",
    )

    # Path-sourced crate -> raw source string preserved
    assert by_name["bar"] == Installed(
        manager="cargo",
        name="bar",
        version="0.2.0",
        scope=Scope.USER,
        binaries=(tmp_path / "bin" / "bar",),
        explicit=True,
        source="path+file:///home/user/src/bar",
    )

    # Alternative registry -> raw source string preserved
    assert by_name["corp-cli"] == Installed(
        manager="cargo",
        name="corp-cli",
        version="1.0.0",
        scope=Scope.USER,
        binaries=(tmp_path / "bin" / "corp-cli",),
        explicit=True,
        source="registry+https://crates.example.com/index",
    )


async def test_list_installed_missing_file_returns_empty(tmp_path: Path) -> None:
    runner = RecordingRunner()
    adapter = CargoAdapter(cargo_home=tmp_path)
    assert await adapter.list_installed(runner) == []
    assert runner.calls == []


async def test_list_installed_preserves_symlinked_cargo_home(tmp_path: Path) -> None:
    real_home = tmp_path / "real_cargo"
    real_home.mkdir()
    (real_home / ".crates2.json").write_text(fixture("cargo/crates2.json"), encoding="utf-8")
    link_home = tmp_path / "cargo_link"
    link_home.symlink_to(real_home)

    pkgs = await CargoAdapter(cargo_home=link_home).list_installed(RecordingRunner())
    wasm = next(p for p in pkgs if p.name == "wasm-tools")
    assert wasm.binaries == (link_home / "bin" / "wasm-tools",)


@pytest.mark.parametrize(
    "bad_content",
    [
        "{not json",
        "[]",
        '{"wrong": {}}',
        '{"installs": {"badkey": {"bins": ["x"]}}}',
        '{"installs": {"foo 1.0.0 (sparse+https://index.crates.io/)": {"bins": "not-a-list"}}}',
        '{"installs": {"foo 1.0.0 (sparse+https://index.crates.io/)": {"bins": [123]}}}',
    ],
)
async def test_list_installed_raises_on_unparseable_data(tmp_path: Path, bad_content: str) -> None:
    (tmp_path / ".crates2.json").write_text(bad_content, encoding="utf-8")
    adapter = CargoAdapter(cargo_home=tmp_path)
    with pytest.raises(ValueError):
        await adapter.list_installed(RecordingRunner())


async def test_outdated_index_prefixes_for_lengths_1_2_3_and_4_plus() -> None:
    requested: list[str] = []

    async def fake_fetch(url: str) -> str:
        requested.append(url)
        return _ndjson({"vers": "2.0.0", "yanked": False})

    adapter = CargoAdapter(fetch_text=fake_fetch)
    crates = [
        _cargo_pkg("A", "1.0.0"),
        _cargo_pkg("Rg", "1.0.0"),
        _cargo_pkg("Bat", "1.0.0"),
        _cargo_pkg("RipGrep", "1.0.0"),
    ]

    updates = await adapter.outdated(crates, RecordingRunner())
    assert [u.package.name for u in updates] == ["A", "Rg", "Bat", "RipGrep"]
    assert requested == [
        "https://index.crates.io/1/a",
        "https://index.crates.io/2/rg",
        "https://index.crates.io/3/b/bat",
        "https://index.crates.io/ri/pg/ripgrep",
    ]


async def test_outdated_skips_yanked_and_prerelease_from_fixture() -> None:
    responses = {
        "https://index.crates.io/wa/sm/wasm-tools": fixture("cargo/index-wasm-tools.ndjson")
    }

    async def fake_fetch(url: str) -> str:
        return responses[url]

    adapter = CargoAdapter(fetch_text=fake_fetch)
    installed = _cargo_pkg("wasm-tools", "1.245.1")
    updates = await adapter.outdated([installed], RecordingRunner())
    assert updates == [Update(package=installed, latest="1.246.0")]


async def test_outdated_semver_ordering_and_build_metadata() -> None:
    responses = {
        "https://index.crates.io/fo/o-/foo-num": _ndjson(
            {"vers": "1.9.0", "yanked": False},
            {"vers": "1.10.0", "yanked": False},
            {"vers": "1.2.0", "yanked": False},
        ),
        "https://index.crates.io/ba/r-/bar-meta": _ndjson(
            {"vers": "1.0.0+build.999", "yanked": False},
        ),
        "https://index.crates.io/pr/e-/pre-up": _ndjson(
            {"vers": "1.0.0-alpha.1", "yanked": False},
            {"vers": "1.0.0", "yanked": False},
        ),
        "https://index.crates.io/pr/e-/pre-ahead": _ndjson(
            {"vers": "1.9.0", "yanked": False},
            {"vers": "2.0.0-rc.1", "yanked": False},
        ),
        "https://index.crates.io/al/l-/all-yanked": _ndjson(
            {"vers": "1.0.0", "yanked": True},
            {"vers": "2.0.0-beta.1", "yanked": False},
        ),
    }

    async def fake_fetch(url: str) -> str:
        return responses[url]

    foo_num = _cargo_pkg("foo-num", "1.9.0")
    bar_meta = _cargo_pkg("bar-meta", "1.0.0+build.1")
    pre_up = _cargo_pkg("pre-up", "1.0.0-alpha.1")
    pre_ahead = _cargo_pkg("pre-ahead", "2.0.0-rc.1")
    all_yanked = _cargo_pkg("all-yanked", "0.5.0")

    adapter = CargoAdapter(fetch_text=fake_fetch)
    updates = await adapter.outdated(
        [foo_num, bar_meta, pre_up, pre_ahead, all_yanked],
        RecordingRunner(),
    )
    assert updates == [
        Update(package=foo_num, latest="1.10.0"),
        Update(package=pre_up, latest="1.0.0"),
    ]


async def test_outdated_ignores_other_managers_and_non_crates_io() -> None:
    requested: list[str] = []

    async def fake_fetch(url: str) -> str:
        requested.append(url)
        return _ndjson({"vers": "15.0.0", "yanked": False})

    pkgs = [
        pkg("ripgrep", manager="apt", version="1.0.0"),
        _cargo_pkg("foo", "0.1.0", source="git+https://github.com/example/foo#abc"),
        _cargo_pkg("bar", "0.2.0", source="path+file:///home/user/src/bar"),
        _cargo_pkg("corp-cli", "1.0.0", source="registry+https://crates.example.com/index"),
        _cargo_pkg("unknown", "1.0.0", source=None),
        _cargo_pkg("ripgrep", "14.1.0", source="crates.io"),
    ]

    adapter = CargoAdapter(fetch_text=fake_fetch)
    updates = await adapter.outdated(pkgs, RecordingRunner())
    assert requested == ["https://index.crates.io/ri/pg/ripgrep"]
    assert [u.package.name for u in updates] == ["ripgrep"]


async def test_outdated_caps_concurrency_at_8() -> None:
    in_flight = 0
    peak = 0

    async def fake_fetch(url: str) -> str:
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return _ndjson({"vers": "2.0.0", "yanked": False})

    crates = [_cargo_pkg(f"crate{i:02d}", "1.0.0") for i in range(20)]
    adapter = CargoAdapter(fetch_text=fake_fetch)
    updates = await adapter.outdated(crates, RecordingRunner())
    assert len(updates) == 20
    assert peak == 8


async def test_outdated_wraps_fetch_failure_with_crate_name() -> None:
    async def failing_fetch(url: str) -> str:
        if url.endswith("/broken-crate"):
            raise HttpError(f"GET {url}: HTTP Error 503")
        return _ndjson({"vers": "1.0.0", "yanked": False})

    adapter = CargoAdapter(fetch_text=failing_fetch)
    crates = [_cargo_pkg("good-crate", "1.0.0"), _cargo_pkg("broken-crate", "1.0.0")]
    with pytest.raises(PartialFailure, match="broken-crate"):
        await adapter.outdated(crates, RecordingRunner())


@pytest.mark.parametrize(
    "bad_body",
    [
        "",
        "   \n\n",
        "{not json}\n",
        '["not-an-object"]\n',
        '{"yanked": false}\n',
        '{"vers": "1.0.0", "yanked": "nope"}\n',
        '{"vers": "not-semver", "yanked": false}\n',
    ],
)
async def test_outdated_raises_on_unparseable_index_response(bad_body: str) -> None:
    async def fake_fetch(_url: str) -> str:
        return bad_body

    adapter = CargoAdapter(fetch_text=fake_fetch)
    with pytest.raises(PartialFailure, match="ripgrep"):
        await adapter.outdated([_cargo_pkg("ripgrep", "1.0.0")], RecordingRunner())


async def test_outdated_raises_on_unparseable_installed_version() -> None:
    async def fake_fetch(_url: str) -> str:
        raise AssertionError("should not fetch when installed version is invalid")

    adapter = CargoAdapter(fetch_text=fake_fetch)
    with pytest.raises(PartialFailure, match="ripgrep"):
        await adapter.outdated([_cargo_pkg("ripgrep", "bad-ver")], RecordingRunner())
