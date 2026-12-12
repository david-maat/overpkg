"""Move one curated tool from one package manager to another, journaled and reversible.

The order is fixed: install on the target, smoke-test the new copy by its absolute path,
check it is on PATH, then remove from the source. Each step is journaled as `pending`
before it is dispatched and moved to `steps_done` once its result is in, so a migration
that crashes half way leaves a record of what may have happened.

Undoing never trusts the journal alone. It compares with a fresh inventory: the old copy
is reinstalled if (and only if) it is missing, and the new copy is removed only once the
old one is verifiably back and only if this migration created it. When the state cannot
be determined, undo stops in "failed" rather than guessing, so the command never
disappears. A per-tool lock keeps a migration and an undo of the same tool apart.
"""

from __future__ import annotations

import asyncio
import os
import sqlite3
from collections.abc import Collection, Generator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from overpkg.core import identity, pathres, store
from overpkg.core.events import Event
from overpkg.core.models import (
    ExecutionReport,
    Installed,
    Inventory,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    MigrationState,
    Plan,
    Scope,
    Step,
    StepResult,
)

if TYPE_CHECKING:
    from overpkg.core.service import Service


class MigrationError(Exception):
    """A step, the smoke test or a rollback failed. The message is shown to the user."""


# --- planning ------------------------------------------------------------------------


async def plan_migration(
    svc: Service, tool: str, to_manager: str, inventory: Inventory | None = None
) -> MigrationPlan:
    """Plan moving a curated tool to `to_manager`. Raises ValueError with what to do."""
    to_name = _target_name(svc, tool, to_manager)
    inv = inventory or await svc.inventory()
    # A manager whose listing failed could hide the source or a copy already on the target.
    _require_listed(inv, {*identity.native_names(tool), to_manager}, "plan the migration")
    source = _pick_source(tool, to_manager, identity.instances(tool, inv.packages))
    try:
        install = svc.plan("install", to_manager, to_name)
        remove = svc.plan("remove", source.manager, svc.target_for(source), scope=source.scope)
    except Exception as exc:  # adapter.Unsupported, KeyError, NotImplementedError
        raise ValueError(f"cannot plan the migration of {tool}: {_describe(exc)}") from exc
    rollback_steps = _undo_steps(svc, (*install.steps, *remove.steps), source)
    install, remove = await asyncio.gather(svc.simulate(install), svc.simulate(remove))
    return MigrationPlan(
        tool=tool,
        source=source,
        to_manager=to_manager,
        to_name=to_name,
        install=install,
        remove=remove,
        smoke=identity.smoke(tool, to_manager),
        rollback_steps=rollback_steps,
    )


def _require_listed(inv: Inventory, managers: Collection[str], doing: str) -> None:
    """Raise ValueError when the inventory of any of `managers` is incomplete."""
    failed = [f for f in inv.failures if f.manager in managers]
    if failed:
        detail = "; ".join(f"{f.manager}: {f.error}" for f in failed)
        raise ValueError(f"cannot {doing}: listing packages failed ({detail})")


def _target_name(svc: Service, tool: str, to_manager: str) -> str:
    if identity.curated(tool) is None:
        raise ValueError(
            f"{tool!r} is not in the curated identity map; only curated tools can be "
            "migrated (see overpkg/data/identity.toml)"
        )
    known = {a.id for a in svc.adapters}
    if to_manager not in known:
        raise ValueError(f"unknown manager {to_manager!r} (known: {', '.join(sorted(known))})")
    to_name = identity.native_name(tool, to_manager)
    if to_name is None:
        targets = ", ".join(sorted(identity.native_names(tool))) or "none"
        raise ValueError(
            f"{tool} has no known package name on {to_manager}; it can be migrated to: {targets}"
        )
    return to_name


