"""Turn core models into flat rows that CLI tables, Textual and Qt models all display."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from overpkg.core.models import Executable, Installed, PathResolution, Update


@dataclass(frozen=True, slots=True)
class PackageRow:
    name: str
    version: str
    manager: str
    scope: str
    explicit: bool
    arch: str | None = None

    @classmethod
    def from_installed(cls, pkg: Installed) -> PackageRow:
        return cls(pkg.name, pkg.version, pkg.manager, pkg.scope.value, pkg.explicit, pkg.arch)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def filter_rows(
    rows: list[PackageRow], *, manager: str | None = None, text: str | None = None
) -> list[PackageRow]:
    out = rows
    if manager:
        out = [r for r in out if r.manager == manager]
    if text:
        needle = text.lower()
        out = [r for r in out if needle in r.name.lower()]
    return out


@dataclass(frozen=True, slots=True)
class UpdateRow:
    name: str
    manager: str
    current: str
    latest: str
    arch: str | None = None

    @classmethod
    def from_update(cls, u: Update) -> UpdateRow:
        p = u.package
        return cls(p.name, p.manager, p.version, u.latest, p.arch)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class CopyRow:
    path: str
    target: str
    manager: str | None
    package: str | None
    version: str | None

    @classmethod
    def from_executable(cls, e: Executable) -> CopyRow:
        o = e.owner
        return cls(
            str(e.path),
            str(e.target),
            o.manager if o else None,
            o.name if o else None,
            (o.version or None) if o else None,
        )

    @property
    def owner_label(self) -> str:
        if self.manager is None:
            return "unowned"
        return " ".join(x for x in (self.manager, self.package, self.version) if x)

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True, slots=True)
class DupeRow:
    command: str
    winner: CopyRow
    shadowed: tuple[CopyRow, ...]

    @classmethod
    def from_resolution(cls, r: PathResolution) -> DupeRow:
        return cls(
            r.command,
            CopyRow.from_executable(r.winner),
            tuple(CopyRow.from_executable(e) for e in r.shadowed),
        )

    def as_dict(self) -> dict[str, object]:
        return {
            "command": self.command,
            "winner": self.winner.as_dict(),
            "shadowed": [s.as_dict() for s in self.shadowed],
        }
