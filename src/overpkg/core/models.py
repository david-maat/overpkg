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
    arch: str | None = None  # for managers with multi-arch installs (dpkg)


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