def _pick_source(tool: str, to_manager: str, found: Sequence[Installed]) -> Installed:
    """The one instance to migrate away from, or a ValueError that says what to do."""
    if not found:
        looked = ", ".join(f"{m}:{n}" for m, n in sorted(identity.native_names(tool).items()))
        raise ValueError(f"{tool} is not installed (looked for {looked})")
    sources = [p for p in found if p.manager != to_manager]
    on_target = [p for p in found if p.manager == to_manager]
    if not sources:
        raise ValueError(f"{tool} is already installed with {to_manager} only; nothing to do")
    if on_target:
        others = ", ".join(_label(p) for p in sources)
        raise ValueError(
            f"{tool} is already installed with {to_manager} and also with {others}; "
            f"remove the other copy with `overpkg remove` or its own manager instead"
        )
    if len(sources) > 1:
        others = ", ".join(_label(p) for p in sources)
        raise ValueError(
            f"{tool} is installed by several managers ({others}); remove all but one "
            "first, so there is exactly one copy to migrate from"
        )
    return sources[0]


def _undo_steps(svc: Service, done: Sequence[Step], source: Installed) -> tuple[Step, ...]:
    """Inverses of `done`, in reverse order. Raises ValueError if one has no inverse."""
    out: list[Step] = []
    for step in reversed(done):
        out.extend(_inverse(svc, step, source))
    return tuple(out)


def _inverse(svc: Service, step: Step, source: Installed) -> list[Step]:
    """The adapter's inverse of `step`. An empty inverse is an error: whatever the step's
    `reversible` flag says, a migration must never run a step it cannot take back."""
    try:
        adapter = svc.adapter(step.manager)
    except KeyError as exc:
        raise ValueError(f"no adapter {step.manager!r} to undo {_step_label(step)}") from exc
    before = (
        source
        if step.manager == source.manager and step.name in {source.name, svc.target_for(source)}
        else None
    )
    steps = adapter.inverse(step, before)
    if not steps:
        what = f" {before.version}" if before is not None else ""
        raise ValueError(f"{step.manager} cannot undo {_step_label(step)}{what}")
    return steps


def _extra_removals(remove: Plan) -> tuple[str, ...]:
    """Other packages a removal plan changes (apt reverse dependencies)."""
    return tuple(c for _, sim in remove.simulations for c in sim.extra_changes)


# --- running -------------------------------------------------------------------------


@dataclass
class _Run:
    """Mutable bookkeeping for one migration or rollback, mirrored into the journal."""

    conn: sqlite3.Connection
    entry_id: int
    done: list[Step]
    pending: Step | None = None
    results: list[StepResult] = field(default_factory=list[StepResult])
    skipped: list[Step] = field(default_factory=list[Step])
    warnings: list[str] = field(default_factory=list[str])

    def record(self, state: MigrationState, error: str | None = None) -> None:
        store.journal_update(
            self.conn,
            self.entry_id,
            state=state,
            steps_done=self.done,
            error=error,
            pending=self.pending,
        )

    def report(self) -> ExecutionReport:
        return ExecutionReport(tuple(self.results), tuple(self.skipped))


@contextmanager
def _locked(svc: Service, tool: str) -> Generator[None]:
    """The per-tool lock, with a busy lock reported as a ValueError for frontends."""
    try:
        with store.tool_lock(tool, svc.store_path):
            yield
    except store.LockBusy as exc:
        raise ValueError(f"{exc}; try again when it has finished") from exc


