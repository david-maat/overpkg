"""The async facade. The only module frontends call for behaviour."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence

from overpkg.core import pathres, registry
from overpkg.core.adapter import Adapter, Runner
from overpkg.core.events import Event, EventSink, null_sink
from overpkg.core.models import AdapterFailure, Cap, Installed, Inventory, PathResolution, Update
from overpkg.core.runner import SubprocessRunner


class Service:
    def __init__(
        self,
        adapters: Sequence[Adapter] | None = None,
        runner: Runner | None = None,
        on_event: EventSink = null_sink,
    ) -> None:
        self.adapters: list[Adapter] = (
            list(adapters) if adapters is not None else registry.discover()
        )
        self.runner: Runner = runner or SubprocessRunner()
        self._emit = on_event

    async def available_adapters(self) -> list[Adapter]:
        flags = await asyncio.gather(*(a.available() for a in self.adapters))
        return [a for a, ok in zip(self.adapters, flags, strict=True) if ok]

    async def inventory(self) -> Inventory:
        """List installed packages from every available adapter, concurrently."""
        adapters = [a for a in await self.available_adapters() if Cap.LIST in a.caps]
        results = await asyncio.gather(
            *(self._list_one(a) for a in adapters), return_exceptions=True
        )
        packages: list[Installed] = []
        failures: list[AdapterFailure] = []
        for adapter, res in zip(adapters, results, strict=True):
            if isinstance(res, BaseException):
                failures.append(AdapterFailure(adapter.id, str(res)))
                self._emit(Event("adapter-failed", adapter.id, str(res)))
            else:
                packages.extend(res)
        packages.sort(key=lambda p: (p.name.lower(), p.manager))
        return Inventory(tuple(packages), tuple(failures))

    async def outdated(self, inventory: Inventory | None = None) -> list[Update]:
        raise NotImplementedError("planned for v0.1")

    async def path_report(self, inventory: Inventory | None = None) -> list[PathResolution]:
        inv = inventory or await self.inventory()
        return pathres.resolve_all(inv.packages)

    async def _list_one(self, adapter: Adapter) -> list[Installed]:
        self._emit(Event("adapter-start", adapter.id))
        pkgs = await adapter.list_installed(self.runner)
        self._emit(Event("adapter-done", adapter.id, f"{len(pkgs)} packages"))
        return pkgs
