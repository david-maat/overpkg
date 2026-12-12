"""Flat rows for migration candidates, plans, results and the journal. Pure data."""

from __future__ import annotations

import shlex
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from overpkg.core.identity import load_curated
from overpkg.core.models import (
    Installed,
    JournalEntry,
    MigrationPlan,
    MigrationResult,
    Step,
)
from overpkg.views.plans import PlanRow, StepRow, plan_text, report_summary

# Journal states `Service.rollback` accepts; "planned" never started, "rolled-back" is final.
UNDOABLE_STATES = frozenset({"done", "running", "failed"})

# Keys of a curated identity entry that are not manager ids.
_NON_MANAGER_KEYS = frozenset({"binaries", "smoke"})


@dataclass(frozen=True, slots=True)
class MigrateCandidate:
    """A curated tool installed exactly once, and the managers it could move to."""

    tool: str
    manager: str
    name: str
    version: str
    targets: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.tool} ({_label(self.manager, self.name, self.version)})"


def migration_candidates(
    packages: Iterable[Installed],
    curated: Mapping[str, Mapping[str, Any]] | None = None,
    available: Collection[str] | None = None,
) -> list[MigrateCandidate]:
    """Curated tools with exactly one installed instance and at least one target manager.

    `available` limits targets to managers that are present; None allows every manager the
    curated entry names. Sorted by tool name.
    """
    entries = load_curated() if curated is None else curated
    pkgs = list(packages)
    out: list[MigrateCandidate] = []
    for tool, entry in sorted(entries.items()):
        names = {k: v for k, v in entry.items() if k not in _NON_MANAGER_KEYS}
        found = [p for p in pkgs if names.get(p.manager) == p.name]
        if len(found) != 1:
            continue
        src = found[0]
        targets = tuple(
            m for m in sorted(names) if m != src.manager and (available is None or m in available)
        )
        if targets:
            out.append(MigrateCandidate(tool, src.manager, src.name, src.version, targets))
    return out


@dataclass(frozen=True, slots=True)
class MigrationPlanRow:
    tool: str
    source: str  # "apt ripgrep 13.0.0"
    target: str  # "cargo ripgrep"
    install: PlanRow
    remove: PlanRow
    smoke: str  # shell-quoted argv
    rollback: tuple[StepRow, ...]

    @classmethod
    def from_plan(cls, mp: MigrationPlan) -> MigrationPlanRow:
        s = mp.source
        return cls(
            mp.tool,
            _label(s.manager, s.name, s.version),
            _label(mp.to_manager, mp.to_name),
            PlanRow.from_plan(mp.install),
            PlanRow.from_plan(mp.remove),
            shlex.join(mp.smoke),
            tuple(StepRow.from_step(st, i) for i, st in enumerate(mp.rollback_steps, start=1)),
        )

    @property
    def needs_root(self) -> bool:
        return self.install.needs_root or self.remove.needs_root

    @property
    def ok(self) -> bool:
        return self.install.ok and self.remove.ok

    @property
    def summary(self) -> str:
        return f"Move {self.tool}: {self.source} -> {self.target}"


@dataclass(frozen=True, slots=True)
class JournalRow:
    id: int
    created: str
    tool: str
    source: str
    target: str
    state: str
    error: str

    @classmethod
    def from_entry(cls, e: JournalEntry) -> JournalRow:
        return cls(
            e.id,
            e.created,
            e.tool,
            _label(e.from_manager, e.from_name, e.from_version),
            _label(e.to_manager, e.to_name),
            e.state,
            e.error or "",
        )

    @property
    def can_undo(self) -> bool:
        """Finished, interrupted ("running") and failed migrations can be rolled back."""
        return self.state in UNDOABLE_STATES


def migration_review_text(row: MigrationPlanRow) -> str:
    """Review-dialog body for a planned migration.

    `plan_text` already lists each simulation's extra changes (e.g. packages apt would
    also remove) and every plan warning, so nothing the core refuses on is hidden.
    """
    return (
        f"{row.summary}\n\n"
        f"Install:\n{plan_text(row.install)}\n\n"
        f"Smoke test: {row.smoke}\n\n"
        f"Remove:\n{plan_text(row.remove)}"
    )


def undo_review_text(entry: JournalEntry) -> str:
    """Review-dialog body for rolling back a journal entry: what will be undone, newest first.

    Built from `steps_done` (and the step whose outcome is unknown, if any), so it matches
    what `Service.rollback` actually works from for done, interrupted and failed entries.
    """
    lines = [f"Undo migration #{entry.id} of {entry.tool} ({entry.state}):"]
    pending: Step | None = getattr(entry, "pending", None)  # newer JournalEntry field
    if pending is not None:
        lines.append(f"  - check and undo if it took effect: {_undo_label(entry, pending)}")
    lines.extend(f"  - {_undo_label(entry, s)}" for s in reversed(entry.steps_done))
    if len(lines) == 1:
        lines.append("  - nothing was changed; the entry is only marked rolled back")
    if entry.error:
        lines.append(f"\nOriginal error: {entry.error}")
    return "\n".join(lines)


def _undo_label(entry: JournalEntry, step: Step) -> str:
    """The inverse of one done step, e.g. "remove ripgrep (cargo, user)"."""
    where = f"({step.manager}, {step.scope.value})"
    if step.op == "install":
        return f"remove {step.name} {where}"
    if step.op == "remove":
        old = entry.from_version if step.manager == entry.from_manager else step.version
        version = f" {old}" if old else ""
        return f"reinstall {step.name}{version} {where}"
    return f"revert {step.op} of {step.name} {where}"


def migration_result_summary(result: MigrationResult) -> str:
    """E.g. "ripgrep: done (All 2 steps succeeded, smoke test passed)"."""
    parts = [report_summary(result.report)]
    if result.smoke_ok is not None:
        parts.append("smoke test passed" if result.smoke_ok else "smoke test FAILED")
    if result.entry.error:
        parts.append(result.entry.error)
    text = f"{result.entry.tool}: {result.entry.state} ({', '.join(parts)})"
    return "\n".join([text, *(f"warning: {w}" for w in result.warnings)])


def _label(*parts: str) -> str:
    return " ".join(p for p in parts if p)