async def migrate(svc: Service, mplan: MigrationPlan) -> MigrationResult:
    """Journal, install, smoke-test, remove. Rolls back on any failure after install.

    Raises ValueError, before changing anything, when the simulation failed, when the
    removal would take other packages with it (unless `mplan.allow_extra_changes`), when
    the source or target changed since the plan was made, or when the tool is locked.

    The journal starts with `created_target=False` and flips it to `True` only after the
    install steps succeed and a fresh inventory shows the destination present. Limitation:
    the per-tool lock only covers overpkg, so a concurrent non-overpkg install between the
    pre-flight recheck and the install step cannot be distinguished.
    """
    if not (mplan.install.ok and mplan.remove.ok):
        raise ValueError("simulation failed; refusing to migrate")
    extra = _extra_removals(mplan.remove)
    if extra and not mplan.allow_extra_changes:
        raise ValueError(
            f"removing {_label(mplan.source)} would also change: {', '.join(extra)}; "
            "these are not restored by undo"
        )
    with _locked(svc, mplan.tool):
        await _recheck(svc, mplan)
        with closing(store.connect(svc.store_path)) as conn:
            entry_id = store.journal_add(
                conn,
                tool=mplan.tool,
                from_manager=mplan.source.manager,
                from_name=mplan.source.name,
                from_version=mplan.source.version,
                to_manager=mplan.to_manager,
                to_name=mplan.to_name,
                created_target=False,
                from_scope=mplan.source.scope,
                from_arch=mplan.source.arch,
                from_branch=mplan.source.branch,
                from_source=mplan.source.source,
            )
            run = _Run(conn, entry_id, [])
            run.record("running")
            smoke_ok: bool | None = None
            try:
                await _run_steps(svc, run, mplan.install.steps, mplan.remove.steps)
                target_pkgs = await _installed_target(svc, mplan)
                store.journal_set_created_target(
                    conn, entry_id, True, to_version=_target_version(target_pkgs)
                )
                target_bins = _target_binaries(target_pkgs, mplan)
                exe = await _new_executable(target_bins, mplan)
                smoke_ok = await _smoke(svc, mplan, exe)
                if not smoke_ok:
                    run.skipped.extend(mplan.remove.steps)
                    raise MigrationError(f"smoke test `{' '.join(mplan.smoke)}` failed")
                await _check_on_path(svc, run, mplan, exe, target_bins)
                await _recheck_remove(svc, run, mplan)
                await _run_steps(svc, run, mplan.remove.steps, ())
            except MigrationError as exc:
                await _claim_target_after_failed_install(svc, conn, entry_id, run, mplan)
                entry = store.journal_get(conn, entry_id)
                await _roll_back(svc, run, entry, str(exc))
            else:
                await _warn_after_remove(svc, run, mplan, exe, target_bins)
                run.record("done")
            return MigrationResult(
                store.journal_get(conn, entry_id), run.report(), smoke_ok, tuple(run.warnings)
            )


async def _recheck(svc: Service, mplan: MigrationPlan) -> None:
    """Fail unless the source is still installed as planned and the target still absent.

    A copy on the target that appeared after the preview would make the install a no-op,
    and rolling back would then remove the user's own copy.
    """
    inv = await svc.inventory()
    src = mplan.source
    _require_listed(inv, {src.manager, mplan.to_manager}, "start the migration")
    found = identity.instances(mplan.tool, inv.packages)
    target = [p for p in found if p.manager == mplan.to_manager]
    if target:
        raise ValueError(
            f"{mplan.tool} is now installed with {_label(target[0])}; nothing was changed, "
            "plan the migration again"
        )
    same = [
        p
        for p in found
        if (p.manager, p.name, p.version, p.scope, p.arch, p.branch, p.source)
        == (src.manager, src.name, src.version, src.scope, src.arch, src.branch, src.source)
    ]
    if not same:
        now = ", ".join(_label(p) for p in found if p.manager == src.manager) or "not installed"
        raise ValueError(
            f"{_label(src)} changed since the plan was made (now: {now}); nothing was "
            "changed, plan the migration again"
        )


async def _recheck_remove(svc: Service, run: _Run, mplan: MigrationPlan) -> None:
    """Re-simulate the removal right before running it so late dependents cannot slip past."""
    fresh = await svc.simulate(mplan.remove)
    if not fresh.ok:
        run.skipped.extend(mplan.remove.steps)
        detail = "; ".join(f"{m}: {s.summary}" for m, s in fresh.simulations if not s.ok)
        suffix = f": {detail}" if detail else ""
        raise MigrationError(
            f"removal simulation failed before removing {_label(mplan.source)}{suffix}"
        )
    extra = _extra_removals(fresh)
    if extra and not mplan.allow_extra_changes:
        run.skipped.extend(mplan.remove.steps)
        raise MigrationError(
            f"removing {_label(mplan.source)} would also change: {', '.join(extra)}; "
            "these are not restored by undo"
        )


