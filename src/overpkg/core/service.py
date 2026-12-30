"""The async facade. The only module frontends call for behaviour."""

from __future__ import annotations

import asyncio
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Protocol, runtime_checkable

from overpkg.core import detect, migration, pathres, registry, release_update, releases
from overpkg.core.adapter import Adapter, PartialFailure, RootExecutor, Runner, Unsupported
from overpkg.core.events import Event, EventSink, null_sink
from overpkg.core.models import (
    AdapterFailure,
    Cap,
    ExecutionReport,
    Installed,
    Inventory,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    Op,
    OutdatedReport,
    PathResolution,
    Plan,
    ReleaseCandidate,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    ReleaseUpdateResult,
    Scope,
    SimResult,
    Step,
    StepResult,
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
        root: RootExecutor | None = None,
        store_path: Path | None = None,
    ) -> None:
        self.adapters: list[Adapter] = (
            list(adapters) if adapters is not None else registry.discover()
        )
        self.runner: Runner = runner or SubprocessRunner()
        self._emit = on_event
        # None means "create a HelperClient lazily on the first root step".
        self.root = root
        # None means the default XDG path (overpkg.core.store.connect()).
        self.store_path = store_path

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

    # --- v0.2: plan / simulate / execute ----------------------------------------------

    def adapter(self, manager: str) -> Adapter:
        """The adapter with this id. Raises KeyError for an unknown id."""
        for a in self.adapters:
            if a.id == manager:
                return a
        raise KeyError(manager)

    def plan(
        self,
        op: Op,
        manager: str,
        name: str,
        version: str | None = None,
        *,
        scope: Scope | None = None,
    ) -> Plan:
        """Ask one adapter for the steps of one operation. Raises Unsupported or KeyError.

        Pass `scope` when acting on an installed package, so managers with several
        installations (flatpak user/system) act on the right one.
        """
        adapter = self.adapter(manager)
        if _OP_CAPS[op] not in adapter.caps:
            raise Unsupported(manager, op)
        return Plan(tuple(adapter.plan(op, name, version, scope=scope)))

    def plan_upgrades(self, updates: Sequence[Update]) -> Plan:
        """One upgrade plan for many updates, grouped by manager, root steps first.

        Updates whose adapter lacks Cap.UPGRADE become warnings, not steps. Adapters that
        define `target_for(pkg)` name the exact instance (apt `name:arch`, flatpak
        `app/arch/branch`) so two instances of one name never collapse into one step.
        `u.latest` is passed along; adapters for which it is display-only drop it.
        """
        steps: list[Step] = []
        warnings: list[str] = []
        ordered = sorted(updates, key=lambda u: (u.package.manager, u.package.name.lower()))
        for u in ordered:
            p = u.package
            try:
                adapter = self.adapter(p.manager)
            except KeyError:
                warnings.append(f"{p.manager}: unknown manager, skipping {p.name}")
                continue
            if Cap.UPGRADE not in adapter.caps:
                warnings.append(f"{p.manager}: upgrades not supported, skipping {p.name}")
                continue
            try:
                steps.extend(
                    adapter.plan("upgrade", _upgrade_target(adapter, p), u.latest, scope=p.scope)
                )
            except Exception as exc:
                warnings.append(f"{p.manager}: cannot upgrade {p.name}: {_describe(exc)}")
        # Stable sort keeps each adapter's own step order within its group.
        steps.sort(key=lambda s: (not s.needs_root, s.manager))
        return Plan(tuple(steps), warnings=tuple(warnings))

    async def simulate(self, plan: Plan) -> Plan:
        """Fill `plan.simulations` for every manager in the plan that declares SIMULATE."""
        by_manager = _group_by_manager(plan.steps)
        adapters = [self.adapter(m) for m in by_manager if Cap.SIMULATE in self.adapter(m).caps]
        results = await asyncio.gather(
            *(a.simulate(by_manager[a.id], self.runner) for a in adapters),
            return_exceptions=True,
        )
        sims: list[tuple[str, SimResult]] = []
        for adapter, res in zip(adapters, results, strict=True):
            if isinstance(res, BaseException):
                _reraise_fatal(res)
                res = SimResult(ok=False, summary=_describe(res))
            sims.append((adapter.id, res))
        return replace(plan, simulations=tuple(sims))

    async def execute(self, plan: Plan) -> ExecutionReport:
        """Run the plan in order. Root steps are batched to `self.root`; user steps go to
        their adapter's `execute` with `self.runner`. Emits step-start/step-done events.
        Stops at the first failure and lists the remaining steps as skipped.
        """
        steps = plan.steps
        results: list[StepResult] = []
        i = 0
        while i < len(steps):
            if steps[i].needs_root:
                j = i
                while j < len(steps) and steps[j].needs_root:
                    j += 1
                batch_results = await self._execute_root(steps[i:j])
            else:
                batch_results = [await self._execute_user(steps[i])]
            results.extend(batch_results)
            i += len(batch_results)
            if not batch_results[-1].ok:
                break
        return ExecutionReport(tuple(results), skipped=steps[i:])

    async def _execute_root(self, batch: Sequence[Step]) -> list[StepResult]:
        """Send consecutive root steps as one helper session (one password prompt).

        The helper reports results only after the batch ends, so start/done events for
        root steps are emitted together as results arrive. Returns a non-empty list whose
        last element is the first failure, if any.
        """
        try:
            got = await self._root().execute(batch)
        except Exception as exc:
            got = [_failed(batch[0], f"root helper failed: {_describe(exc)}")]
        results: list[StepResult] = []
        for step, res in zip(batch, got, strict=False):
            if res.step != step:
                res = _failed(step, "root helper returned a result for a different step")
            self._emit(Event("step-start", step.manager, _label(step)))
            self._emit(Event("step-done", step.manager, _outcome(res)))
            results.append(res)
            if not res.ok:
                return results
        if len(results) < len(batch):
            step = batch[len(results)]
            res = _failed(step, "root helper returned no result for this step")
            self._emit(Event("step-start", step.manager, _label(step)))
            self._emit(Event("step-done", step.manager, _outcome(res)))
            results.append(res)
        return results

    def _root(self) -> RootExecutor:
        if self.root is None:
            from overpkg.helper.client import HelperClient

            self.root = HelperClient()
        return self.root

    async def _execute_user(self, step: Step) -> StepResult:
        self._emit(Event("step-start", step.manager, _label(step)))
        runner = self.runner
        if isinstance(runner, SubprocessRunner):
            runner = runner.streaming(
                lambda line: self._emit(Event("step-output", step.manager, line))
            )
        try:
            res = await self.adapter(step.manager).execute(step, runner)
        except Exception as exc:
            res = _failed(step, _describe(exc))
        self._emit(Event("step-done", step.manager, _outcome(res)))
        return res

    # --- v0.3: migration ---------------------------------------------------------------

    async def plan_migration(
        self, tool: str, to_manager: str, inventory: Inventory | None = None
    ) -> MigrationPlan:
        """Plan moving a curated tool to `to_manager`.

        Raises ValueError when the tool is not in the curated map, is not installed, is
        installed more than once with no unambiguous source, or has no name on to_manager.
        """
        return await migration.plan_migration(self, tool, to_manager, inventory)

    async def migrate(self, mplan: MigrationPlan) -> MigrationResult:
        """Journal, install, smoke-test, remove. On any failure after install, roll back
        automatically and record the entry as "rolled-back" (or "failed" if rollback failed).
        """
        return await migration.migrate(self, mplan)

    async def rollback(self, journal_id: int) -> MigrationResult:
        """Undo a "done", "running" or "failed" migration after reconciling with the
        current inventory: reinstall the old package if needed, then remove the new one
        only if this migration created it."""
        return await migration.rollback(self, journal_id)

    def journal(self, limit: int = 50) -> list[JournalEntry]:
        """Most recent migrations first."""
        return migration.journal(self, limit)

    def target_for(self, pkg: Installed) -> str:
        """The plan() target naming exactly this installed instance (apt `name:arch`,
        flatpak `app/arch/branch`); the plain name for adapters without the hook."""
        return _upgrade_target(self.adapter(pkg.manager), pkg)

    # --- GitHub releases ------------------------------------------------------------------

    async def releases(
        self, inventory: Inventory | None = None, *, refresh: bool = False
    ) -> ReleaseReport:
        """Compare installed software that came from GitHub, and the repositories added by
        hand, with their releases (cached for an hour unless `refresh`)."""
        inv = inventory or await self.inventory()
        found = await detect.detect(inv.packages, self.runner)
        await asyncio.to_thread(releases.sync, found, inv.failures, self.store_path)
        report = await releases.check(
            inv.packages,
            self.store_path,
            found,
            releases.unread_managers(found, inv.failures),
            refresh=refresh,
        )
        return replace(report, failures=(*inv.failures, *found.failures, *report.failures))

    async def update_releases(self, updates: Sequence[ReleaseUpdate]) -> list[ReleaseUpdateResult]:
        """Install new releases (`ReleaseStatus.update`), one after the other.

        They are independent, so one that fails does not stop the rest. Emits
        step-start/step-output/step-done events.
        """
        results: list[ReleaseUpdateResult] = []
        for update in updates:

            def on_line(line: str) -> None:
                self._emit(Event("step-output", "github", line))

            self._emit(Event("step-start", "github", f"update {update.name} to {update.tag}"))
            error = ""
            try:
                if update.installation is not None:
                    await self._validate_release_installation(update.repo, update.installation)
                await release_update.install(update, self.runner, self._root, on_line)
                releases.updated(update, self.store_path)
            except Exception as exc:
                error = _describe(exc)
            self._emit(Event("step-done", "github", f"failed: {error}" if error else "ok"))
            results.append(ReleaseUpdateResult(update, error))
        return results

    async def _validate_release_installation(self, repo: str, previous: Installed) -> None:
        """Check package provenance again after the user has reviewed the update."""
        inventory = await self.inventory()
        if previous in inventory.packages and all(
            f.manager != previous.manager for f in inventory.failures
        ):
            if previous.manager == "apt":
                report = await detect.detect([previous], self.runner, dirs=())
                current_repo = report.candidates[0].repo if report.candidates else None
            else:
                current_repo = await asyncio.to_thread(detect.package_repo, previous)
            if current_repo is not None and current_repo.lower() == repo.lower():
                return
        raise release_update.CannotUpdate(
            f"could not verify the {previous.manager} installation of {previous.name}; "
            "check for releases again"
        )

    async def watch_release(
        self,
        repo: str,
        *,
        version: str | None = None,
        prereleases: bool = False,
        inventory: Inventory | None = None,
    ) -> ReleaseStatus:
        """Add a GitHub repository ("owner/name" or a URL) that detection does not find, change
        its entry, or bring an ignored one back. Raises ValueError when GitHub does not know it."""
        repo = releases.parse_repo(repo)
        inv = inventory or await self.inventory()
        found = await detect.detect(inv.packages, self.runner)
        match: ReleaseCandidate | None = next(
            (c for c in found.candidates if c.repo.lower() == repo.lower()), None
        )
        return await releases.watch(
            repo,
            match,
            inv.packages,
            self.store_path,
            releases.unread_managers(found, inv.failures),
            version=version,
            prereleases=prereleases,
        )

    def unwatch_release(self, repo: str) -> None:
        """Take a repository off the list; one that detection finds is ignored from now on.
        Raises ValueError when it is not on the list."""
        releases.unwatch(repo, self.store_path)

    async def set_release_version(
        self, repo: str, version: str | None = None, inventory: Inventory | None = None
    ) -> ReleaseStatus:
        """Record the installed version of a repository on the list (default: its latest
        release). Raises ValueError when overpkg reads that version itself."""
        inv = inventory or await self.inventory()
        found = await detect.detect(inv.packages, self.runner)
        return await releases.set_version(
            repo,
            version,
            inv.packages,
            self.store_path,
            found,
            releases.unread_managers(found, inv.failures),
        )

    async def _list_one(self, adapter: Adapter) -> list[Installed]:
        self._emit(Event("adapter-start", adapter.id))
        pkgs = await adapter.list_installed(self.runner)
        self._emit(Event("adapter-done", adapter.id, f"{len(pkgs)} packages"))
        return pkgs


