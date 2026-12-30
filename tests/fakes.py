"""Fake adapters and runners. Tests never touch real package managers."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path

from overpkg.core.adapter import Adapter, AdapterBase, CommandResult, Runner
from overpkg.core.events import Event, EventSink, null_sink
from overpkg.core.models import (
    AdapterFailure,
    Cap,
    Executable,
    ExecutionReport,
    Installed,
    Inventory,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    MigrationState,
    Op,
    OutdatedReport,
    PathResolution,
    Plan,
    Release,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    ReleaseUpdateResult,
    Scope,
    SimResult,
    Step,
    StepResult,
    Update,
    WatchedRepo,
)
from overpkg.core.service import Service


@dataclass
class RecordingRunner:
    """Returns canned output per argv and records every call. Unknown argv raises KeyError."""

    outputs: dict[tuple[str, ...], CommandResult] = field(default_factory=dict)
    calls: list[tuple[tuple[str, ...], bool]] = field(default_factory=list)

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        key = tuple(argv)
        self.calls.append((key, root))
        if key not in self.outputs:
            raise KeyError(f"RecordingRunner has no output for {key!r}")
        return self.outputs[key]

    def add(
        self, argv: Sequence[str], stdout: str = "", returncode: int = 0, stderr: str = ""
    ) -> None:
        self.outputs[tuple(argv)] = CommandResult(tuple(argv), returncode, stdout, stderr)


class FakeAdapter(AdapterBase):
    caps = Cap.LIST

    def __init__(self, id: str, pkgs: list[Installed], *, available: bool = True) -> None:
        self.id = id
        self._pkgs = pkgs
        self._available = available

    async def available(self) -> bool:
        return self._available

    async def list_installed(self, runner: Runner) -> list[Installed]:
        return self._pkgs


class OutdatedFakeAdapter(FakeAdapter):
    caps = Cap.LIST | Cap.OUTDATED

    def __init__(self, id: str, pkgs: list[Installed], latest: dict[str, str]) -> None:
        super().__init__(id, pkgs)
        self.latest = latest
        self.asked: list[str] = []

    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        self.asked.extend(p.name for p in pkgs)
        return [Update(p, self.latest[p.name]) for p in pkgs if p.name in self.latest]


class BrokenOutdatedAdapter(OutdatedFakeAdapter):
    async def outdated(self, pkgs: Sequence[Installed], runner: Runner) -> list[Update]:
        raise RuntimeError("registry down")


class BrokenAdapter(FakeAdapter):
    async def list_installed(self, runner: Runner) -> list[Installed]:
        raise RuntimeError("parser exploded")


def pkg(name: str, manager: str = "fake", version: str = "1.0") -> Installed:
    return Installed(manager=manager, name=name, version=version, scope=Scope.USER)


FIXTURES = Path(__file__).parent / "fixtures"


def fixture(relpath: str) -> str:
    """Read a recorded command output, e.g. fixture("npm/ls-g.json")."""
    return (FIXTURES / relpath).read_text(encoding="utf-8")


# --- v0.3 migration fakes ------------------------------------------------------------


class MutableFakeAdapter(FakeAdapter):
    """An adapter whose install/remove change its own package list, logging every step.

    `fail` holds (op, name) pairs whose execution fails; `log` is shared between adapters
    (and the smoke runner) so tests can assert the global order of operations.
    """

    caps = Cap.LIST | Cap.INSTALL | Cap.REMOVE | Cap.SIMULATE

    def __init__(
        self,
        id: str,
        pkgs: list[Installed],
        log: list[tuple[str, ...]],
        *,
        fail: set[tuple[str, str]] | None = None,
        sim_ok: bool = True,
        needs_root: bool = False,
    ) -> None:
        super().__init__(id, pkgs)
        self.log = log
        self.fail = fail if fail is not None else set()
        self.sim_ok = sim_ok
        self.needs_root = needs_root

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        return [Step(self.id, op, name, version, Scope.USER, self.needs_root)]

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult:
        return SimResult(self.sim_ok, "ok" if self.sim_ok else "conflicts")

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        self.log.append((self.id, step.op, step.name))
        if (step.op, step.name) in self.fail:
            return StepResult(step, False, 1, stderr="boom")
        if step.op == "install":
            self._pkgs.append(pkg(step.name, self.id, step.version or "9.9"))
        elif step.op == "remove":
            self._pkgs[:] = [p for p in self._pkgs if p.name != step.name]
        return StepResult(step, True, 0)

    def inverse(self, step: Step, before: Installed | None) -> list[Step]:
        if step.op == "install":
            return self.plan("remove", step.name)
        if step.op == "remove":
            return self.plan("install", step.name, before.version if before else None)
        return []


class PlanningService(Service):
    """A Service with simple plan/simulate/execute, so migration tests do not depend on
    the real v0.2 implementations."""

    def plan(
        self,
        op: Op,
        manager: str,
        name: str,
        version: str | None = None,
        *,
        scope: Scope | None = None,
    ) -> Plan:
        return Plan(tuple(self.adapter(manager).plan(op, name, version, scope=scope)))

    async def simulate(self, plan: Plan) -> Plan:
        managers = sorted({s.manager for s in plan.steps})
        sims = [
            (
                m,
                await self.adapter(m).simulate(
                    [s for s in plan.steps if s.manager == m], self.runner
                ),
            )
            for m in managers
        ]
        return replace(plan, simulations=tuple(sims))

    async def execute(self, plan: Plan) -> ExecutionReport:
        results: list[StepResult] = []
        for i, step in enumerate(plan.steps):
            res = await self.adapter(step.manager).execute(step, self.runner)
            results.append(res)
            if not res.ok:
                return ExecutionReport(tuple(results), plan.steps[i + 1 :])
        return ExecutionReport(tuple(results))


@dataclass
class SmokeRunner:
    """Answers every command with `returncode`, logging ("smoke", *argv)."""

    log: list[tuple[str, ...]]
    returncode: int = 0

    async def run(
        self, argv: Sequence[str], *, root: bool = False, check: bool = False
    ) -> CommandResult:
        self.log.append(("smoke", *argv))
        return CommandResult(tuple(argv), self.returncode, "", "" if not self.returncode else "bad")


# --- v0.2: mutations (core-exec) -------------------------------------------------------


class MutatingFakeAdapter(FakeAdapter):
    """Plans one step per op; `fail` names make execute fail; `sim` is the SimResult."""

    caps = Cap.LIST | Cap.OUTDATED | Cap.UPGRADE | Cap.INSTALL | Cap.REMOVE | Cap.SIMULATE

    def __init__(
        self,
        id: str,
        pkgs: list[Installed] | None = None,
        *,
        needs_root: bool = False,
        fail: frozenset[str] = frozenset(),
        sim: SimResult | None = None,
    ) -> None:
        super().__init__(id, pkgs or [])
        self.needs_root = needs_root
        self.fail = fail
        self.sim = sim or SimResult(ok=True, summary=f"{id}: ok")
        self.executed: list[Step] = []
        self.simulated: list[tuple[Step, ...]] = []

    def plan(
        self, op: Op, name: str, version: str | None = None, *, scope: Scope | None = None
    ) -> list[Step]:
        scope = Scope.SYSTEM if self.needs_root else Scope.USER
        return [Step(self.id, op, name, version, scope, self.needs_root)]

    async def simulate(self, steps: Sequence[Step], runner: Runner) -> SimResult:
        self.simulated.append(tuple(steps))
        return self.sim

    async def execute(self, step: Step, runner: Runner) -> StepResult:
        self.executed.append(step)
        ok = step.name not in self.fail
        return StepResult(step, ok, 0 if ok else 1, stderr="" if ok else "boom")


@dataclass
class FakeRootExecutor:
    """Records each batch; steps whose name is in `fail` fail and stop the batch."""

    fail: frozenset[str] = frozenset()
    batches: list[tuple[Step, ...]] = field(default_factory=list)

    async def execute(self, steps: Sequence[Step]) -> list[StepResult]:
        self.batches.append(tuple(steps))
        results: list[StepResult] = []
        for s in steps:
            ok = s.name not in self.fail
            results.append(StepResult(s, ok, 0 if ok else 100))
            if not ok:
                break
        return results


# --- Frontend fakes: a duck-typed Service with canned data ------------------------------


def step(name: str, manager: str = "fake", op: Op = "upgrade", *, root: bool = False) -> Step:
    scope = Scope.SYSTEM if root else Scope.USER
    return Step(manager, op, name, "2.0" if op != "remove" else None, scope, needs_root=root)


@dataclass
class FakeService:
    """Stands in for `overpkg.core.service.Service` in TUI/GUI tests.

    Every call is appended to `calls` as (method, argument) so tests can assert order.
    `on_event` receives the same events a real service would emit during execute/migrate.
    Set `fail_*` to an exception to make that method raise.
    """

    inventory_result: Inventory = field(default_factory=lambda: sample_inventory())
    outdated_result: OutdatedReport = field(default_factory=lambda: sample_outdated())
    dupes_result: list[PathResolution] = field(default_factory=lambda: sample_dupes())
    journal_result: list[JournalEntry] = field(default_factory=lambda: sample_journal())
    releases_result: ReleaseReport = field(default_factory=lambda: sample_releases())
    available: tuple[str, ...] = ("apt", "cargo", "npm")
    on_event: EventSink = null_sink
    calls: list[tuple[str, object]] = field(default_factory=list)
    fail_execute: Exception | None = None
    fail_migration_plan: Exception | None = None
    fail_journal: Exception | None = None
    fail_migrate: Exception | None = None
    fail_rollback: Exception | None = None
    fail_releases: Exception | None = None
    fail_watch: Exception | None = None
    fail_update: str = ""  # error reported for every release update
    # method name -> event: that method waits until the event is set (works from any
    # thread, so GUI tests can hold a call running on the worker loop).
    holds: dict[str, threading.Event] = field(default_factory=dict)

    async def _hold(self, method: str) -> None:
        gate = self.holds.get(method)
        while gate is not None and not gate.is_set():  # noqa: ASYNC110 - threading.Event
            await asyncio.sleep(0.005)

    async def available_adapters(self) -> list[Adapter]:
        self.calls.append(("available_adapters", None))
        return [FakeAdapter(m, []) for m in self.available]

    async def inventory(self) -> Inventory:
        self.calls.append(("inventory", None))
        await self._hold("inventory")
        return self.inventory_result

    async def outdated(self, inventory: Inventory | None = None) -> OutdatedReport:
        self.calls.append(("outdated", inventory))
        return self.outdated_result

    async def path_report(
        self, inventory: Inventory | None = None, path_entries: Sequence[str] | None = None
    ) -> list[PathResolution]:
        self.calls.append(("path_report", inventory))
        return self.dupes_result

    def plan_upgrades(self, updates: Sequence[Update]) -> Plan:
        self.calls.append(("plan_upgrades", tuple(updates)))
        steps = tuple(
            Step(
                u.package.manager,
                "upgrade",
                u.package.name,
                u.latest,
                u.package.scope,
                needs_root=u.package.scope is Scope.SYSTEM,
            )
            for u in updates
        )
        return Plan(steps)

    async def simulate(self, plan: Plan) -> Plan:
        self.calls.append(("simulate", plan))
        await self._hold("simulate")
        managers = dict.fromkeys(s.manager for s in plan.steps)
        sims = tuple((m, SimResult(True, f"{m}: would upgrade", ("libfoo",))) for m in managers)
        return replace(plan, simulations=sims, warnings=("npm: corepack is pinned",))

    async def execute(self, plan: Plan) -> ExecutionReport:
        self.calls.append(("execute", plan))
        await self._hold("execute")
        if self.fail_execute is not None:
            raise self.fail_execute
        results: list[StepResult] = []
        for s in plan.steps:
            self.on_event(Event("step-start", s.manager, s.name))
            self.on_event(Event("step-done", s.manager, "ok"))
            results.append(StepResult(s, True, 0))
        return ExecutionReport(tuple(results))

    async def plan_migration(
        self, tool: str, to_manager: str, inventory: Inventory | None = None
    ) -> MigrationPlan:
        self.calls.append(("plan_migration", (tool, to_manager)))
        if self.fail_migration_plan is not None:
            raise self.fail_migration_plan
        source = next(p for p in self.inventory_result.packages if p.name == tool)
        install = Plan((Step(to_manager, "install", tool, None, Scope.USER, needs_root=False),))
        remove = Plan(
            (Step(source.manager, "remove", source.name, None, source.scope, needs_root=True),)
        )
        return MigrationPlan(
            tool,
            source,
            to_manager,
            tool,
            install,
            remove,
            (tool, "--version"),
            (*remove.steps, *install.steps),
        )

    async def migrate(self, mplan: MigrationPlan) -> MigrationResult:
        self.calls.append(("migrate", mplan))
        await self._hold("migrate")
        if self.fail_migrate is not None:
            raise self.fail_migrate
        self.on_event(Event("smoke-start", mplan.to_manager, mplan.tool))
        self.on_event(Event("smoke-done", mplan.to_manager, "ok"))
        entry = journal_entry(99, mplan.tool, mplan.source.manager, mplan.to_manager, "done")
        steps = (*mplan.install.steps, *mplan.remove.steps)
        report = ExecutionReport(tuple(StepResult(s, True, 0) for s in steps))
        return MigrationResult(entry, report, smoke_ok=True)

    async def rollback(self, journal_id: int) -> MigrationResult:
        self.calls.append(("rollback", journal_id))
        await self._hold("rollback")
        if self.fail_rollback is not None:
            raise self.fail_rollback
        self.on_event(Event("rollback-start", "fake", str(journal_id)))
        self.on_event(Event("rollback-done", "fake", "ok"))
        old = next(e for e in self.journal_result if e.id == journal_id)
        entry = replace(old, state="rolled-back")
        return MigrationResult(entry, ExecutionReport(()))

    def journal(self, limit: int = 50) -> list[JournalEntry]:
        self.calls.append(("journal", limit))
        if self.fail_journal is not None:
            raise self.fail_journal
        return self.journal_result[:limit]

    async def releases(
        self, inventory: Inventory | None = None, *, refresh: bool = False
    ) -> ReleaseReport:
        self.calls.append(("releases", refresh))
        await self._hold("releases")
        if self.fail_releases is not None:
            raise self.fail_releases
        return self.releases_result

    async def watch_release(
        self,
        repo: str,
        *,
        version: str | None = None,
        prereleases: bool = False,
        inventory: Inventory | None = None,
    ) -> ReleaseStatus:
        self.calls.append(("watch_release", (repo, version, prereleases)))
        if self.fail_watch is not None:
            raise self.fail_watch
        status = release_status(repo, version, ["v1.0"])
        self.releases_result = replace(
            self.releases_result,
            statuses=(*self.releases_result.statuses, status),
            ignored=tuple(w for w in self.releases_result.ignored if w.repo != repo),
        )
        return status

    async def update_releases(self, updates: Sequence[ReleaseUpdate]) -> list[ReleaseUpdateResult]:
        self.calls.append(("update_releases", [u.repo for u in updates]))
        results: list[ReleaseUpdateResult] = []
        for u in updates:
            self.on_event(Event("step-start", "github", f"update {u.name} to {u.tag}"))
            await self._hold("update_releases")
            results.append(ReleaseUpdateResult(u, self.fail_update))
            self.on_event(Event("step-done", "github", self.fail_update or "ok"))
            if not self.fail_update:
                await self.set_release_version(u.repo, u.tag)
        return results

    def unwatch_release(self, repo: str) -> None:
        self.calls.append(("unwatch_release", repo))
        self.releases_result = replace(
            self.releases_result,
            statuses=tuple(s for s in self.releases_result.statuses if s.watch.repo != repo),
        )

    async def set_release_version(
        self, repo: str, version: str | None = None, inventory: Inventory | None = None
    ) -> ReleaseStatus:
        self.calls.append(("set_release_version", (repo, version)))
        old = next(s for s in self.releases_result.statuses if s.watch.repo == repo)
        new = replace(old, installed=version or old.releases[0].tag, new=(), update=None)
        self.releases_result = replace(
            self.releases_result,
            statuses=tuple(new if s is old else s for s in self.releases_result.statuses),
        )
        return new

    def called(self) -> list[str]:
        """Method names in call order."""
        return [name for name, _ in self.calls]


def sample_inventory() -> Inventory:
    return Inventory(
        (
            Installed("cargo", "bat", "0.24.0", Scope.USER),
            Installed("apt", "curl", "8.5.0", Scope.SYSTEM),
            Installed("npm", "prettier", "3.3.0", Scope.USER),
            Installed("apt", "ripgrep", "13.0.0", Scope.SYSTEM),
        ),
        (AdapterFailure("pipx", "pipx exploded"),),
    )


def sample_outdated() -> OutdatedReport:
    inv = sample_inventory()
    by_name = {p.name: p for p in inv.packages}
    return OutdatedReport(
        (
            Update(by_name["bat"], "0.25.0"),
            Update(by_name["curl"], "8.6.0"),
            Update(by_name["prettier"], "3.4.0"),
        ),
        inv.failures,
    )


def sample_dupes() -> list[PathResolution]:
    rg_cargo = Installed("cargo", "ripgrep", "14.1.0", Scope.USER)
    rg_apt = Installed("apt", "ripgrep", "13.0.0", Scope.SYSTEM)
    return [
        PathResolution(
            "rg",
            Executable(
                Path("/home/user/.cargo/bin/rg"), Path("/home/user/.cargo/bin/rg"), rg_cargo
            ),
            (Executable(Path("/usr/bin/rg"), Path("/usr/bin/rg"), rg_apt),),
        )
    ]


def journal_entry(
    id: int, tool: str, from_manager: str, to_manager: str, state: MigrationState
) -> JournalEntry:
    return JournalEntry(
        id, "2026-12-01T10:00:00Z", tool, from_manager, tool, "1.0", to_manager, tool, state
    )


def sample_journal() -> list[JournalEntry]:
    return [
        journal_entry(2, "fd", "apt", "cargo", "done"),
        journal_entry(1, "bat", "apt", "cargo", "rolled-back"),
    ]


def release(tag: str, body: str = "", *, published: str = "2026-12-01T10:00:00Z") -> Release:
    return Release(tag, tag, body, published, False, f"https://github.com/o/r/releases/tag/{tag}")


def release_status(
    repo: str, installed: str | None, tags: list[str], new: int = 0, *, live: bool = False
) -> ReleaseStatus:
    """A status whose newest `new` of `tags` count as new; every body names its tag."""
    releases = tuple(release(t, f"## Changes\n\nNotes for {t}") for t in tags)
    name = repo.rpartition("/")[2]
    watch = WatchedRepo(
        repo,
        name,
        installed,
        tags[0] if tags else None,
        "apt" if live else None,
        name if live else None,
    )
    return ReleaseStatus(
        watch, installed, releases, releases[:new], checked="2026-12-29T10:00:00+00:00", live=live
    )


def release_update(status: ReleaseStatus, *, root: bool = False) -> ReleaseUpdate:
    assert status.latest is not None
    return ReleaseUpdate(
        status.watch.repo,
        status.watch.name,
        status.installed,
        status.latest.tag,
        "file",
        ("download it", "replace the old one"),
        ("careful",),
        needs_root=root,
    )


def sample_releases() -> ReleaseReport:
    """fd is up to date, cli can be updated, fzf is outdated but blocked, bat is ignored."""
    cli = release_status("cli/cli", "2.80.0", ["v2.82.0", "v2.81.0", "v2.80.0"], new=2)
    fzf = release_status("junegunn/fzf", "0.75.0", ["v0.76.0", "v0.75.0"], new=1)
    return ReleaseReport(
        (
            release_status("sharkdp/fd", "10.0.0", ["v10.0.0"], live=True),
            replace(cli, update=release_update(cli)),
            replace(fzf, blocked="v0.76.0 has no program for this system"),
        ),
        ignored=(WatchedRepo("sharkdp/bat", "bat", "0.25", manager="apt", package="bat"),),
    )
