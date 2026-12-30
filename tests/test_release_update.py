"""Planning and installing release updates. Downloads are replaced by local bytes."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import tarfile
import zipfile
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from overpkg.core import binaryinfo, http, release_update, store
from overpkg.core.adapter import CommandResult, FileInstall
from overpkg.core.models import (
    Installed,
    Release,
    ReleaseAsset,
    ReleaseUpdate,
    Scope,
    WatchedRepo,
)
from overpkg.core.release_update import CannotUpdate
from overpkg.core.service import Service
from overpkg.helper import install as scripts
from tests.fakes import RecordingRunner
from tests.test_detect import elf as elf_with_sections
from tests.test_detect import go_info

BASE = "https://github.com/o/tool/releases/download/v2.0"


def elf(content: str = "", *, machine: int = 62, appimage: bool = False) -> bytes:
    ident = b"\x7fELF\x02\x01\x01\x00" + (b"AI\x02" if appimage else bytes(3)) + bytes(5)
    return ident + b"\x02\x00" + machine.to_bytes(2, "little") + bytes(60) + content.encode()


def tar(members: dict[str, bytes], mode: str = "w:gz") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode=mode) as t:  # type: ignore[call-overload]
        for name, data in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buffer.getvalue()


def zipped(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buffer.getvalue()


@pytest.fixture
def web(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, bytes]:
    """File name -> content of the files attached to the release."""
    content: dict[str, bytes] = {}

    async def download(url: str, dest: Path, *, size: int, progress: object = None) -> str:
        data = content[url.rpartition("/")[2]]
        assert len(data) == size
        dest.write_bytes(data)  # noqa: ASYNC240
        return hashlib.sha256(data).hexdigest()

    monkeypatch.setattr(http, "download", download)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return content


def release(web: dict[str, bytes], tag: str = "v2.0") -> Release:
    found = tuple(
        ReleaseAsset(n, f"{BASE}/{n}", len(d), f"sha256:{hashlib.sha256(d).hexdigest()}")
        for n, d in web.items()
    )
    return Release(tag, tag, "", "", False, "", found)


def program(tmp_path: Path, name: str = "tool", data: bytes | None = None) -> Path:
    path = tmp_path / "bin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(elf("old") if data is None else data)
    path.chmod(0o750)
    return path


def plan_file(path: Path, web: dict[str, bytes], tag: str = "v2.0") -> ReleaseUpdate:
    file_id = binaryinfo.file_identity(path.lstat()) if path.exists() else None
    return release_update.plan(
        WatchedRepo("o/tool", path.name, path=path, file_id=file_id), "1.0", release(web, tag), []
    )


async def run(update: ReleaseUpdate, root: object = None) -> list[str]:
    lines: list[str] = []
    await release_update.install(update, RecordingRunner(), lambda: root, lines.append)
    return lines


# --- files -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "pack"),
    [
        ("tool-linux-amd64", lambda d: d),
        ("tool-linux-amd64.tar.gz", lambda d: tar({"tool-2.0/README": b"hi", "tool-2.0/tool": d})),
        ("tool-linux-amd64.tar.xz", lambda d: tar({"tool": d}, "w:xz")),
        ("tool-linux-amd64.tbz", lambda d: tar({"tool": d}, "w:bz2")),
        ("tool-linux-amd64.zip", lambda d: zipped({"dir/": b"", "dir/tool": d})),
        ("tool-linux-amd64.gz", __import__("gzip").compress),
    ],
)
async def test_replaces_a_program(
    tmp_path: Path, web: dict[str, bytes], name: str, pack: Callable[[bytes], bytes]
) -> None:
    path = program(tmp_path)
    web[name] = pack(elf("new"))
    update = plan_file(path, web)
    assert (update.kind, update.needs_root, update.target) == ("file", False, path)
    assert update.actions[0].startswith(f"download {name} (")
    lines = await run(update)
    assert path.read_bytes() == elf("new")
    assert path.stat().st_mode & 0o777 == 0o750
    assert lines[-2:] == ["Downloaded, checksum matches", f"Installed {path}"]
    assert [p.name for p in path.parent.iterdir()] == ["tool"]  # nothing left behind
    assert list((store.cache_dir() / "downloads").iterdir()) == []


def project_binary(repo: str) -> bytes:
    return elf_with_sections({".go.buildinfo": go_info(f"mod\tgithub.com/{repo}\tv1.0")})


async def test_archive_replaces_only_the_reviewed_project_files(
    tmp_path: Path, web: dict[str, bytes]
) -> None:
    path = program(tmp_path)
    sibling = program(tmp_path, "toolx", project_binary("o/tool"))
    unknown = program(tmp_path, "helper")
    unrelated = program(tmp_path, "unrelated", project_binary("elsewhere/project"))
    owned = program(tmp_path, "owned", project_binary("o/tool"))
    web["tool-linux-amd64.tar.gz"] = tar(
        {
            "d/tool": elf("new"),
            "d/toolx": elf("newx"),
            "d/helper": elf("h"),
            "d/unrelated": elf("u"),
            "d/owned": elf("o"),
        }
    )
    package = Installed("cargo", "owned", "1.0", Scope.USER, (owned,))
    watch = WatchedRepo("o/tool", "tool", path=path, file_id=binaryinfo.file_identity(path.stat()))
    update = release_update.plan(watch, "1.0", release(web), [package])
    assert update.actions[2:] == (f"replace {sibling} if included in the archive",)
    await run(update)
    assert (path.read_bytes(), sibling.read_bytes()) == (elf("new"), elf("newx"))
    assert unknown.read_bytes() == elf("old")
    assert unrelated.read_bytes() == project_binary("elsewhere/project")
    assert owned.read_bytes() == project_binary("o/tool")


async def test_archive_rejects_a_reviewed_sibling_that_changed(
    tmp_path: Path, web: dict[str, bytes]
) -> None:
    path = program(tmp_path)
    sibling = program(tmp_path, "toolx", project_binary("o/tool"))
    web["tool-linux-amd64.tar.gz"] = tar({"tool": elf("new"), "toolx": elf("newx")})
    update = plan_file(path, web)
    sibling.write_bytes(elf("unrelated"))
    with pytest.raises(CannotUpdate, match="changed since"):
        await run(update)
    assert path.read_bytes() == elf("old")
    assert sibling.read_bytes() == elf("unrelated")


async def test_only_program_in_an_archive_may_have_another_name(
    tmp_path: Path, web: dict[str, bytes]
) -> None:
    path = program(tmp_path)
    web["tool-linux-amd64.tar.gz"] = tar({"prog": elf("new"), "prog.1": b"manual"})
    await run(plan_file(path, web))
    assert path.read_bytes() == elf("new")
    web["tool-linux-amd64.tar.gz"] = tar({"a": elf("a"), "b": elf("b")})
    with pytest.raises(CannotUpdate, match="cannot tell which program"):
        await run(plan_file(path, web))


@pytest.mark.parametrize(
    ("data", "message"),
    [
        (tar({"tool": elf("new", machine=183)}), "contains no program"),
        (tar({"tool": b"#!/bin/sh"}), "contains no program"),
        (b"not an archive", "is damaged"),
    ],
)
async def test_wrong_downloads_change_nothing(
    tmp_path: Path, web: dict[str, bytes], data: bytes, message: str
) -> None:
    path = program(tmp_path)
    web["tool-linux-amd64.tar.gz"] = data
    with pytest.raises(CannotUpdate, match=message):
        await run(plan_file(path, web))
    assert path.read_bytes() == elf("old")


async def test_checksum_mismatch_changes_nothing(tmp_path: Path, web: dict[str, bytes]) -> None:
    path = program(tmp_path)
    web["tool-linux-amd64"] = elf("new")
    update = plan_file(path, web)
    web["tool-linux-amd64"] = elf("bad")
    with pytest.raises(CannotUpdate, match="does not match the checksum"):
        await run(update)
    assert path.read_bytes() == elf("old")


async def test_appimage_follows_its_versioned_name(tmp_path: Path, web: dict[str, bytes]) -> None:
    path = program(tmp_path, "Tool-1.0-x86_64.AppImage", elf("old", appimage=True))
    web["Tool-2.0-x86_64.AppImage"] = elf("new", appimage=True)
    update = plan_file(path, web)
    target = path.with_name("Tool-2.0-x86_64.AppImage")
    assert update.target == target and "shortcuts" in update.warnings[0]
    await run(update)
    assert target.read_bytes() == elf("new", appimage=True) and not path.exists()


def test_appimage_names(tmp_path: Path, web: dict[str, bytes]) -> None:
    web["tool-linux-x86_64.appimage"] = elf("new", appimage=True)
    plain = program(tmp_path, "tool.appimage", elf(appimage=True))
    assert plan_file(plain, web).target == plain
    versioned = program(tmp_path, "My-Tool-1.0.AppImage", elf(appimage=True))
    assert plan_file(versioned, web).target == versioned.with_name("My-Tool-2.0.AppImage")
    program(tmp_path, "My-Tool-2.0.AppImage")
    with pytest.raises(CannotUpdate, match="already exists"):
        plan_file(versioned, web)


async def test_script_is_replaced_by_the_file_of_that_name(
    tmp_path: Path, web: dict[str, bytes]
) -> None:
    path = program(tmp_path, data=b"#!/usr/bin/env python3\nold")
    web["tool_linux"] = elf()
    with pytest.raises(CannotUpdate, match="no program for this system"):
        plan_file(path, web)
    web["tool"] = b"#!/usr/bin/env python3\nnew"
    await run(plan_file(path, web))
    assert path.read_bytes().endswith(b"new")


def test_files_that_cannot_be_replaced(tmp_path: Path, web: dict[str, bytes]) -> None:
    web["tool-linux-amd64"] = elf("new")
    link = tmp_path / "bin" / "link"
    link.symlink_to(program(tmp_path))
    with pytest.raises(CannotUpdate, match="part of a larger install"):
        plan_file(link, web)
    with pytest.raises(CannotUpdate, match="not a kind of program"):
        plan_file(program(tmp_path, "data", b"data"), web)
    with pytest.raises(CannotUpdate, match="unusual tag"):
        plan_file(program(tmp_path), web, "--upload-pack=x")
    with pytest.raises(CannotUpdate, match="No such file"):
        plan_file(tmp_path / "gone", web)


async def test_file_that_became_a_link_is_left_alone(tmp_path: Path, web: dict[str, bytes]) -> None:
    path = program(tmp_path)
    web["tool-linux-amd64"] = elf("new")
    update = plan_file(path, web)
    path.rename(path.with_name("real"))
    path.symlink_to("real")
    with pytest.raises(CannotUpdate, match="changed since"):
        await run(update)


# --- root --------------------------------------------------------------------------------


class ScriptRoot:
    """Runs the file installer as the test user."""

    def __init__(self) -> None:
        self.debs: list[tuple[str, str]] = []

    async def install_deb(
        self, path: Path, sha256: str, on_line: Callable[[str], None]
    ) -> CommandResult:
        self.debs.append((path.name, sha256))
        return CommandResult(("apt-get",), 0, "", "")

    async def install_files(
        self, files: Sequence[FileInstall], on_line: Callable[[str], None]
    ) -> CommandResult:
        rc = scripts.run(scripts.files_args(files), {})
        return CommandResult(("install-files",), rc, "", "")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write everywhere")
async def test_program_in_a_system_folder_needs_root(
    tmp_path: Path, web: dict[str, bytes], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, sibling = program(tmp_path), program(tmp_path, "toolx", project_binary("o/tool"))
    web["tool-linux-amd64.tar.gz"] = tar({"tool": elf("new"), "toolx": elf("newx")})
    monkeypatch.setattr(os, "access", lambda *_a: False)
    update = plan_file(path, web)
    assert update.needs_root and update.actions[1].endswith("as root")
    with pytest.raises(CannotUpdate, match="needs root"):
        await run(update)
    await run(update, ScriptRoot())
    assert (path.read_bytes(), sibling.read_bytes()) == (elf("new"), elf("newx"))
    assert path.stat().st_mode & 0o777 == 0o750


def replacement(new: Path, sha256: str, old: Path, target: Path | None = None) -> FileInstall:
    return FileInstall(new, sha256, old, target or old, binaryinfo.file_identity(old.lstat()))


def test_installer_checks_all_before_replacing_any(tmp_path: Path) -> None:
    new = tmp_path / "new file"
    new.write_bytes(b"new")
    sha256 = hashlib.sha256(b"new").hexdigest()
    a, b = program(tmp_path, "a"), program(tmp_path, "-b c")
    with pytest.raises(ValueError, match="nothing was installed"):
        scripts.replace_files(
            [replacement(new, sha256, a), replacement(new, "0" * 64, b)], privileged=True
        )
    assert a.read_bytes() == b.read_bytes() == elf("old")
    assert len(list(a.parent.iterdir())) == 2
    scripts.replace_files(
        [replacement(new, sha256, a, a.with_name("a2")), replacement(new, sha256, b)],
        privileged=True,
    )
    assert sorted(p.name for p in a.parent.iterdir()) == ["-b c", "a2"]
    assert b.read_bytes() == b"new"
    assert b.stat().st_mode & 0o7777 == 0o750


@pytest.mark.parametrize("kind", ["directory", "dangling link"])
def test_installer_does_not_replace_an_existing_rename_target(tmp_path: Path, kind: str) -> None:
    old = program(tmp_path)
    new = tmp_path / "new"
    new.write_bytes(b"new")
    target = old.with_name("new-name")
    if kind == "directory":
        target.mkdir()
    else:
        target.symlink_to("missing")
    with pytest.raises(ValueError, match="already exists"):
        scripts.replace_files(
            [replacement(new, hashlib.sha256(b"new").hexdigest(), old, target)], privileged=True
        )
    assert old.read_bytes() == elf("old")
    assert list(target.iterdir()) == [] if kind == "directory" else target.is_symlink()


def test_installer_revalidates_destination_mode_and_identity(tmp_path: Path) -> None:
    old = program(tmp_path)
    new = tmp_path / "new"
    new.write_bytes(b"new")
    sha256 = hashlib.sha256(b"new").hexdigest()
    update = replacement(new, sha256, old)
    old.write_bytes(elf("different"))
    with pytest.raises(ValueError, match="changed since"):
        scripts.replace_files([update], privileged=True)
    old.chmod(0o4750)
    with pytest.raises(ValueError, match="ordinary executable"):
        scripts.replace_files([replacement(new, sha256, old)], privileged=True)
    assert old.read_bytes() == elf("different")


def test_installer_requires_a_trusted_destination_directory(tmp_path: Path) -> None:
    old = program(tmp_path)
    new = tmp_path / "new"
    new.write_bytes(b"new")
    sha256 = hashlib.sha256(b"new").hexdigest()
    old.parent.chmod(0o777)
    with pytest.raises(ValueError, match="writable by other users"):
        scripts.replace_files([replacement(new, sha256, old)], privileged=True)
    old.parent.chmod(0o755)
    alias = tmp_path / "link"
    alias.symlink_to(old.parent, target_is_directory=True)
    with pytest.raises(OSError):
        scripts.replace_files([replacement(new, sha256, alias / old.name)], privileged=True)
    assert old.read_bytes() == elf("old")


def test_installer_refuses_odd_arguments() -> None:
    with pytest.raises(ValueError, match="absolute"):
        scripts.deb_args(Path("x.deb"), "0" * 64)
    with pytest.raises(ValueError, match="digest"):
        scripts.deb_args(Path("/x.deb"), "$(id)")
    with pytest.raises(ValueError, match="no files"):
        scripts.files_args([])


# --- packages ----------------------------------------------------------------------------


def plan_package(pkg: Installed, web: dict[str, bytes]) -> ReleaseUpdate:
    watch = WatchedRepo("o/tool", pkg.name, manager=pkg.manager, package=pkg.name)
    return release_update.plan(watch, pkg.version, release(web), [pkg])


DEB = Installed("apt", "tool", "1.0", Scope.SYSTEM, arch="amd64")


async def test_deb(web: dict[str, bytes]) -> None:
    with pytest.raises(CannotUpdate, match=r"no \.deb for amd64"):
        plan_package(DEB, web)
    web["tool_2.0_amd64.deb"] = b"deb"
    update = plan_package(DEB, web)
    assert update.needs_root and update.kind == "deb"
    runner, root = RecordingRunner(), ScriptRoot()

    def dpkg(package: str, arch: str) -> None:
        async def fake(argv: Sequence[str], **_kwargs: object) -> CommandResult:
            assert tuple(argv[:2]) == ("dpkg-deb", "--field")
            out = {"Package": package, "Architecture": arch}[argv[3]]
            return CommandResult(tuple(argv), 0, f"{out}\n", "")

        runner.run = fake  # type: ignore[method-assign, assignment]

    for package, arch, message in [("evil", "amd64", "contains evil"), ("tool", "arm64", "is for")]:
        dpkg(package, arch)
        with pytest.raises(CannotUpdate, match=message):
            await release_update.install(update, runner, lambda: root, lambda _l: None)
    assert root.debs == []
    dpkg("tool", "amd64")
    await release_update.install(update, runner, lambda: root, lambda _l: None)
    assert root.debs == [("tool_2.0_amd64.deb", hashlib.sha256(b"deb").hexdigest())]
    web["tool_2.0_ubuntu24_amd64.deb"] = b"deb"
    with pytest.raises(CannotUpdate, match="several"):
        plan_package(DEB, web)


def python_tool(tmp_path: Path, manager: str, filename: str, text: str, source: str | None = None):
    env = tmp_path / "env"
    (env / "bin").mkdir(parents=True, exist_ok=True)
    (env / "bin" / "tool").touch()
    (env / filename).write_text(text)
    return Installed(manager, "tool", "1.0", Scope.USER, (env / "bin" / "tool",), source=source)


WHEEL = "https://github.com/o/tool/releases/download/v1.0/tool-1.0-py3-none-any.whl"


@pytest.mark.parametrize(
    ("receipt", "expected"),
    [
        (
            f'requirements = [{{ name = "tool", extras = ["a", "b"], url = "{WHEEL}" }}]',
            [f"tool[a,b] @ {BASE}/tool-2.0-py3-none-any.whl"],
        ),
        (
            'requirements = [{ name = "tool", git = "https://github.com/o/tool?rev=v1.0" },'
            ' { name = "extra", specifier = ">=1" }]\npython = "3.13"',
            ["tool @ git+https://github.com/o/tool@v2.0", "--with", "extra>=1", "--python", "3.13"],
        ),
    ],
)
def test_uv_tool(tmp_path: Path, web: dict[str, bytes], receipt: str, expected: list[str]) -> None:
    web["tool-2.0-py3-none-any.whl"] = b""
    pkg = python_tool(tmp_path, "uv-tool", "uv-receipt.toml", f"[tool]\n{receipt}")
    assert list(plan_package(pkg, web).argv) == ["uv", "tool", "install", "--force", *expected]


def test_uv_tool_that_cannot_be_reproduced(tmp_path: Path, web: dict[str, bytes]) -> None:
    pkg = python_tool(tmp_path, "uv-tool", "uv-receipt.toml", "[tool]")
    with pytest.raises(CannotUpdate, match="cannot read how uv"):
        plan_package(pkg, web)
    receipt = f'[tool]\nrequirements = [{{ name = "tool", url = "{WHEEL}" }}'
    pkg = python_tool(tmp_path, "uv-tool", "uv-receipt.toml", receipt + "]")
    with pytest.raises(CannotUpdate, match="has no file like"):
        plan_package(pkg, web)
    web["tool-2.0-py3-none-any.whl"] = b""
    pkg = python_tool(
        tmp_path, "uv-tool", "uv-receipt.toml", receipt + ', { name = "x", path = "/x" }]'
    )
    with pytest.raises(CannotUpdate, match="extra packages"):
        plan_package(pkg, web)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("git+https://github.com/o/tool", "git+https://github.com/o/tool@v2.0"),
        (
            "tool[x] @ git+https://github.com/o/tool.git@v1.0#subdirectory=py",
            "tool[x] @ git+https://github.com/o/tool.git@v2.0#subdirectory=py",
        ),
        (WHEEL, f"{BASE}/tool-2.0-py3-none-any.whl"),
        (
            "https://github.com/o/tool/archive/refs/tags/v1.0.zip",
            "https://github.com/o/tool/archive/refs/tags/v2.0.tar.gz",
        ),
    ],
)
def test_pipx(tmp_path: Path, web: dict[str, bytes], source: str, expected: str) -> None:
    web["tool-2.0-py3-none-any.whl"] = b""
    metadata = json.dumps({"main_package": {"suffix": ""}, "injected_packages": {"more": {}}})
    pkg = python_tool(tmp_path, "pipx", "pipx_metadata.json", metadata, source)
    update = plan_package(pkg, web)
    assert update.argv == ("pipx", "install", "--force", expected)
    assert "more" in update.warnings[0]


def test_pipx_suffix_is_refused(tmp_path: Path, web: dict[str, bytes]) -> None:
    metadata = json.dumps({"main_package": {"suffix": "@1"}})
    pkg = python_tool(tmp_path, "pipx", "pipx_metadata.json", metadata, WHEEL)
    with pytest.raises(CannotUpdate, match="suffix"):
        plan_package(pkg, web)


def test_cargo_keeps_features(tmp_path: Path, web: dict[str, bytes]) -> None:
    source = "git+https://github.com/o/tool?tag=v1.0#abc"
    key = f"tool 1.0 ({source})"
    crates = {"installs": {key: {"features": ["a", "b"], "no_default_features": True}}}
    pkg = python_tool(tmp_path, "cargo", ".crates2.json", json.dumps(crates), source)
    assert " ".join(plan_package(pkg, web).argv) == (
        "cargo install --locked --force --git https://github.com/o/tool --tag v2.0 "
        "--no-default-features --features a,b tool"
    )


def test_mise_and_unknown_managers(web: dict[str, bytes]) -> None:
    pkg = Installed("mise", "ubi:o/tool[exe=t]", "1.0", Scope.USER)
    assert plan_package(pkg, web).argv == ("mise", "upgrade", "--bump", "ubi:o/tool")
    with pytest.raises(CannotUpdate, match="cannot update snap"):
        plan_package(Installed("snap", "tool", "1.0", Scope.SYSTEM), web)
    watch = WatchedRepo("o/tool", "tool", manager="apt", package="tool")
    with pytest.raises(CannotUpdate, match="no longer installed"):
        release_update.plan(watch, "1.0", release(web), [])


# --- through the service -------------------------------------------------------------------


async def test_service_continues_after_a_failure_and_records_versions(
    tmp_path: Path, web: dict[str, bytes]
) -> None:
    from contextlib import closing

    path = program(tmp_path)
    web["tool-linux-amd64"] = elf("new")
    good = plan_file(path, web)
    bad = ReleaseUpdate("o/bad", "bad", None, "v1", "command", (), argv=("false-cmd",))
    runner = RecordingRunner()
    runner.add(("false-cmd",), returncode=3, stderr="one\nbroken\n")
    db = tmp_path / "db"
    with closing(store.connect(db)) as conn:
        store.watch_put(conn, WatchedRepo("o/tool", "tool", path=path))
    events: list[tuple[str, str]] = []
    svc = Service([], runner, lambda e: events.append((e.kind, e.detail)), store_path=db)
    results = await svc.update_releases([bad, good])
    assert [(r.ok, r.error) for r in results] == [(False, "broken"), (True, "")]
    assert events[:2] == [("step-start", "update bad to v1"), ("step-done", "failed: broken")]
    assert events[-1] == ("step-done", "ok")
    with closing(store.connect(db)) as conn:
        assert store.watch_list(conn)[0].version == "v2.0"


def test_plans_an_asset_named_after_the_verified_renamed_repository(tmp_path: Path) -> None:
    from overpkg.core.github import parse_releases

    path = program(tmp_path)
    [published] = parse_releases(
        "o/tool",
        [
            {
                "id": 123,
                "tag_name": "v2.0",
                "url": "https://api.github.com/repos/new/project/releases/123",
                "html_url": "https://github.com/new/project/releases/tag/v2.0",
                "assets": [
                    {
                        "name": "project-linux-amd64",
                        "browser_download_url": "https://github.com/new/project/releases/download/v2.0/project-linux-amd64",
                        "size": 20,
                    }
                ],
            }
        ],
    )
    watch = WatchedRepo("o/tool", "tool", path=path, file_id=binaryinfo.file_identity(path.stat()))
    update = release_update.plan(watch, "1.0", published, [])
    assert update.asset == published.assets[0]
    assert update.path == path


def test_installer_rechecks_destination_after_staging(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = program(tmp_path)
    new = tmp_path / "new"
    new.write_bytes(b"new")
    sha256 = hashlib.sha256(b"new").hexdigest()
    copy = scripts._copy_verified

    def change_destination(*args) -> None:
        copy(*args)
        old.write_bytes(elf("changed while staging"))

    monkeypatch.setattr(scripts, "_copy_verified", change_destination)
    with pytest.raises(ValueError, match="changed since"):
        scripts.replace_files([replacement(new, sha256, old)], privileged=True)
    assert old.read_bytes() == elf("changed while staging")
    assert list(old.parent.iterdir()) == [old]


def test_deb_installer_passes_only_a_verified_private_copy_to_apt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from overpkg.helper.__main__ import HELPER_ENV

    source = tmp_path / "source.deb"
    source.write_bytes(b"test package")
    digest = hashlib.sha256(b"test package").hexdigest()
    staged: list[Path] = []

    def apt(argv: Sequence[str], **kwargs) -> subprocess.CompletedProcess[str]:
        assert argv[:4] == ("apt-get", "install", "-y", "--no-remove")
        path = Path(argv[-1])
        assert path != source and path.read_bytes() == b"test package"
        assert path.stat().st_mode & 0o777 == 0o644
        assert path.parent.stat().st_mode & 0o777 == 0o755
        assert kwargs["env"] == HELPER_ENV
        staged.append(path)
        return subprocess.CompletedProcess(argv, 0)

    monkeypatch.setattr(scripts.subprocess, "run", apt)
    assert scripts.run(scripts.deb_args(source, "0" * 64), HELPER_ENV) == 1
    assert staged == []
    assert scripts.run(scripts.deb_args(source, digest), HELPER_ENV) == 0
    assert len(staged) == 1 and not staged[0].parent.exists()
