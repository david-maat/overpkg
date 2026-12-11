"""apt/dpkg. Listing via `dpkg-query -W -f`, manual vs auto via `apt-mark showmanual`."""

from __future__ import annotations

from overpkg.core.adapters import CommandAdapter
from overpkg.core.models import Cap


class AptAdapter(CommandAdapter):
    id = "apt"
    command = "dpkg-query"
    caps = Cap.NONE  # declare LIST | OUTDATED once implemented
