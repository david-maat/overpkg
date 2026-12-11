"""pipx. Listing via `pipx list --json`."""

from __future__ import annotations

from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap


class PipxAdapter(CommandAdapter):
    id = "pipx"
    command = "pipx"
    caps = Cap.NONE  # declare LIST | OUTDATED once implemented
