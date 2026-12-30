import re
from dataclasses import replace
from pathlib import Path

import pytest

from overpkg.core import identity
from overpkg.core.github import parse_repo
from tests.fakes import pkg

MANAGERS = {"apt", "cargo", "pipx", "uv-tool", "npm", "go", "mise", "snap", "flatpak"}
NAME_RE = {
    "apt": re.compile(r"^[a-z0-9][a-z0-9+.-]+$"),  # Debian policy 5.6.1
    "go": re.compile(r"^[a-z0-9.-]+\.[a-z]+(/[A-Za-z0-9._~-]+)+$"),
    "snap": re.compile(r"^[a-z0-9-]+$"),
}
DEFAULT_NAME = re.compile(r"^[A-Za-z0-9@][A-Za-z0-9._@/-]*$")


def test_curated_map_is_sane():
    tools = identity.load_curated()
    assert 15 <= len(tools) <= 30
    for tool, entry in tools.items():
        assert entry["binaries"] and all(isinstance(b, str) for b in entry["binaries"]), tool
        assert entry["smoke"][0] in entry["binaries"], tool
        assert set(entry) - identity.META_KEYS <= MANAGERS, tool
        names = identity.native_names(tool)
        assert names, tool
        for manager, name in names.items():
            assert NAME_RE.get(manager, DEFAULT_NAME).match(name), (tool, manager, name)
        for manager, argv in entry.get("smoke_by", {}).items():
            assert manager in names and argv[0] in entry["binaries"], tool


def test_curated_github_repositories_are_valid():
    repos = [e["github"] for e in identity.load_curated().values() if "github" in e]
    assert len(repos) >= 20
    assert all(parse_repo(r) == r for r in repos)


def test_no_native_name_is_claimed_by_two_tools():
    seen: dict[tuple[str, str], str] = {}
    for tool in identity.load_curated():
        for key in identity.native_names(tool).items():
            assert key not in seen, (tool, seen.get(key))
            seen[key] = tool


def test_curated_and_native_name():
    assert identity.curated("nope") is None
    entry = identity.curated("ripgrep")
    assert entry is not None and entry["binaries"] == ["rg"]
    assert identity.native_name("fd", "apt") == "fd-find"
    assert identity.native_name("fd", "npm") is None
    assert identity.native_name("nope", "apt") is None
    assert identity.native_name("fd", "smoke") is None


def test_smoke_uses_per_manager_override():
    assert identity.smoke("fd", "cargo") == ("fd", "--version")
    assert identity.smoke("fd", "apt") == ("fdfind", "--version")
    with pytest.raises(KeyError):
        identity.smoke("nope", "apt")


def test_instances_match_curated_names_only():
    rg_bin = replace(pkg("whatever", "npm"), binaries=(Path("/x/rg"),))
    packages = [pkg("ripgrep", "apt"), pkg("ripgrep", "cargo"), pkg("ripgrep", "npm"), rg_bin]
    assert [p.manager for p in identity.instances("ripgrep", packages)] == ["apt", "cargo"]
    assert identity.instances("nope", packages) == []


# Snaps that only install with `--classic`, which the snap adapter never adds.
CLASSIC_SNAPS = {"nvim", "go", "code", "helm", "kubectl", "node", "ruby", "rustup", "zig"}


def test_no_curated_snap_needs_classic_confinement():
    snaps = {e["snap"] for e in identity.load_curated().values() if "snap" in e}
    assert not snaps & CLASSIC_SNAPS
