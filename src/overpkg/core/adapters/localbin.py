"""Executables in ~/.local/bin. The service drops the ones another adapter claims."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

from overpkg.core.adapter import AdapterBase, Runner
from overpkg.core.models import Cap, Installed, Scope


class LocalBinAdapter(AdapterBase):
    id = "localbin"
    caps = Cap.LIST

    def __init__(self, *, bin_dir: Path | None = None) -> None:
        self.bin_dir = bin_dir or Path.home() / ".local" / "bin"

    async def available(self) -> bool:
        return self.bin_dir.is_dir()

    async def list_installed(self, runner: Runner) -> list[Installed]:
        return await asyncio.to_thread(self._scan)

    def _scan(self) -> list[Installed]:
        out: list[Installed] = []
        try:
            entries = list(os.scandir(self.bin_dir))
        except OSError:
            return []
        for entry in entries:
            try:
                if not entry.is_file() or not os.access(entry.path, os.X_OK):
                    continue
            except OSError:
                continue
            path = Path(entry.path)
            # Version is unknown: running unowned binaries is opt-in and not done here.
            out.append(Installed(self.id, entry.name, "", Scope.USER, (path,)))
        return sorted(out, key=lambda p: p.name)