async def rollback(svc: Service, journal_id: int) -> MigrationResult:
    """Undo a "done", "running" (crashed) or "failed" migration, reconciled with the
    current inventory (see the module docstring)."""
    with closing(store.connect(svc.store_path)) as conn:
        entry = _undoable(store.journal_get(conn, journal_id))
    with _locked(svc, entry.tool), closing(store.connect(svc.store_path)) as conn:
        entry = _undoable(store.journal_get(conn, journal_id))  # it may have changed meanwhile
        run = _Run(conn, journal_id, list(entry.steps_done), entry.pending)
        # An entry that is only "done" carries no error; keep the original one otherwise.
        await _roll_back(svc, run, entry, entry.error)
        return MigrationResult(store.journal_get(conn, journal_id), run.report())


def _undoable(entry: JournalEntry) -> JournalEntry:
    if entry.state == "planned":
        raise ValueError(f"migration #{entry.id} never started; there is nothing to undo")
    if entry.state == "rolled-back":
        raise ValueError(f"migration #{entry.id} was already rolled back")
    return entry


def journal(svc: Service, limit: int = 50) -> list[JournalEntry]:
    """Most recent migrations first."""
    with closing(store.connect(svc.store_path)) as conn:
        return store.journal_list(conn, limit)


async def _run_steps(svc: Service, run: _Run, steps: Sequence[Step], later: Sequence[Step]) -> None:
    """Execute steps one at a time. Each is journaled as pending before it is dispatched
    and as done once it succeeded; a failed step stays pending, because a failure can
    still have had an effect (dpkg removed the package, then a maintainer script failed).
    Raises MigrationError."""
    for i, step in enumerate(steps):
        run.pending = step
        run.record("running")
        result = await _execute_one(svc, step)
        run.results.append(result)
        if not result.ok:
            run.skipped.extend((*steps[i + 1 :], *later))
            raise MigrationError(f"{_step_label(step)} failed: {_result_error(result)}")
        run.done.append(step)
        run.pending = None
        run.record("running")


async def _execute_one(svc: Service, step: Step) -> StepResult:
    """Run one step through the service, turning an exception into a failed result."""
    try:
        report = await svc.execute(Plan((step,)))
    except Exception as exc:
        return StepResult(step, False, -1, stderr=_describe(exc))
    if not report.results:
        return StepResult(step, False, -1, stderr="step was not run")
    return report.results[0]


# --- rollback: reconcile with the inventory, then undo -------------------------------


@dataclass(frozen=True, slots=True)
class _Present:
    source: bool
    target: tuple[Installed, ...]


async def _roll_back(svc: Service, run: _Run, entry: JournalEntry, error: str | None) -> None:
    """Undo what actually happened. Ends "rolled-back", or "failed" with the reason."""
    manager = entry.from_manager
    svc._emit(Event("rollback-start", manager, error or ""))  # pyright: ignore[reportPrivateUsage]
    try:
        present = await _restore_source(svc, run, entry, error)
        await _remove_target(svc, run, entry, present)
    except (MigrationError, ValueError) as exc:
        message = f"{error}; rollback failed: {exc}" if error else f"rollback failed: {exc}"
        run.record("failed", message)
        svc._emit(Event("rollback-done", manager, f"failed: {exc}"))  # pyright: ignore[reportPrivateUsage]
        return
    run.done.clear()
    run.pending = None
    run.record("rolled-back", error)
    svc._emit(Event("rollback-done", manager, "ok"))  # pyright: ignore[reportPrivateUsage]


