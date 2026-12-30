"""Rows, changelog and update texts for the GitHub release list. Pure data."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from typing import Literal

from overpkg.core.models import (
    Release,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    ReleaseUpdateResult,
    WatchedRepo,
)

type RowStatus = Literal["new", "ok", "unknown", "empty", "ignored"]

MAX_NOTES = 10  # releases shown with their full notes; older ones are only listed

_HEADING_RE = re.compile(r"^(#{1,6})(?=\s)")
_FENCE_RE = re.compile(r"^\s{0,3}(```|~~~)")
_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
# Layout tags GitHub renders; the frontends show no HTML, so they would appear as text.
_TAG_RE = re.compile(
    r"</?(?:img|picture|source|video|br|p|div|center|details|summary)\b[^<>]*>", re.IGNORECASE
)


@dataclass(frozen=True, slots=True)
class ReleaseRow:
    """One repository on the release list, or one the user ignores."""

    repo: str
    name: str
    installed: str  # "" when unknown
    latest: str  # "" when there is none, or not checked yet
    published: str  # date of the latest release
    status: RowStatus
    status_text: str
    source: str  # where the installed version comes from, "" when unknown
    new_count: int = 0
    release: ReleaseStatus | None = None  # None for ignored rows
    editable: bool = False  # overpkg cannot read the version, so the user may enter it
    detected: bool = False  # taking it off the list means ignoring it

    @property
    def key(self) -> str:
        return self.repo.lower()

    @property
    def ignored(self) -> bool:
        return self.release is None

    @property
    def update(self) -> ReleaseUpdate | None:
        return self.release.update if self.release is not None else None

    @property
    def blocked(self) -> str:
        """Why a newer release cannot be installed from here, "" when it can."""
        return self.release.blocked if self.release is not None else ""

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
            source = "last recorded" if s.installed else ""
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
            detected=s.watch.linked,
        )

    @classmethod
    def from_ignored(cls, w: WatchedRepo) -> ReleaseRow:
        source = w.manager or (str(w.path) if w.path else "")
        return cls(w.repo, w.name, w.version or "", "", "", "ignored", "Ignored", source)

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
            out["update"] = update_dict(self.update) if self.update is not None else None
            out["blocked"] = self.blocked or None
        return out


def _release_dict(release: Release, *, notes: bool) -> dict[str, object]:
    data: dict[str, object] = asdict(release)
    del data["assets"]
    if not notes:
        del data["body"]
    return data


def release_rows(report: ReleaseReport, *, ignored: bool = False) -> list[ReleaseRow]:
    """Repositories with new releases first, then the rest, then (if asked) ignored ones."""
    rows = [ReleaseRow.from_status(s) for s in report.statuses]
    rows.sort(key=lambda r: r.status != "new")
    if ignored:
        rows.extend(ReleaseRow.from_ignored(w) for w in report.ignored)
    return rows


# --- updates -----------------------------------------------------------------------------


def available_updates(rows: Sequence[ReleaseRow]) -> list[ReleaseUpdate]:
    """What "update all" installs: only copies known to be older than the latest release."""
    return [r.update for r in rows if r.status == "new" and r.update is not None]


def update_dict(update: ReleaseUpdate) -> dict[str, object]:
    return {
        "repo": update.repo,
        "name": update.name,
        "current": update.current,
        "version": update.tag,
        "actions": list(update.actions),
        "warnings": list(update.warnings),
        "needs_root": update.needs_root,
    }


def update_title(updates: Sequence[ReleaseUpdate]) -> str:
    if len(updates) == 1:
        return f"Update {updates[0].name} to {updates[0].tag}"
    return f"Update {len(updates)} programs"


def update_text(updates: Sequence[ReleaseUpdate]) -> str:
    """What the updates will do, shown before asking for confirmation."""
    parts: list[str] = []
    for u in updates:
        lines = [f"{u.name}: {u.current or 'unknown version'} -> {u.tag}  ({u.repo})"]
        lines += [f"  - {action}" for action in u.actions]
        lines += [f"  ! {warning}" for warning in u.warnings]
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def update_summary(results: Sequence[ReleaseUpdateResult]) -> str:
    """E.g. "Updated gh to v2.82.0" or "Updated 2 of 3 programs; fzf: <error>"."""
    failed = [r for r in results if not r.ok]
    if len(results) == 1 and failed:
        return f"Could not update {failed[0].update.name}: {failed[0].error}"
    if len(results) == 1:
        return f"Updated {results[0].update.name} to {results[0].update.tag}"
    if not failed:
        return f"Updated {len(results)} programs"
    errors = "; ".join(f"{r.update.name}: {r.error}" for r in failed)
    return f"Updated {len(results) - len(failed)} of {len(results)} programs; {errors}"


# --- changelog ---------------------------------------------------------------------------


def day(release: Release) -> str:
    return release.published[:10]


def overview_title(s: ReleaseStatus) -> str:
    """E.g. "3 new releases since 1.2.0"."""
    if s.new:
        count = f"{len(s.new)}{'+' if s.truncated else ''}"
        since = s.installed or "it was added"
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
    """Drop HTML comments and layout tags, nest headings and close open code fences."""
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
            line = _TAG_RE.sub("", line)
        lines.append(line)
    if fence is not None:
        lines.append(fence)
    return "\n".join(lines).strip()


def is_web_url(url: str) -> bool:
    """Changelogs are untrusted: only http(s) links may be opened from them."""
    return url.lower().startswith(("https://", "http://"))
