from __future__ import annotations

import struct
from dataclasses import replace
from pathlib import Path

import pytest

from overpkg.core import binaryinfo, detect
from overpkg.core.models import Installed, ReleaseCandidate, Scope
from tests.fakes import RecordingRunner

_HOMEPAGES = ("dpkg-query", "-W", "-f", "${Package}\t${Architecture}\t${Homepage}\n")


def elf(sections: dict[str, bytes]) -> bytes:
    """A minimal little-endian ELF64 file with the given sections."""
    names, body, entries = b"\0", b"", [(0, 0, 0)]
    for name, data in {**sections, ".shstrtab": b""}.items():
        offset = len(names)
        names += name.encode() + b"\0"
        if name == ".shstrtab":
            data = names
        entries.append((offset, 64 + len(body), len(data)))
        body += data
    header = b"\x7fELF\x02\x01\x01" + bytes(9)
    header += struct.pack(
        "<HHIQQQIHHHHHH", 2, 62, 1, 0, 0, 64 + len(body), 0, 64, 0, 0, 64, len(entries),
        len(entries) - 1,
    )  # fmt: skip
    table = b"".join(
        struct.pack("<IIQQQQIIQQ", n, 1, 0, 0, o, s, 0, 0, 1, 0) for n, o, s in entries
    )
    return header + body + table


def go_info(*lines: str) -> bytes:
    def varstr(data: bytes) -> bytes:
        out, size = b"", len(data)
        while size >= 0x80:
            out += bytes([size & 0x7F | 0x80])
            size >>= 7
        return out + bytes([size]) + data

    module = b"0" * 16 + "\n".join(lines).encode() + b"\n" + b"1" * 16
    header = b"\xff Go buildinf:" + bytes([8, 2]) + bytes(16)
    return header + varstr(b"go1.25.0") + varstr(module)


def binary(path: Path, data: bytes = b"#!/bin/sh\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    path.chmod(0o755)
    return path


# --- binaryinfo --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("lines", "repo", "version"),
    [
        (["mod\tgithub.com/cli/cli/v2\tv2.80.0+dirty\th1:x"], "cli/cli", "2.80.0"),
        (["mod\tgithub.com/o/r\t(devel)\t"], "o/r", ""),
        (["mod\tgithub.com/o/r\tv0.0.0-20260101120000-abcdefabcdef\t"], "o/r", ""),
        (
            ["mod\tgithub.com/o/r\t(devel)\t", 'build\t-ldflags="-s -X main.version=1.4.2 -w"'],
            "o/r",
            "1.4.2",
        ),
    ],
)
def test_go_binary(tmp_path: Path, lines: list[str], repo: str, version: str) -> None:
    path = binary(tmp_path / "tool", elf({".go.buildinfo": go_info("path\tx", *lines)}))
    assert binaryinfo.inspect(path) == binaryinfo.Origin(repo, version, "Go build information")


def test_go_binary_hosted_elsewhere(tmp_path: Path) -> None:
    info = go_info("mod\tgolang.org/x/tools\tv1.0.0\t")
    assert binaryinfo.inspect(binary(tmp_path / "x", elf({".go.buildinfo": info}))) is None


@pytest.mark.parametrize(
    ("filename", "version"), [("App-1.2.3-x86_64.AppImage", "1.2.3"), ("App.AppImage", "")]
)
def test_appimage(tmp_path: Path, filename: str, version: str) -> None:
    info = b"gh-releases-zsync|keepassxreboot|keepassxc|latest|K-*.AppImage.zsync".ljust(
        1024, b"\0"
    )
    origin = binaryinfo.inspect(binary(tmp_path / filename, elf({".upd_info": info})))
    assert origin is not None
    assert (origin.repo, origin.version) == ("keepassxreboot/keepassxc", version)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"#!/bin/sh\n",
        b"\x7fELF",
        elf({".text": b"code"}),
        elf({".upd_info": bytes(1024)}),
        elf({".upd_info": b"zsync|https://example.com/x.zsync"}),
        elf({".go.buildinfo": b"\xff Go buildinf:"}),
        elf({".go.buildinfo": go_info("mod\tgithub.com/o/r\tv1.0.0")[:40]}),
        elf({".go.buildinfo": go_info("mod\tgithub.com/o/r\tv1.0.0")})[:-70],
    ],
)
def test_other_and_damaged_files(tmp_path: Path, data: bytes) -> None:
    assert binaryinfo.inspect(binary(tmp_path / "x", data)) is None


