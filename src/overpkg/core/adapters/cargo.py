"""cargo install. Listing via `~/.cargo/.crates2.json`."""

from __future__ import annotations

from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap


class CargoAdapter(CommandAdapter):
    id = "cargo"
    command = "cargo"
    caps = Cap.NONE  # declare LIST | OUTDATED once implemented