async def _restore_source(
    svc: Service, run: _Run, entry: JournalEntry, error: str | None
) -> _Present:
    """Make sure the old copy is installed, reinstalling it only if it is missing and this
    migration removed (or may have removed) it. Raises MigrationError otherwise."""
    present = await _present(svc, entry)
    removals = [s for s in _attempted(run) if s.manager == entry.from_manager]
    if not present.source:
        if not removals:
            raise MigrationError(
                f"{entry.from_manager} {entry.from_name} is not installed and this migration "
                f"did not remove it; {entry.to_manager} {entry.to_name} was left in place"
            )
        source = _journal_source(entry, removals)
        for step in reversed(removals):
            for inverse in _inverse(svc, step, source):
                await _run_inverse(svc, run, inverse)
        present = await _present(svc, entry)
        if not present.source:
            raise MigrationError(
                f"{entry.from_manager} {entry.from_name} is still not installed after "
                f"reinstalling it; {entry.to_manager} {entry.to_name} was left in place"
            )
    # The old copy is verifiably there: the removal side is settled.
    run.done = [s for s in run.done if s.manager != entry.from_manager]
    if run.pending is not None and run.pending.manager == entry.from_manager:
        run.pending = None
    run.record("running", error)
    return present


async def _remove_target(svc: Service, run: _Run, entry: JournalEntry, present: _Present) -> None:
    """Remove the new copy if it is there, this migration created it, and it is safe to remove."""
    if not present.target:
        return
    installs = [s for s in _attempted(run) if s.manager == entry.to_manager]
    if not installs or entry.created_target is not True:
        raise MigrationError(
            f"{entry.to_manager} {entry.to_name} is installed but this migration cannot tell "
            "whether it created it; it was left in place"
        )
    _check_target_version(entry, present.target)
    source = _journal_source(entry, ())
    inverse_steps = [
        inverse for step in reversed(installs) for inverse in _inverse(svc, step, source)
    ]
    await _simulate_target_removal(svc, entry, inverse_steps)
    for inverse in inverse_steps:
        await _run_inverse(svc, run, inverse)


def _check_target_version(entry: JournalEntry, present: Sequence[Installed]) -> None:
    """Refuse to remove the destination if its installed version changed since migration."""
    if entry.to_version is None:
        return
    observed = tuple(p.version for p in present)
    if any(v != entry.to_version for v in observed):
        found = ", ".join(observed)
        raise MigrationError(
            f"{entry.to_manager} {entry.to_name} version changed since this migration "
            f"(installed {entry.to_version}, now {found}); it was left in place"
        )


async def _simulate_target_removal(
    svc: Service, entry: JournalEntry, inverse_steps: Sequence[Step]
) -> None:
    """Simulate destination removal before running it so new dependents are never removed."""
    sim = await svc.simulate(Plan(tuple(inverse_steps)))
    extra = _extra_removals(sim)
    if not sim.ok:
        detail = "; ".join(f"{m}: {s.summary}" for m, s in sim.simulations if not s.ok)
        suffix = f": {detail}" if detail else ""
        extra_note = f" (would also change: {', '.join(extra)})" if extra else ""
        raise MigrationError(
            f"removal simulation failed for {entry.to_manager} {entry.to_name}{suffix}"
            f"{extra_note}; it was left in place, remove it manually"
        )
    if extra:
        raise MigrationError(
            f"removing {entry.to_manager} {entry.to_name} would also change: {', '.join(extra)}; "
            "it was left in place, remove it manually"
        )


async def _run_inverse(svc: Service, run: _Run, inverse: Step) -> None:
    result = await _execute_one(svc, inverse)
    run.results.append(result)
    if not result.ok:
        raise MigrationError(f"{_step_label(inverse)} failed: {_result_error(result)}")


def _attempted(run: _Run) -> list[Step]:
    """Steps that may have taken effect: the completed ones and the one in flight."""
    return [*run.done, *([run.pending] if run.pending is not None else [])]


async def _present(svc: Service, entry: JournalEntry) -> _Present:
    """Which copies a fresh inventory shows. Raises MigrationError when it cannot tell."""
    inv = await svc.inventory()
    try:
        _require_listed(inv, {entry.from_manager, entry.to_manager}, "tell what is installed")
    except ValueError as exc:
        raise MigrationError(f"{exc}; nothing more was undone") from exc
    source = _journal_source(entry, ())
    return _Present(
        source=any(_matches_source(p, entry, source) for p in inv.packages),
        target=tuple(
            p for p in inv.packages if (p.manager, p.name) == (entry.to_manager, entry.to_name)
        ),
    )