def test_missing_file(tmp_path: Path) -> None:
    assert binaryinfo.inspect(tmp_path / "missing") is None


# --- packages ------------------------------------------------------------------------------


def user_pkg(manager: str, name: str, source: str | None = None) -> Installed:
    return Installed(manager, name, "1.0.0", Scope.USER, source=source)


async def test_language_managers_with_github_sources() -> None:
    packages = [
        user_pkg("pipx", "a", "git+https://github.com/o/a"),
        user_pkg("pipx", "local", "/home/user/github.com-stuff"),
        user_pkg("cargo", "b", "git+https://github.com/o/b?tag=v1#abc"),
        user_pkg("cargo", "c", "crates.io"),
        user_pkg("mise", "github:o/d"),
        user_pkg("mise", "ubi:o/e[exe=e]"),
        user_pkg("mise", "node"),
        user_pkg("go", "github.com/o/f", "github.com/o/f"),  # `go` updates these itself
    ]
    report = await detect.detect(packages, RecordingRunner(), dirs=())
    assert [c.repo for c in report.candidates] == ["o/a", "o/b", "o/d", "o/e"]
    assert [c.managed for c in report.candidates] == [False, False, True, True]
    assert report.candidates[0] == ReleaseCandidate(
        "o/a", "a", "1.0.0", "installed from GitHub by pipx", "pipx", "a"
    )
    assert report.failures == ()


@pytest.mark.parametrize("key", ["url", "git"])
async def test_uv_tool_receipt(tmp_path: Path, key: str) -> None:
    env = tmp_path / "tools" / "x"
    real = binary(env / "bin" / "x")
    link = tmp_path / "bin" / "x"
    link.parent.mkdir()
    link.symlink_to(real)
    (env / "uv-receipt.toml").write_text(
        f'[tool]\nrequirements = [{{ name = "x", {key} = "https://github.com/o/x/y.whl" }}]\n'
    )
    found = replace(user_pkg("uv-tool", "x"), binaries=(link,))
    report = await detect.detect([found, user_pkg("uv-tool", "y")], RecordingRunner(), dirs=())
    assert [(c.repo, c.package) for c in report.candidates] == [("o/x", "x")]


POLICY = """\
local-deb:
  Installed: 0.4.0
  Candidate: 0.4.0
  Version table:
 *** 0.4.0 100
        100 /var/lib/dpkg/status
newer-deb:
  Installed: 15.0.0-1
  Candidate: 15.0.0-1
  Version table:
 *** 15.0.0-1 100
        100 /var/lib/dpkg/status
     14.1.0-1 500
        500 http://deb.debian.org/debian trixie/main amd64 Packages
from-repo:
  Installed: 1.0-1
  Candidate: 1.0-1
  Version table:
 *** 1.0-1 500
        500 http://deb.debian.org/debian trixie/main amd64 Packages
        100 /var/lib/dpkg/status
superseded:
  Installed: 1.0-1
  Candidate: 1.0-2
  Version table:
     1.0-2 500
        500 http://deb.debian.org/debian trixie/main amd64 Packages
 *** 1.0-1 100
        100 /var/lib/dpkg/status
"""


def deb(name: str, *, explicit: bool = True) -> Installed:
    return Installed("apt", name, "1", Scope.SYSTEM, explicit=explicit, arch="amd64")