@runtime_checkable
class _TargetsInstances(Protocol):
    """Optional adapter hook: the plan() target naming exactly one installed instance."""

    def target_for(self, pkg: Installed) -> str: ...


def _upgrade_target(adapter: Adapter, pkg: Installed) -> str:
    return adapter.target_for(pkg) if isinstance(adapter, _TargetsInstances) else pkg.name


def _reraise_fatal(exc: BaseException) -> None:
    """Never swallow cancellation, Ctrl-C or SystemExit as an adapter failure."""
    if not isinstance(exc, Exception):
        raise exc


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


_OP_CAPS: dict[Op, Cap] = {"install": Cap.INSTALL, "remove": Cap.REMOVE, "upgrade": Cap.UPGRADE}


def _group_by_manager(steps: Sequence[Step]) -> dict[str, list[Step]]:
    """Steps per manager, managers in order of first appearance."""
    groups: dict[str, list[Step]] = {}
    for s in steps:
        groups.setdefault(s.manager, []).append(s)
    return groups


def _failed(step: Step, message: str) -> StepResult:
    return StepResult(step, ok=False, returncode=-1, stderr=message)


def _label(step: Step) -> str:
    return f"{step.op} {step.name}" + (f" {step.version}" if step.version else "")


def _outcome(res: StepResult) -> str:
    if res.ok:
        return "ok"
    lines = [ln for ln in res.stderr.splitlines() if ln.strip()]
    return f"failed: {lines[-1].strip() if lines else f'exit {res.returncode}'}"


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
