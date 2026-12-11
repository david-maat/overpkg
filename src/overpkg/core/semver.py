"""SemVer 2.0.0 parsing and ordering (used by cargo and npm)."""

from __future__ import annotations

import re
from dataclasses import dataclass

_SEMVER_RE = re.compile(
    r"^(?P<major>0|[1-9][0-9]*)"
    r"\.(?P<minor>0|[1-9][0-9]*)"
    r"\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    r"(?:\+(?P<build>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$"
)

type _PreId = tuple[int, int, str]


@dataclass(frozen=True, slots=True, order=True)
class SemVer:
    """SemVer 2.0.0 ordering key (build metadata intentionally omitted)."""

    major: int
    minor: int
    patch: int
    is_release: int  # 0 for prerelease, 1 for stable release
    pre: tuple[_PreId, ...]

    @property
    def is_prerelease(self) -> bool:
        return self.is_release == 0


def parse_semver(version: str, *, context: str) -> SemVer:
    match = _SEMVER_RE.fullmatch(version)
    if match is None:
        raise ValueError(f"invalid semver in {context}: {version!r}")

    pre_str = match.group("pre")
    if pre_str is None:
        pre: tuple[_PreId, ...] = ()
        is_release = 1
    else:
        pre = tuple(
            (0, int(ident), "") if ident.isdigit() else (1, 0, ident)
            for ident in pre_str.split(".")
        )
        is_release = 0

    return SemVer(
        major=int(match.group("major")),
        minor=int(match.group("minor")),
        patch=int(match.group("patch")),
        is_release=is_release,
        pre=pre,
    )


def is_newer(candidate: str, installed: str) -> bool:
    """True if `candidate` has higher SemVer precedence than `installed`."""
    return parse_semver(candidate, context="candidate") > parse_semver(
        installed, context="installed"
    )
