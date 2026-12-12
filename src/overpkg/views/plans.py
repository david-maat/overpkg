"""Flat rows for plans, simulations, execution results and progress events.

Pure data: no Textual or Qt imports, so the TUI, the GUI and the CLI render the same
plan the same way.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from overpkg.core.events import Event
from overpkg.core.models import ExecutionReport, Plan, SimResult, Step, StepResult, Update

ROOT_MARKER = "#"  # shown next to steps that run through the root helper


@dataclass(frozen=True, slots=True)
class StepRow:
    index: int  # 1-based position in the plan
    manager: str
    op: str
    name: str
    version: str  # "" when the step has no target version
    scope: str
    needs_root: bool
    reversible: bool

    @classmethod
    def from_step(cls, step: Step, index: int) -> StepRow:
        return cls(
            index,
            step.manager,
            step.op,
            step.name,
            step.version or "",
            step.scope.value,
            step.needs_root,
            step.reversible,
        )

    @property
    def root_marker(self) -> str:
        return ROOT_MARKER if self.needs_root else ""

    @property
    def label(self) -> str:
        """One-line description, e.g. "upgrade ripgrep -> 14.1.0 (cargo, user)".

        The scope is part of the label because some managers (flatpak) can hold the same
        package in both a user and a system installation.
        """
        target = f" -> {self.version}" if self.version else ""
        return f"{self.op} {self.name}{target} ({self.manager}, {self.scope})"


@dataclass(frozen=True, slots=True)
class SimRow:
    manager: str
    ok: bool
    summary: str
    extra_changes: tuple[str, ...] = ()

    @classmethod
    def from_sim(cls, manager: str, sim: SimResult) -> SimRow:
        return cls(manager, sim.ok, sim.summary, sim.extra_changes)

    @property
    def status(self) -> str:
        return "ok" if self.ok else "FAILED"


@dataclass(frozen=True, slots=True)
class PlanRow:
    """Everything a review dialog shows before asking for confirmation."""

    steps: tuple[StepRow, ...]
    simulations: tuple[SimRow, ...]
    warnings: tuple[str, ...]
    needs_root: bool
    ok: bool  # every simulation passed (vacuously true when nothing was simulated)

    @classmethod
    def from_plan(cls, plan: Plan) -> PlanRow:
        return cls(
            tuple(StepRow.from_step(s, i) for i, s in enumerate(plan.steps, start=1)),
            tuple(SimRow.from_sim(m, sim) for m, sim in plan.simulations),
            plan.warnings,
            plan.needs_root,
            plan.ok,
        )

    @property
    def managers(self) -> tuple[str, ...]:
        """Managers touched by the plan, in step order, without repeats."""
        return tuple(dict.fromkeys(s.manager for s in self.steps))

    @property
    def can_execute(self) -> bool:
        """There is something to run and no simulation predicted failure."""
        return bool(self.steps) and self.ok

    @property
    def summary(self) -> str:
        """E.g. "3 steps (1 needs root) across apt, cargo" or "Nothing to do"."""
        if not self.steps:
            return "Nothing to do"
        n = len(self.steps)
        text = f"{n} step{'s' if n != 1 else ''}"
        root = sum(1 for s in self.steps if s.needs_root)
        if root:
            text += f" ({root} needs root)"
        return f"{text} across {', '.join(self.managers)}"


@dataclass(frozen=True, slots=True)
class ResultRow:
    index: int
    manager: str
    op: str
    name: str
    status: str  # "ok" | "failed" | "skipped"
    returncode: int | None  # None for skipped steps
    detail: str  # last non-empty line of stderr (or stdout) for failures, else ""

    @classmethod
    def from_result(cls, result: StepResult, index: int) -> ResultRow:
        s = result.step
        detail = "" if result.ok else _last_line(result.stderr) or _last_line(result.stdout)
        status = "ok" if result.ok else "failed"
        return cls(index, s.manager, s.op, s.name, status, result.returncode, detail)

    @classmethod
    def skipped(cls, step: Step, index: int) -> ResultRow:
        return cls(index, step.manager, step.op, step.name, "skipped", None, "")


def result_rows(report: ExecutionReport) -> list[ResultRow]:
    """Executed steps then skipped steps, numbered in plan order."""
    rows = [ResultRow.from_result(r, i) for i, r in enumerate(report.results, start=1)]
    start = len(rows) + 1
    rows.extend(ResultRow.skipped(s, i) for i, s in enumerate(report.skipped, start=start))
    return rows


def report_summary(report: ExecutionReport) -> str:
    """E.g. "All 3 steps succeeded" or "1 of 3 steps failed, 1 skipped"."""
    total = len(report.results) + len(report.skipped)
    if report.ok:
        return f"All {total} step{'s' if total != 1 else ''} succeeded"
    failed = sum(1 for r in report.results if not r.ok)
    text = f"{failed} of {total} steps failed"
    if report.skipped:
        text += f", {len(report.skipped)} skipped"
    return text


def event_line(event: Event) -> str:
    """One progress-log line for an event, e.g. "[apt] step-done: ok"."""
    detail = f": {event.detail}" if event.detail else ""
    return f"[{event.manager}] {event.kind}{detail}"


def plan_text(row: PlanRow) -> str:
    """Plain-text rendering of a plan for logs, dialogs and the CLI."""
    lines = [row.summary]
    lines.extend(f"{s.index:>3}. {s.root_marker:1} {s.label}" for s in row.steps)
    for sim in row.simulations:
        lines.append(f"simulation {sim.manager}: {sim.status} - {sim.summary}")
        lines.extend(f"    also: {c}" for c in sim.extra_changes)
    lines.extend(f"warning: {w}" for w in row.warnings)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class UpdateChoice:
    """One selectable row of the Updates table, carrying the original `Update`.

    Frontends keep one choice per table row and hand `choice.update` to planning, so a
    selection never maps back by value: a user and a system Flatpak with the same id and
    versions stay two distinct choices.
    """

    update: Update

    @property
    def name(self) -> str:
        return self.update.package.name

    @property
    def manager(self) -> str:
        return self.update.package.manager

    @property
    def scope(self) -> str:
        return self.update.package.scope.value

    @property
    def arch(self) -> str:
        """ "" when the manager does not report an architecture."""
        return self.update.package.arch or ""

    @property
    def current(self) -> str:
        return self.update.package.version

    @property
    def latest(self) -> str:
        return self.update.latest

    @property
    def where(self) -> str:
        """E.g. "flatpak, user" or "apt, system, amd64"."""
        return ", ".join(x for x in (self.manager, self.scope, self.arch) if x)

    @property
    def label(self) -> str:
        """E.g. "org.gimp.GIMP 2.10.36 -> 2.10.38 (flatpak, user)"."""
        return f"{self.name} {self.current} -> {self.latest} ({self.where})"


def upgrade_review_text(updates: Sequence[Update], row: PlanRow) -> str:
    """Review-dialog body for an upgrade: the chosen updates, then the plan.

    The target versions come from the updates, since some managers' steps carry no
    version (they upgrade to whatever the remote has).
    """
    lines = ["Selected updates:"]
    lines.extend(f"  - {UpdateChoice(u).label}" for u in updates)
    return "\n".join(lines) + "\n\n" + plan_text(row)


class OperationGuard:
    """Allows at most one mutating operation (upgrade, migrate, undo) at a time.

    One guard is shared by everything in a frontend that changes the system. Acquire it
    before planning or review and release it when the operation has fully finished
    (in a `finally`). `acquire` returns a token, or None when another operation holds the
    guard; releasing with a stale token is a no-op, so a late cleanup can never release a
    newer operation. Listeners run after every change (e.g. to enable/disable buttons).
    """

    def __init__(self) -> None:
        self._active: str | None = None
        self._token = 0
        self._listeners: list[Callable[[], None]] = []

    @property
    def active(self) -> str | None:
        """Name of the running operation, e.g. "upgrade", or None when idle."""
        return self._active

    @property
    def busy(self) -> bool:
        return self._active is not None

    @property
    def token(self) -> int | None:
        """Token of the running operation (identifies it in events), None when idle."""
        return self._token if self._active is not None else None

    @property
    def reason(self) -> str:
        """Why mutations are disabled right now; "" when idle."""
        return f"Wait: {self._active} is still running" if self._active else ""

    def acquire(self, name: str) -> int | None:
        if self._active is not None:
            return None
        self._token += 1
        self._active = name
        self._notify()
        return self._token

    def release(self, token: int | None) -> None:
        if token is None or token != self._token or self._active is None:
            return
        self._active = None
        self._notify()

    def subscribe(self, listener: Callable[[], None]) -> None:
        self._listeners.append(listener)

    def _notify(self) -> None:
        for listener in list(self._listeners):
            listener()


def _last_line(text: str) -> str:
    lines: Sequence[str] = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return lines[-1] if lines else ""


def describe_error(exc: BaseException) -> str:
    """A readable message for any exception, never empty (e.g. "NotImplementedError")."""
    return str(exc) or type(exc).__name__
