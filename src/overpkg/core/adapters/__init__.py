"""Built-in adapters, one module per manager. Registered in pyproject.toml entry points."""

from __future__ import annotations

import shutil
from typing import ClassVar

from overpkg.core.adapter import AdapterBase


class CommandAdapter(AdapterBase):
    """An adapter that is available when its manager's command is on PATH."""

    command: ClassVar[str]

    async def available(self) -> bool:
        return shutil.which(self.command) is not None
