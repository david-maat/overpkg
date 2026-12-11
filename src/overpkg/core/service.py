"""The async facade. The only module frontends call for behaviour."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path

from overpkg.core import pathres, registry
from overpkg.core.adapter import Adapter, PartialFailure, Runner
from overpkg.core.events import Event, EventSink, null_sink
from overpkg.core.models import (
    AdapterFailure,
    Cap,
    Installed,
    Inventory,
    OutdatedReport,
    PathResolution,
    Update,
)
from overpkg.core.runner import SubprocessRunner

# Adapters whose entries are only kept when no other adapter claims the same file.
FALLBACK_ADAPTERS = frozenset({"localbin"})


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
        adapters, _ = await self._probe()
        return adapters

    async def _probe(self) -> tuple[list[Adapter], list[AdapterFailure]]:
        """Adapters whose manager is present. A probe that raises is reported, not fatal."""
        flags = await asyncio.gather(
            *(a.available() for a in self.adapters), return_exceptions=True
        )
        ok: list[Adapter] = []
        failures: list[AdapterFailure] = []
        for adapter, flag in zip(self.adapters, flags, strict=True):
            if isinstance(flag, BaseException):
                _reraise_fatal(flag)
                failures.append(AdapterFailure(adapter.id, f"probe failed: {_describe(flag)}"))
            elif flag:
                ok.append(adapter)
        return ok, failures

    async def inventory(self) -> Inventory:
        """List installed packages from every available adapter, concurrently."""
        available, failures = await self._probe()
        adapters = [a for a in available if Cap.LIST in a.caps]
        results = await asyncio.gather(
            *(self._list_one(a) for a in adapters), return_exceptions=True
        )
        packages: list[Installed] = []
        for adapter, res in zip(adapters, results, strict=True):
            if isinstance(res, PartialFailure):
                packages.extend(res.packages)
                failures.extend(AdapterFailure(adapter.id, e) for e in res.errors)
            elif isinstance(res, BaseException):
                _reraise_fatal(res)
                failures.append(AdapterFailure(adapter.id, _describe(res)))
                self._emit(Event("adapter-failed", adapter.id, _describe(res)))
            else:
                packages.extend(res)
        packages = _drop_claimed_fallbacks(packages)
        packages.sort(key=lambda p: (p.name.lower(), p.manager))
        return Inventory(tuple(packages), tuple(failures))

    async def outdated(self, inventory: Inventory | None = None) -> OutdatedReport:
        """Check every adapter that declares OUTDATED, concurrently."""
        inv = inventory or await self.inventory()
        by_manager: dict[str, list[Installed]] = defaultdict(list)
        for p in inv.packages:
            by_manager[p.manager].append(p)
        adapters = [a for a in self.adapters if Cap.OUTDATED in a.caps and by_manager.get(a.id)]
        results = await asyncio.gather(
            *(a.outdated(by_manager[a.id], self.runner) for a in adapters),
            return_exceptions=True,
        )
        updates: list[Update] = []
        failures = list(inv.failures)
        for adapter, res in zip(adapters, results, strict=True):
            if isinstance(res, PartialFailure):
                updates.extend(res.updates)
                failures.extend(AdapterFailure(adapter.id, e) for e in res.errors)
            elif isinstance(res, BaseException):
                _reraise_fatal(res)
                failures.append(AdapterFailure(adapter.id, _describe(res)))
            else:
                updates.extend(res)
        updates.sort(key=lambda u: (u.package.name.lower(), u.package.manager))
        return OutdatedReport(tuple(updates), tuple(failures))

    async def path_report(
        self, inventory: Inventory | None = None, path_entries: Sequence[str] | None = None
    ) -> list[PathResolution]:
        inv = inventory or await self.inventory()
        return await asyncio.to_thread(pathres.resolve_all, inv.packages, path_entries)

    async def _list_one(self, adapter: Adapter) -> list[Installed]:
        self._emit(Event("adapter-start", adapter.id))
        pkgs = await adapter.list_installed(self.runner)
        self._emit(Event("adapter-done", adapter.id, f"{len(pkgs)} packages"))
        return pkgs


def _reraise_fatal(exc: BaseException) -> None:
    """Never swallow cancellation, Ctrl-C or SystemExit as an adapter failure."""
    if not isinstance(exc, Exception):
        raise exc


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _real(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


def _drop_claimed_fallbacks(packages: list[Installed]) -> list[Installed]:
    claimed: set[Path] = set()
    for p in packages:
        if p.manager not in FALLBACK_ADAPTERS:
            for b in p.binaries:
                claimed.add(b)
                claimed.add(_real(b))
    return [
        p
        for p in packages
        if p.manager not in FALLBACK_ADAPTERS
        or not any(b in claimed or _real(b) in claimed for b in p.binaries)
    ]