def _matches_source(pkg: Installed, entry: JournalEntry, source: Installed) -> bool:
    """True when `pkg` matches the source instance recorded in `entry`.

    Matches manager and name, plus scope, arch, branch, and source whenever the journal
    recorded them (entries written before schema v4 omit those fields).
    """
    if (pkg.manager, pkg.name) != (source.manager, source.name):
        return False
    if entry.from_scope is not None and pkg.scope is not source.scope:
        return False
    if source.arch is not None and pkg.arch != source.arch:
        return False
    if source.branch is not None and pkg.branch != source.branch:
        return False
    return entry.from_source is None or pkg.source == entry.from_source


def _journal_source(entry: JournalEntry, removals: Sequence[Step]) -> Installed:
    """The old copy as the journal knows it, for inventory matching and adapter inverses."""
    scope = (
        entry.from_scope
        if entry.from_scope is not None
        else (removals[0].scope if removals else Scope.USER)
    )
    return Installed(
        manager=entry.from_manager,
        name=entry.from_name,
        version=entry.from_version,
        scope=scope,
        source=entry.from_source,
        arch=entry.from_arch,
        branch=entry.from_branch,
    )


# --- the new copy: smoke test and PATH -----------------------------------------------


async def _claim_target_after_failed_install(
    svc: Service, conn: sqlite3.Connection, entry_id: int, run: _Run, mplan: MigrationPlan
) -> None:
    """A failed or unconfirmed install may still have left the destination installed (e.g.
    apt failing in postinst). `_recheck` saw it absent under the lock, so a copy present now
    came from this migration (modulo the documented non-overpkg race): claim it, so rollback
    removes it instead of leaving it behind. Leaves the flag alone if it cannot tell."""
    if store.journal_get(conn, entry_id).created_target:
        return
    if not any(s.manager == mplan.to_manager for s in _attempted(run)):
        return
    try:
        target_pkgs = await _installed_target(svc, mplan)
    except MigrationError:
        return
    store.journal_set_created_target(conn, entry_id, True, to_version=_target_version(target_pkgs))


def _target_version(installed: Sequence[Installed]) -> str | None:
    """The destination's installed version when unambiguous, else None."""
    versions = {p.version for p in installed if p.version}
    return next(iter(versions)) if len(versions) == 1 else None


async def _installed_target(svc: Service, mplan: MigrationPlan) -> list[Installed]:
    """Verify the destination package is present in a fresh inventory after install."""
    inv = await svc.inventory()
    try:
        _require_listed(inv, {mplan.to_manager}, "check the new copy")
    except ValueError as exc:
        raise MigrationError(str(exc)) from exc
    installed = [
        p for p in inv.packages if (p.manager, p.name) == (mplan.to_manager, mplan.to_name)
    ]
    if not installed:
        raise MigrationError(f"{mplan.to_manager} does not list {mplan.to_name} after the install")
    return installed


def _target_binaries(installed: Sequence[Installed], mplan: MigrationPlan) -> tuple[Path, ...]:
    """Destination binaries matching the smoke command, excluding the source copy's files."""
    command = mplan.smoke[0]
    old = _with_real(mplan.source.binaries)
    return tuple(
        b
        for pkg in installed
        for b in pkg.binaries
        if b.name == command and b not in old and _real(b) not in old
    )


async def _new_executable(candidates: Sequence[Path], mplan: MigrationPlan) -> Path:
    """The new copy's smoke command, by absolute path, from the installed target records.

    Never one of the old copy's files: the smoke test must prove the new copy works, and
    running `rg` from PATH could just as well run the old one.
    """
    for binary in candidates:
        if await asyncio.to_thread(_is_executable, binary):
            return binary
    command = mplan.smoke[0]
    raise MigrationError(
        f"no `{command}` executable from {mplan.to_manager} {mplan.to_name} was found to smoke-test"
    )


