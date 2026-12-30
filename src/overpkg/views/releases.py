"""Rows and changelog text for the GitHub release watch list. Pure data."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from overpkg.core.models import (
    DetectionReport,
    Release,
    ReleaseCandidate,
    ReleaseReport,
    ReleaseStatus,
)

type RowStatus = Literal["new", "ok", "unknown", "empty", "detected"]

MAX_NOTES = 10  # releases shown with their full notes; older ones are only listed

_HEADING_RE = re.compile(r"^(#{1,6})(?=\s)")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)


@dataclass(frozen=True, slots=True)
class ReleaseRow:
    """One watched repository, or a detected one that is not watched yet."""

    repo: str
    name: str
    installed: str  # "" when unknown
    latest: str  # "" when there is none, or not checked yet
    published: str  # date of the latest release
    status: RowStatus
    status_text: str
    source: str  # where the installed version comes from, "" when unknown
    new_count: int = 0
    release: ReleaseStatus | None = None  # None for detected rows
    editable: bool = False  # the user records the installed version

    @property
    def key(self) -> str:
        return self.repo.lower()

    @property
    def watched(self) -> bool:
        return self.release is not None

    @property
    def url(self) -> str:
        return f"https://github.com/{self.repo}/releases"

    @classmethod
    def from_status(cls, s: ReleaseStatus) -> ReleaseRow:
        status: RowStatus
        if s.new:
            count = f"{len(s.new)}{'+' if s.truncated else ''}"
            status, text = "new", f"{count} new"
        elif s.latest is None:
            status, text = "empty", "No releases" if s.checked else "Not checked"
        elif s.installed is None:
            status, text = "unknown", "Unknown"
        else:
            status, text = "ok", "Up to date"
        if s.live:
            source = s.watch.manager or str(s.watch.path)
        else:
            source = "entered by you" if s.installed else ""
        return cls(
            s.watch.repo,
            s.watch.name,
            s.installed or "",
            s.latest.tag if s.latest else "",
            day(s.latest) if s.latest else "",
            status,
            text,
            source,
            len(s.new),
            s,
            editable=not s.live,
        )

    @classmethod
    def from_candidate(cls, c: ReleaseCandidate) -> ReleaseRow:
        return cls(c.repo, c.name, c.version, "", "", "detected", "Detected", c.evidence)

    def as_dict(self, *, notes: bool = False) -> dict[str, object]:
        out: dict[str, object] = {
            "repo": self.repo,
            "name": self.name,
            "installed": self.installed or None,
            "latest": self.latest or None,
            "status": self.status,
            "source": self.source or None,
        }
        if self.release is not None:
            out["prereleases"] = self.release.watch.prereleases
            out["checked"] = self.release.checked
            out["new"] = [_release_dict(r, notes=notes) for r in self.release.new]
        return out


def _release_dict(release: Release, *, notes: bool) -> dict[str, object]:
    data: dict[str, object] = asdict(release)
    if not notes:
        del data["body"]
    return data


def release_rows(
    report: ReleaseReport, detected: DetectionReport | None = None
) -> list[ReleaseRow]:
    """Watched repositories with new releases first, the rest, then detected ones."""
    rows = [ReleaseRow.from_status(s) for s in report.statuses]
    rows.sort(key=lambda r: r.status != "new")
    if detected is not None:
        rows.extend(ReleaseRow.from_candidate(c) for c in detected.candidates)
    return rows


def day(release: Release) -> str:
    return release.published[:10]


def overview_title(s: ReleaseStatus) -> str:
    """E.g. "3 new releases since 1.2.0"."""
    if s.new:
        count = f"{len(s.new)}{'+' if s.truncated else ''}"
        since = s.installed or "you started watching"
        return f"{count} new release{'s' if len(s.new) != 1 else ''} since {since}"
    if s.latest is None:
        return "No releases found" if s.checked else "Not checked yet"
    if s.installed is None:
        return f"Latest release: {s.latest.tag}"
    return f"Up to date with {s.latest.tag}"


def changelog_markdown(s: ReleaseStatus, *, limit: int = MAX_NOTES) -> str:
    """The notes of every new release, newest first, or of the latest one if none is new."""
    shown: Sequence[Release] = s.new or s.releases[:1]
    parts = [_notes(r) for r in shown[:limit]]
    rest = shown[limit:]
    if rest:
        older = "\n".join(f"- {r.tag} ({day(r)})" for r in rest)
        parts.append(f"## Older new releases\n\n{older}")
    return "\n\n".join(parts)


def _notes(release: Release) -> str:
    title = release.tag
    if release.name.lower().removeprefix("v") != release.tag.lower().removeprefix("v"):
        title += f": {release.name}"
    if release.prerelease:
        title += " (pre-release)"
    heading = f"## {title}\n\n*{day(release)}*" if release.published else f"## {title}"
    return f"{heading}\n\n{_tidy(release.body) or '*No release notes.*'}"


def _tidy(body: str) -> str:
    """Drop HTML comments, nest headings under the release title and close open code fences."""
    lines: list[str] = []
    fence: str | None = None
    for line in _COMMENT_RE.sub("", body).splitlines():
        marker = _FENCE_RE.match(line)
        if marker is not None:
            if fence is None:
                fence = marker.group(1)
            elif marker.group(1) == fence:
                fence = None
        elif fence is None:
            line = _HEADING_RE.sub(lambda m: "#" * min(len(m.group(1)) + 2, 6), line)
        lines.append(line)
    if fence is not None:
        lines.append(fence)
    return "\n".join(lines).strip()


def is_web_url(url: str) -> bool:
    """Changelogs are untrusted: only http(s) links may be opened from them."""
    return url.lower().startswith(("https://", "http://"))
