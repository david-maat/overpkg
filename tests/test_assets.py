"""Choosing release assets, with the file names real projects use."""

from __future__ import annotations

import pytest

from overpkg.core import assets
from overpkg.core.models import ReleaseAsset


def files(*names: str) -> list[ReleaseAsset]:
    return [ReleaseAsset(n, f"https://github.com/o/r/releases/download/v1/{n}", 1) for n in names]


def pick(
    names: str, filename: str, repo: str, arch: str = "x86_64", appimage: bool = False
) -> str | None:
    found = assets.pick_program(
        files(*names.split()), filename=filename, repo=repo, arch=arch, appimage=appimage
    )
    return found.name if found else None


GH = """gh_2.1_checksums.txt gh_2.1_linux_386.tar.gz gh_2.1_linux_amd64.deb
gh_2.1_linux_amd64.rpm gh_2.1_linux_amd64.tar.gz gh_2.1_linux_arm64.tar.gz gh_2.1_macOS_amd64.zip
gh_2.1_windows_amd64.zip"""
RIPGREP = """ripgrep-16.0-aarch64-unknown-linux-gnu.tar.gz
ripgrep-16.0-i686-unknown-linux-gnu.tar.gz
ripgrep-16.0-x86_64-apple-darwin.tar.gz ripgrep-16.0-x86_64-unknown-linux-gnu.tar.gz
ripgrep-16.0-x86_64-unknown-linux-musl.tar.gz
ripgrep-16.0-x86_64-unknown-linux-musl.tar.gz.sha256"""
JQ = "jq-1.8.tar.gz jq-linux-amd64 jq-linux-arm64 jq-linux-armhf jq-linux-i386 jq-macos-amd64"
YT_DLP = """SHA2-256SUMS yt-dlp yt-dlp.exe yt-dlp.tar.gz yt-dlp_linux yt-dlp_linux.zip
yt-dlp_linux_aarch64 yt-dlp_macos yt-dlp_musllinux yt-dlp_win.zip"""
KEEPASSXC = """KeePassXC-2.8.0-1-x86_64.AppImage KeePassXC-2.8.0-aarch64.AppImage
KeePassXC-2.8.0-x86_64.AppImage KeePassXC-2.8.0-x86_64.AppImage.zsync KeePassXC-2.8.0-x86_64.dmg"""
NEOVIM = "nvim-linux-x86_64.appimage nvim-linux-x86_64.tar.gz nvim-macos-x86_64.tar.gz"


@pytest.mark.parametrize(
    ("names", "filename", "repo", "expected"),
    [
        (GH, "gh", "cli/cli", "gh_2.1_linux_amd64.tar.gz"),
        (RIPGREP, "rg", "BurntSushi/ripgrep", "ripgrep-16.0-x86_64-unknown-linux-musl.tar.gz"),
        (JQ, "jq", "jqlang/jq", "jq-linux-amd64"),
        (JQ, "jq-linux-amd64", "jqlang/jq", "jq-linux-amd64"),
        (YT_DLP, "yt-dlp", "yt-dlp/yt-dlp", "yt-dlp_linux"),
        (NEOVIM, "nvim", "neovim/neovim", "nvim-linux-x86_64.tar.gz"),
        ("tool-x86_64.tar.gz", "tool", "o/tool", "tool-x86_64.tar.gz"),
        ("tool-linux-amd64v3 tool-linux-amd64", "tool", "o/tool", "tool-linux-amd64"),
        # Nothing for Linux, a source archive, and somebody else's program.
        ("tool.exe tool-darwin-amd64", "tool", "o/tool", None),
        ("tool-1.0.tar.gz", "tool", "o/tool", None),
        ("other-linux-amd64", "tool", "o/tool", None),
    ],
)
def test_pick_program(names: str, filename: str, repo: str, expected: str | None) -> None:
    assert pick(names, filename, repo) == expected


@pytest.mark.parametrize(
    ("arch", "expected"),
    [
        ("aarch64", "ripgrep-16.0-aarch64-unknown-linux-gnu.tar.gz"),
        ("i386", "ripgrep-16.0-i686-unknown-linux-gnu.tar.gz"),
        ("riscv64", None),
    ],
)
def test_pick_other_architectures(arch: str, expected: str | None) -> None:
    assert pick(RIPGREP, "rg", "BurntSushi/ripgrep", arch) == expected


def test_pick_appimage() -> None:
    old = "KeePassXC-2.7.9-x86_64.AppImage"
    picked = pick(KEEPASSXC, old, "keepassxreboot/keepassxc", appimage=True)
    assert picked == "KeePassXC-2.8.0-x86_64.AppImage"
    assert pick(NEOVIM, "nvim.appimage", "neovim/neovim", appimage=True) == (
        "nvim-linux-x86_64.appimage"
    )
    assert pick(GH, "gh.AppImage", "cli/cli", appimage=True) is None


@pytest.mark.parametrize(
    ("names", "package", "arch", "expected"),
    [
        (
            "bat-musl_1.0_musl-linux-amd64.deb bat_1.0_amd64.deb bat_1.0_arm64.deb",
            "bat",
            "amd64",
            1,
        ),
        ("cf-fips-linux-amd64.deb cf-linux-amd64.deb", "cf", "amd64", 1),
        ("overpkg_1.0_all.deb", "overpkg", "all", 1),
        ("app_1.0_ubuntu22_amd64.deb app_1.0_ubuntu24_amd64.deb", "app", "amd64", 2),
        ("bat_1.0_arm64.deb bat_1.0_amd64.tar.gz", "bat", "amd64", 0),
    ],
)
def test_pick_deb(names: str, package: str, arch: str, expected: int) -> None:
    found = assets.pick_deb(files(*names.split()), package, arch)
    assert len(found) == expected
    if expected == 1:
        assert found[0].name.startswith((f"{package}_", f"{package}-linux"))


def test_same_file_ignores_the_version() -> None:
    wheels = files("tool-2.0.0rc1-py3-none-any.whl", "tool-2.0.0rc1.tar.gz")
    found = assets.same_file("tool-1.9-py3-none-any.whl", wheels)
    assert found is not None and found.name.endswith(".whl")
    assert assets.same_file("other-1.9-py3-none-any.whl", wheels) is None


@pytest.mark.parametrize(
    ("filename", "program"),
    [
        ("gh", "gh"),
        ("jq-linux-amd64", "jq"),
        ("KeePassXC-2.7.9-x86_64.AppImage", "KeePassXC"),
        ("nvim.appimage", "nvim"),
        ("docker-compose", "docker-compose"),
        ("7zz", "7zz"),
    ],
)
def test_program_name(filename: str, program: str) -> None:
    assert assets.program_name(filename) == program