async def test_only_debs_unknown_to_apt_repositories() -> None:
    names = ["from-repo", "local-deb", "newer-deb", "superseded"]
    runner = RecordingRunner()
    homepages = "".join(f"{n}\tamd64\thttps://github.com/o/{n}\n" for n in names)
    homepages += "elsewhere\tamd64\thttps://example.com\nauto\tamd64\thttps://github.com/o/auto\n"
    runner.add(_HOMEPAGES, homepages)
    runner.add(("apt-cache", "policy", "--", *names), POLICY)
    packages = [*(deb(n) for n in names), deb("elsewhere"), deb("auto", explicit=False)]
    report = await detect.detect(packages, runner, dirs=())
    assert [c.package for c in report.candidates] == ["local-deb", "newer-deb"]
    # apt knows newer-deb from a repository, like gh when its own repository is disabled.
    assert [c.managed for c in report.candidates] == [False, True]
    assert not any(root for _, root in runner.calls)


async def test_apt_failure_keeps_other_candidates() -> None:
    runner = RecordingRunner()
    runner.add(_HOMEPAGES, returncode=2, stderr="broken")
    packages = [deb("x"), user_pkg("pipx", "a", "git+https://github.com/o/a")]
    report = await detect.detect(packages, runner, dirs=())
    assert [c.repo for c in report.candidates] == ["o/a"]
    assert [f.manager for f in report.failures] == ["github"]


# --- loose files ---------------------------------------------------------------------------


async def test_loose_files(tmp_path: Path) -> None:
    lazygit = elf({".go.buildinfo": go_info("mod\tgithub.com/jesseduffield/lazygit\tv0.68.0\t")})
    app = elf({".upd_info": b"gh-releases-zsync|o|MyApp|latest|x.zsync"})
    binary(tmp_path / "bin" / "lazygit", lazygit)
    binary(tmp_path / "bin" / "rg", elf({}))
    binary(tmp_path / "bin" / "yt-dlp", b"#!/usr/bin/env python3\nPK\x03\x04")
    # Installed by pip, and a link to a program of the system.
    binary(tmp_path / "bin" / "http", b"#!/usr/bin/python3\nimport sys\n")
    binary(tmp_path / "bin" / "ruff", b"#!/usr/bin/python3\nimport sys\n")
    (tmp_path / "bin" / "jq").symlink_to("/usr/bin/env")
    binary(tmp_path / "bin" / "unknown")
    (tmp_path / "bin" / "fd").write_text("not executable")
    claimed = binary(tmp_path / "bin" / "bat")
    binary(tmp_path / "apps" / "MyApp-2.1-x86_64.AppImage", app)
    packages = [
        replace(user_pkg("cargo", "bat", "crates.io"), binaries=(claimed,)),
        replace(user_pkg("localbin", "rg"), binaries=(tmp_path / "bin" / "rg",)),
    ]
    dirs = [tmp_path / "bin", tmp_path / "apps", tmp_path / "missing"]
    report = await detect.detect(packages, RecordingRunner(), dirs=dirs)
    assert [(c.repo, c.name, c.version) for c in report.candidates] == [
        ("jesseduffield/lazygit", "lazygit", "0.68.0"),
        ("o/MyApp", "MyApp", "2.1"),
        ("BurntSushi/ripgrep", "rg", ""),
        ("yt-dlp/yt-dlp", "yt-dlp", ""),
    ]
    assert all(c.manager is None and c.path is not None for c in report.candidates)


async def test_one_candidate_per_repository_packages_first(tmp_path: Path) -> None:
    binary(tmp_path / "rg", elf({}))
    packages = [user_pkg("pipx", "ripgrep", "git+https://github.com/burntsushi/ripgrep")]
    report = await detect.detect(packages, RecordingRunner(), dirs=[tmp_path])
    assert [c.manager for c in report.candidates] == ["pipx"]
    # A copy next to one that mise updates is the one to follow.
    packages = [user_pkg("mise", "ubi:BurntSushi/ripgrep")]
    report = await detect.detect(packages, RecordingRunner(), dirs=[tmp_path])
    assert [(c.manager, c.managed) for c in report.candidates] == [(None, False)]
