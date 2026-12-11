"""uv tool. Listing via `uv tool list --show-paths`."""

from __future__ import annotations

from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap


class UvToolAdapter(CommandAdapter):
    id = "uv-tool"
    command = "uv"
    caps = Cap.NONE  # declare LIST | OUTDATED once implemented
