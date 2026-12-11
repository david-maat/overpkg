"""Maps package instances to tool identities.

Order of evidence: curated TOML map, then Repology (cached, 1 req/s, v0.4+),
then binary-name guesses. Only curated matches migrate without asking.
"""

from __future__ import annotations

import tomllib
from importlib.resources import files
from typing import Any

from overpkg.core.models import Installed, ToolIdentity


def load_curated() -> dict[str, Any]:
    text = files("overpkg.data").joinpath("identity.toml").read_text(encoding="utf-8")
    return tomllib.loads(text).get("tool", {})


def identify(pkg: Installed) -> ToolIdentity | None:
    raise NotImplementedError("planned for v0.1")
