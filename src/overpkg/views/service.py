"""The slice of `overpkg.core.service.Service` that frontends use, as a Protocol.

Frontends type their service against this so tests can pass a fake; the real `Service`
satisfies it structurally. Keep it in step with Service's signatures.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol

from overpkg.core.adapter import Adapter
from overpkg.core.models import (
    ExecutionReport,
    Inventory,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    OutdatedReport,
    PathResolution,
    Plan,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    ReleaseUpdateResult,
    Update,
)


class ServiceAPI(Protocol):
    async def available_adapters(self) -> list[Adapter]: ...
    async def inventory(self) -> Inventory: ...
    async def outdated(self, inventory: Inventory | None = None) -> OutdatedReport: ...
    async def path_report(
        self, inventory: Inventory | None = None, path_entries: Sequence[str] | None = None
    ) -> list[PathResolution]: ...
    def plan_upgrades(self, updates: Sequence[Update]) -> Plan: ...
    async def simulate(self, plan: Plan) -> Plan: ...
    async def execute(self, plan: Plan) -> ExecutionReport: ...
    async def plan_migration(
        self, tool: str, to_manager: str, inventory: Inventory | None = None
    ) -> MigrationPlan: ...
    async def migrate(self, mplan: MigrationPlan) -> MigrationResult: ...
    async def rollback(self, journal_id: int) -> MigrationResult: ...
    def journal(self, limit: int = 50) -> list[JournalEntry]: ...
    async def releases(
        self, inventory: Inventory | None = None, *, refresh: bool = False
    ) -> ReleaseReport: ...
    async def update_releases(
        self, updates: Sequence[ReleaseUpdate]
    ) -> list[ReleaseUpdateResult]: ...
    async def watch_release(
        self,
        repo: str,
        *,
        version: str | None = None,
        prereleases: bool = False,
        inventory: Inventory | None = None,
    ) -> ReleaseStatus: ...
    def unwatch_release(self, repo: str) -> None: ...
    async def set_release_version(
        self, repo: str, version: str | None = None, inventory: Inventory | None = None
    ) -> ReleaseStatus: ...
