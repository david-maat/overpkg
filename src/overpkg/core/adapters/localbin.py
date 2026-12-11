"""Unowned executables in ~/.local/bin that no other adapter claims."""

from __future__ import annotations

from pathlib import Path

from overpkg.core.adapter import AdapterBase
from overpkg.core.models import Cap


class LocalBinAdapter(AdapterBase):
    id = "localbin"
    caps = Cap.NONE  # declare LIST once implemented

    async def available(self) -> bool:
        return (Path.home() / ".local" / "bin").is_dir()
