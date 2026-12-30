"""Plain, frozen, serializable data shared by the core and every frontend.

Three separate models keep identity honest:
- `Installed`: a package instance as one manager sees it.
- `ToolIdentity`: the canonical project behind one or more instances.
- `Executable`: a file on disk, its symlink target and its owning instance.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Flag, StrEnum, auto
from pathlib import Path
from typing import Literal


class Cap(Flag):
    """What an adapter can do. Frontends hide actions an adapter does not declare."""

    NONE = 0
    LIST = auto()
    OUTDATED = auto()
    UPGRADE = auto()
    INSTALL = auto()
    REMOVE = auto()
    SEARCH = auto()
    SIMULATE = auto()
    PIN_VERSION = auto()


class Scope(StrEnum):
    SYSTEM = "system"
    USER = "user"


type Op = Literal["install", "remove", "upgrade"]


@dataclass(frozen=True, slots=True)
class Installed:
    manager: str
    name: str
    version: str
    scope: Scope
    binaries: tuple[Path, ...] = ()  # as the manager reports them, before symlink resolution
    explicit: bool = True  # apt manual vs auto, npm top-level vs dependency
    source: str | None = None  # e.g. "github:BurntSushi/ripgrep"
    arch: str | None = None  # for managers with multi-arch installs (dpkg, flatpak)
    branch: str | None = None  # flatpak branch ("stable", "beta"); with arch, one exact ref


@dataclass(frozen=True, slots=True)
class Update:
    package: Installed
    latest: str


@dataclass(frozen=True, slots=True)
class ToolIdentity:
    canonical: str  # e.g. "ripgrep"
    evidence: str  # "curated" | "repology" | "binary-name"
    confidence: float  # 0..1; only "curated" migrates without asking


@dataclass(frozen=True, slots=True)
class Executable:
    path: Path
    target: Path  # fully resolved symlink target
    owner: Installed | None  # None when no adapter claims the file


@dataclass(frozen=True, slots=True)
class PathResolution:
    """One command name: the copy that wins on PATH and the copies it shadows."""

    command: str
    winner: Executable
    shadowed: tuple[Executable, ...]
    context: str = "invoking-env"  # which PATH this applies to


@dataclass(frozen=True, slots=True)
class Step:
    """One mutation. Serializable so it can cross to the root helper and be re-validated."""

    manager: str
    op: Op
    name: str
    version: str | None
    scope: Scope
    needs_root: bool
    reversible: bool = True


@dataclass(frozen=True, slots=True)
class SimResult:
    ok: bool
    summary: str
    extra_changes: tuple[str, ...] = ()  # packages pulled in or removed as a side effect


@dataclass(frozen=True, slots=True)
class StepResult:
    step: Step
    ok: bool
    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True, slots=True)
class AdapterFailure:
    """An adapter that raised during a read. Reported, never fatal to the whole inventory."""

    manager: str
    error: str


@dataclass(frozen=True, slots=True)
class Inventory:
    packages: tuple[Installed, ...]
    failures: tuple[AdapterFailure, ...] = field(default=())


@dataclass(frozen=True, slots=True)
class OutdatedReport:
    updates: tuple[Update, ...]
    failures: tuple[AdapterFailure, ...] = field(default=())


# --- v0.2: plans and execution -------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Plan:
    """An ordered list of steps plus what simulation said about them.

    `simulations` holds one SimResult per manager that declares Cap.SIMULATE, keyed by
    manager id; it is empty until `Service.simulate` fills it. A frontend shows the plan,
    asks for confirmation, then hands it to `Service.execute`.
    """

    steps: tuple[Step, ...]
    simulations: tuple[tuple[str, SimResult], ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def needs_root(self) -> bool:
        return any(s.needs_root for s in self.steps)

    @property
    def ok(self) -> bool:
        return all(sim.ok for _, sim in self.simulations)


@dataclass(frozen=True, slots=True)
class ExecutionReport:
    """Results in step order. Execution stops at the first failed step; the rest are skipped."""

    results: tuple[StepResult, ...]
    skipped: tuple[Step, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.skipped and all(r.ok for r in self.results)


# --- v0.3: migration, journal, rollback ----------------------------------------------


type MigrationState = Literal["planned", "running", "done", "failed", "rolled-back"]


@dataclass(frozen=True, slots=True)
class MigrationPlan:
    """Move one curated tool from one manager to another.

    Order is always: install on `to_manager`, smoke-test, then remove from `source`.
    If anything after the install fails, rollback runs `rollback_steps`.
    """

    tool: str  # canonical id from the curated identity map, e.g. "ripgrep"
    source: Installed  # the instance being replaced
    to_manager: str
    to_name: str  # native package name on to_manager
    install: Plan
    remove: Plan
    smoke: tuple[str, ...]  # argv; argv[0] is run by the new copy's absolute path
    rollback_steps: tuple[Step, ...]
    # Explicit user overrides, set by a frontend before `Service.migrate`:
    allow_extra_changes: bool = False  # removing the source may also remove other packages
    allow_off_path: bool = False  # remove the source even if the new copy is not on PATH


@dataclass(frozen=True, slots=True)
class JournalEntry:
    id: int
    created: str  # ISO-8601 UTC
    tool: str
    from_manager: str
    from_name: str
    from_version: str
    to_manager: str
    to_name: str
    state: MigrationState
    steps_done: tuple[Step, ...] = ()
    error: str | None = None
    # A step that was dispatched but whose result was never recorded (crash, interrupt) or
    # that failed; its effect is unknown until checked against a fresh inventory.
    pending: Step | None = None
    # True: install steps succeeded and a fresh inventory confirmed the destination present.
    # False: install did not confirm creation. None: unknown (journal written before schema v3).
    created_target: bool | None = None
    # Exact identity of the source instance (schema v4); None on entries written before v4.
    from_scope: Scope | None = None
    from_arch: str | None = None
    from_branch: str | None = None
    from_source: str | None = None
    # Observed destination version once confirmed installed (schema v4); None if unrecorded.
    to_version: str | None = None


@dataclass(frozen=True, slots=True)
class MigrationResult:
    entry: JournalEntry
    report: ExecutionReport
    smoke_ok: bool | None = None  # None when the smoke test did not run
    warnings: tuple[str, ...] = ()  # e.g. the command is no longer found on PATH


# --- GitHub releases -------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ReleaseAsset:
    """A file attached to a GitHub release."""

    name: str
    url: str
    size: int
    digest: str = ""  # "sha256:<hex>", "" for releases older than GitHub's digests


@dataclass(frozen=True, slots=True)
class Release:
    """One published GitHub release. `body` is the untrusted Markdown changelog."""

    tag: str
    name: str
    body: str
    published: str  # ISO-8601 UTC, "" when GitHub sends none
    prerelease: bool
    url: str
    assets: tuple[ReleaseAsset, ...] = ()  # without files for other operating systems


@dataclass(frozen=True, slots=True)
class ReleaseCandidate:
    """Something installed that appears to come from a GitHub repository's releases.

    `manager` and `package` name the owning package; for a file no manager owns they are
    None and `path` is set. `version` is "" when it cannot be told without running the file.
    """

    repo: str  # "owner/name"
    name: str
    version: str
    evidence: str  # why it was detected, shown to the user
    manager: str | None = None
    package: str | None = None
    path: Path | None = None
    managed: bool = False  # a package manager offers updates: only listed when added by hand
    file_id: str | None = None  # identity when the file was recognized only by name


@dataclass(frozen=True, slots=True)
class WatchedRepo:
    """A repository on the release list, as stored."""

    repo: str
    name: str
    version: str | None = None  # last known installed version
    seen: str | None = None  # newest tag when it was added, for unknown versions
    manager: str | None = None  # with `package` or `path`: where to read the live version
    package: str | None = None
    path: Path | None = None
    prereleases: bool = False
    auto: bool = False  # added by detection: dropped when the software is gone
    ignored: bool = False  # the user does not want to see it, although it is detected
    file_id: str | None = None  # identity for a file recognized only by name

    @property
    def linked(self) -> bool:
        """An installed copy was detected."""
        return self.manager is not None or self.path is not None


type UpdateKind = Literal["command", "deb", "file"]


@dataclass(frozen=True, slots=True)
class ReleaseUpdate:
    """How to replace the installed copy of a project with one of its releases.

    "command" runs `argv` as the user, "deb" installs `asset` with apt as root, and "file"
    puts the program from `asset` in place of `path` (as `target`, usually the same path).
    """

    repo: str
    name: str
    current: str | None  # None when the installed version is unknown
    tag: str
    kind: UpdateKind
    actions: tuple[str, ...]  # what will happen, for the user to review
    warnings: tuple[str, ...] = ()
    needs_root: bool = False
    argv: tuple[str, ...] = ()
    asset: ReleaseAsset | None = None
    package: str | None = None
    arch: str | None = None
    path: Path | None = None
    target: Path | None = None
    file_id: str | None = None
    siblings: tuple[tuple[Path, str], ...] = ()
    installation: Installed | None = None


@dataclass(frozen=True, slots=True)
class ReleaseUpdateResult:
    update: ReleaseUpdate
    error: str = ""

    @property
    def ok(self) -> bool:
        return not self.error


@dataclass(frozen=True, slots=True)
class ReleaseStatus:
    """A repository on the release list compared with its published releases."""

    watch: WatchedRepo
    installed: str | None  # None when the installed version is unknown
    releases: tuple[Release, ...]  # the comparable ones, newest first
    new: tuple[Release, ...]  # newer than `installed`, or than `watch.seen` if unknown
    checked: str | None = None  # when GitHub was last asked, ISO-8601 UTC
    live: bool = False  # `installed` was read from the package or file just now
    truncated: bool = False  # older new releases exist beyond the ones fetched
    update: ReleaseUpdate | None = None  # how to install `latest`, when there is reason to
    blocked: str = ""  # why there is no `update` although there is reason for one

    @property
    def latest(self) -> Release | None:
        return self.releases[0] if self.releases else None


@dataclass(frozen=True, slots=True)
class ReleaseReport:
    statuses: tuple[ReleaseStatus, ...]
    failures: tuple[AdapterFailure, ...] = field(default=())
    ignored: tuple[WatchedRepo, ...] = ()


@dataclass(frozen=True, slots=True)
class DetectionReport:
    candidates: tuple[ReleaseCandidate, ...]
    failures: tuple[AdapterFailure, ...] = field(default=())
