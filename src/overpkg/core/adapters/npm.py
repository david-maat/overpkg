"""npm -g. Listing via `npm ls -g --json --depth=0`."""

from __future__ import annotations

from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap


class NpmAdapter(CommandAdapter):
    id = "npm"
    command = "npm"
    caps = Cap.NONE  # declare LIST | OUTDATED once implemented
