"""Maps package instances to tool identities.

Order of evidence: curated TOML map, then Repology (cached, 1 req/s, v0.4+),
then binary-name guesses. Only curated matches migrate without asking.
"""

from __future__ import annotations

import tomllib
from collections.abc import Iterable
from functools import cache
from importlib.resources import files
from typing import Any, cast

from overpkg.core.models import Installed, ToolIdentity

# Keys of a curated entry that are not manager ids.
META_KEYS = frozenset({"binaries", "smoke", "smoke_by", "github"})


@cache
def load_curated() -> dict[str, dict[str, Any]]:
    text = files("overpkg.data").joinpath("identity.toml").read_text(encoding="utf-8")
    return cast(dict[str, dict[str, Any]], tomllib.loads(text).get("tool", {}))


def identify(pkg: Installed) -> ToolIdentity | None:
    for canonical, entry in load_curated().items():
        if entry.get(pkg.manager) == pkg.name:
            return ToolIdentity(canonical, "curated", 1.0)
    bins = {b.name for b in pkg.binaries}
    for canonical, entry in load_curated().items():
        if bins & set(entry.get("binaries", [])):
            return ToolIdentity(canonical, "binary-name", 0.5)
    if len(bins) == 1:
        return ToolIdentity(next(iter(bins)), "binary-name", 0.3)
    return None


def curated(tool: str) -> dict[str, Any] | None:
    """The curated entry for a canonical tool id, or None if the tool is not curated."""
    return load_curated().get(tool)


def native_names(tool: str) -> dict[str, str]:
    """Manager id -> native package name for a curated tool (empty if not curated)."""
    entry = curated(tool) or {}
    return {k: cast(str, v) for k, v in entry.items() if k not in META_KEYS}


def native_name(tool: str, manager: str) -> str | None:
    """The tool's package name on `manager`, or None when the map does not list one."""
    return native_names(tool).get(manager)


def smoke(tool: str, manager: str) -> tuple[str, ...]:
    """The smoke-test argv for the tool as installed by `manager`.

    Raises KeyError if the tool is not curated.
    """
    entry = curated(tool)
    if entry is None:
        raise KeyError(tool)
    by_manager = cast(dict[str, list[str]], entry.get("smoke_by", {}))
    return tuple(by_manager.get(manager) or cast(list[str], entry["smoke"]))


def instances(tool: str, packages: Iterable[Installed]) -> list[Installed]:
    """Installed instances of a curated tool, matched by exact native name only.

    Binary-name guesses are deliberately ignored: migration must never act on a guess.
    """
    names = native_names(tool)
    return [p for p in packages if names.get(p.manager) == p.name]