async def _smoke(svc: Service, mplan: MigrationPlan, exe: Path) -> bool:
    """Run the smoke argv with argv[0] replaced by the new copy's path; True on exit 0."""
    argv = (str(exe), *mplan.smoke[1:])
    svc._emit(Event("smoke-start", mplan.to_manager, " ".join(argv)))  # pyright: ignore[reportPrivateUsage]
    try:
        result = await svc.runner.run(argv)
    except Exception as exc:
        detail = f"failed: {_describe(exc)}"
    else:
        tail = (result.stderr or result.stdout).strip().splitlines()[-1:]
        detail = "ok" if result.returncode == 0 else f"failed: exit {result.returncode} {tail}"
    svc._emit(Event("smoke-done", mplan.to_manager, detail))  # pyright: ignore[reportPrivateUsage]
    return detail == "ok"


async def _check_on_path(
    svc: Service,
    run: _Run,
    mplan: MigrationPlan,
    exe: Path,
    target_bins: Sequence[Path],
) -> None:
    """Before the old copy goes, make sure the new one is reachable on PATH.

    Removing the old copy while the new one is off PATH would make the command vanish
    for the user, and the remedy (a PATH change) is theirs to make. Stopping here costs
    only the rollback of a fresh install, so this blocks unless `allow_off_path`.
    """
    command = mplan.smoke[0]
    if await asyncio.to_thread(_on_path, command, target_bins):
        return
    message = f"the new `{command}` ({exe}) is not on PATH; add {exe.parent} to PATH"
    if not mplan.allow_off_path:
        raise MigrationError(f"{message}, or allow it explicitly (--allow-off-path)")
    _warn(svc, run, mplan.to_manager, f"{message}; `{command}` will not be found until then")


async def _warn_after_remove(
    svc: Service,
    run: _Run,
    mplan: MigrationPlan,
    exe: Path,
    target_bins: Sequence[Path],
) -> None:
    """After the removal: say if the command no longer resolves to the new copy."""
    command = mplan.smoke[0]
    old_command = identity.smoke(mplan.tool, mplan.source.manager)[0]
    if old_command != command:
        _warn(svc, run, mplan.to_manager, f"the command is now `{command}`, not `{old_command}`")
    res = await asyncio.to_thread(pathres.resolve, command, ())
    if res is None:
        if not run.warnings:  # not already explained by the off-path warning
            _warn(svc, run, mplan.to_manager, f"`{command}` is no longer found on PATH")
        return
    new = _with_real(target_bins)
    if res.winner.path not in new and res.winner.target not in new:
        _warn(
            svc,
            run,
            mplan.to_manager,
            f"`{command}` resolves to {res.winner.path}, not to the new copy at {exe}",
        )


def _on_path(command: str, target_bins: Sequence[Path]) -> bool:
    res = pathres.resolve(command, ())
    if res is None:
        return False
    new = _with_real(target_bins)
    return any(e.path in new or e.target in new for e in (res.winner, *res.shadowed))


def _warn(svc: Service, run: _Run, manager: str, text: str) -> None:
    run.warnings.append(text)
    svc._emit(Event("step-output", manager, f"warning: {text}"))  # pyright: ignore[reportPrivateUsage]


# --- helpers -------------------------------------------------------------------------


def _is_executable(p: Path) -> bool:
    return p.is_file() and os.access(p, os.X_OK)


def _with_real(paths: Sequence[Path]) -> set[Path]:
    return {*paths, *(_real(p) for p in paths)}


def _real(p: Path) -> Path:
    try:
        return p.resolve()
    except OSError:
        return p


def _label(p: Installed) -> str:
    return f"{p.manager}:{p.name} {p.version}"


def _step_label(step: Step) -> str:
    version = f" {step.version}" if step.version else ""
    return f"{step.manager} {step.op} {step.name}{version}"


def _result_error(result: StepResult) -> str:
    text = (result.stderr or result.stdout).strip()
    return text.splitlines()[-1] if text else f"exit {result.returncode}"


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__
