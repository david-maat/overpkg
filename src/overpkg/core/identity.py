"""Maps package instances to tool identities.

Order of evidence: curated TOML map, then Repology (cached, 1 req/s, v0.4+),
then binary-name guesses. Only curated matches migrate without asking.
"""

from __future__ import annotations

import tomllib
from functools import cache
from importlib.resources import files
from typing import Any, cast

from overpkg.core.models import Installed, ToolIdentity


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
