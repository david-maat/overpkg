"""Turn core models into flat rows that CLI tables, Textual and Qt models all display."""

from __future__ import annotations

from dataclasses import asdict, dataclass

from overpkg.core.models import Installed


@dataclass(frozen=True, slots=True)
class PackageRow:
    name: str
    version: str
    manager: str
    scope: str
    explicit: bool

    @classmethod
    def from_installed(cls, pkg: Installed) -> PackageRow:
        return cls(pkg.name, pkg.version, pkg.manager, pkg.scope.value, pkg.explicit)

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
