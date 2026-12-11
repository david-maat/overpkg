"""Which copy of a command wins on PATH, and which copies it shadows.

Planned: shell hook for live resolution, opt-in login-shell PATH, shim expansion
for mise/asdf/pyenv by asking the tool.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from overpkg.core.models import Installed, PathResolution


def search_path(env: dict[str, str] | None = None) -> list[str]:
    """PATH entries of the invoking environment, in order, de-duplicated."""
    raw = (env if env is not None else os.environ).get("PATH", "")
    seen: set[str] = set()
    out: list[str] = []
    for entry in raw.split(os.pathsep):
        if entry and entry not in seen:
            seen.add(entry)
            out.append(entry)
    return out


def resolve_all(packages: Iterable[Installed]) -> list[PathResolution]:
    raise NotImplementedError("planned for v0.1")
