"""The GitHub release list: what is on it, and how it compares with published releases.

Installed software that detection finds is on the list by itself; other repositories can be
added by hand. Called through `overpkg.core.service.Service`. Fetched releases are cached so
that every refresh of a frontend does not spend GitHub's limit of 60 anonymous requests an hour.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from overpkg.core import binaryinfo, github, release_update, store
from overpkg.core.http import HttpError
from overpkg.core.models import (
    AdapterFailure,
    DetectionReport,
    Installed,
    Release,
    ReleaseCandidate,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    WatchedRepo,
)
from overpkg.core.release_update import CannotUpdate

CACHE_TTL = timedelta(hours=1)
_MAX_CONCURRENCY = 8
_MAX_FAILURES = 3  # reported one by one; more are usually one problem (offline, rate limit)


def parse_repo(text: str) -> str:
    repo = github.parse_repo(text)
    if repo is None:
        raise ValueError(f"not a GitHub repository: {text!r} (expected owner/name or a URL)")
    return repo


def watched(store_path: Path | None) -> list[WatchedRepo]:
    """What is on the list, without what the user ignores."""
    return [w for w in _entries(store_path) if not w.ignored]


def ignored(store_path: Path | None) -> list[WatchedRepo]:
    return [w for w in _entries(store_path) if w.ignored]


def _entries(store_path: Path | None) -> list[WatchedRepo]:
    with closing(store.connect(store_path)) as conn:
        return store.watch_list(conn)


def _put(entry: WatchedRepo, store_path: Path | None) -> None:
    with closing(store.connect(store_path)) as conn:
        store.watch_put(conn, entry)


def matches(watch: WatchedRepo, text: str) -> bool:
    """True when `text` names this entry: its repository, a URL of it, or its short name."""
    names = {watch.repo.lower(), watch.repo.rpartition("/")[2].lower(), watch.name.lower()}
    return (github.parse_repo(text) or text).lower() in names


def _find(store_path: Path | None, repo: str) -> WatchedRepo:
    for watch in watched(store_path):
        if matches(watch, repo):
            return watch
    raise ValueError(f"{repo} is not on the release list")


def sync(
    report: DetectionReport, failures: Sequence[AdapterFailure], store_path: Path | None
) -> None:
    """Bring the list in line with what is installed.

    Adds what was found and no package manager keeps up to date, points entries at their
    installed copy, and drops entries that detection added once their software is gone or
    managed. `failures` are those of the inventory: a package of a manager that could not be
    read is not gone.
    """
    found = {c.repo.lower(): c for c in report.candidates}
    unread = unread_managers(report, failures)
    with closing(store.connect(store_path)) as conn:
        for entry in store.watch_list(conn):
            candidate = found.pop(entry.repo.lower(), None)
            if entry.manager in unread:
                continue
            if candidate is not None and (entry.ignored or not (candidate.managed and entry.auto)):
                # A lookalike at the same path cannot renew the previous file's provenance.
                if candidate.file_id is not None and candidate.path == entry.path:
                    continue
                linked = _link(entry, candidate)
                if linked != entry:
                    store.watch_put(conn, linked)
            elif not entry.ignored:
                if entry.auto:
                    store.watch_remove(conn, entry.repo)
                elif entry.manager is not None:
                    store.watch_put(conn, replace(entry, manager=None, package=None))
                # Keep the old path as a record so a later filename match cannot relink it.

        for candidate in found.values():
            if candidate.managed:
                continue
            entry = WatchedRepo(candidate.repo, candidate.name, auto=True)
            store.watch_put(conn, _link(entry, candidate))


def unread_managers(report: DetectionReport, failures: Sequence[AdapterFailure]) -> set[str]:
    unread = {f.manager for f in failures}
    if report.failures:
        unread.add("apt")  # the only part of detection that can fail
    return unread


def _link(entry: WatchedRepo, candidate: ReleaseCandidate) -> WatchedRepo:
    """`entry` reading its version from `candidate`, the installed copy."""
    link = (candidate.manager, candidate.package, candidate.path)
    # A recorded version belongs to the copy it was recorded for.
    same = not entry.linked or (
        link == (entry.manager, entry.package, entry.path) and entry.file_id == candidate.file_id
    )
    return replace(
        entry,
        name=candidate.name,
        version=candidate.version or (entry.version if same else None),
        manager=candidate.manager,
        package=candidate.package,
        path=candidate.path,
        file_id=candidate.file_id,
    )


# --- checking ----------------------------------------------------------------------------


async def check(
    packages: Sequence[Installed],
    store_path: Path | None,
    detection: DetectionReport,
    unread: set[str],
    *,
    refresh: bool = False,
) -> ReleaseReport:
    """Compare every repository on the list with its releases. `refresh` skips the cache.

    A repository that cannot be fetched is reported as a failure and keeps the status from
    the last successful fetch, if there was one. Detected software whose repository has no
    releases is left out: there is nothing to follow.
    """
    limit = asyncio.Semaphore(_MAX_CONCURRENCY)
    candidates = {c.repo.lower(): c for c in detection.candidates}

    async def one(watch: WatchedRepo) -> tuple[ReleaseStatus | None, AdapterFailure | None]:
        async with limit:
            checked, releases, failure = await _releases(
                watch.repo, store_path, refresh, missing_ok=watch.auto
            )
            if watch.auto and not releases:
                return None, failure
            if watch.auto and watch.seen is None:  # first seen now: what exists is not new
                watch = replace(watch, seen=_newest_tag(watch, releases))
                _put(watch, store_path)
            status = await asyncio.to_thread(
                _status,
                watch,
                packages,
                releases,
                checked,
                candidates.get(watch.repo.lower()),
                unread,
            )
            return status, failure

    results = await asyncio.gather(*(one(w) for w in watched(store_path)))
    return ReleaseReport(
        tuple(status for status, _ in results if status is not None),
        _summarize([failure for _, failure in results if failure is not None]),
        tuple(ignored(store_path)),
    )


def _summarize(failures: list[AdapterFailure]) -> tuple[AdapterFailure, ...]:
    if len(failures) <= _MAX_FAILURES:
        return tuple(failures)
    text = f"{len(failures)} repositories could not be checked, first {failures[0].error}"
    return (AdapterFailure("github", text),)


def _newest_tag(watch: WatchedRepo, releases: list[Release]) -> str | None:
    pool = github.comparable(watch.repo, releases, None, prereleases=watch.prereleases)
    return pool[0].tag if pool else None


async def _releases(
    repo: str, store_path: Path | None, refresh: bool, *, missing_ok: bool = False
) -> tuple[datetime | None, list[Release], AdapterFailure | None]:
    now = datetime.now(UTC)
    with closing(store.connect(store_path)) as conn:
        cached = store.release_cache_get(conn, repo)
    if cached is not None and not refresh and timedelta(0) <= now - cached[0] < CACHE_TTL:
        return cached[0], cached[1], None
    try:
        releases = await github.fetch_releases(repo)
    except Exception as exc:
        if not (missing_ok and isinstance(exc, HttpError) and exc.status == 404):
            failure = AdapterFailure("github", str(exc) or type(exc).__name__)
            return (cached[0], cached[1], failure) if cached is not None else (None, [], failure)
        releases = []
    with closing(store.connect(store_path)) as conn:
        store.release_cache_put(conn, repo, releases, now)
    return now, releases, None


def _live_version(watch: WatchedRepo, packages: Sequence[Installed]) -> str | None:
    """The version the watched package or file has right now, or None."""
    if watch.manager is not None:
        pkg = release_update.linked_package(watch, packages)
        return (pkg.version or None) if pkg is not None else None
    if watch.path is not None:
        origin = binaryinfo.inspect(watch.path)
        if origin is not None and origin.repo.lower() == watch.repo.lower():
            return origin.version or None
    return None


def _link_problem(watch: WatchedRepo, candidate: ReleaseCandidate | None, unread: set[str]) -> str:
    if watch.manager in unread:
        return f"could not verify the {watch.manager} installation"
    if watch.linked and (
        candidate is None
        or (watch.manager, watch.package, watch.path, watch.file_id)
        != (candidate.manager, candidate.package, candidate.path, candidate.file_id)
    ):
        return "could not verify the original installation"
    return ""


def _status(
    watch: WatchedRepo,
    packages: Sequence[Installed],
    releases: list[Release],
    checked: datetime | None,
    candidate: ReleaseCandidate | None,
    unread: set[str],
) -> ReleaseStatus:
    """The comparison, plus how to update when there is something to update to."""
    blocked = _link_problem(watch, candidate, unread)
    status = _compare(watch, None if blocked else _live_version(watch, packages), releases, checked)
    if status.latest is None or not (status.new or status.installed is None):
        return status
    if blocked:
        return replace(status, blocked=blocked)
    try:
        update = release_update.plan(watch, status.installed, status.latest, packages)
    except CannotUpdate as exc:
        return replace(status, blocked=str(exc))
    return replace(status, update=update)


def _compare(
    watch: WatchedRepo, live: str | None, releases: list[Release], checked: datetime | None
) -> ReleaseStatus:
    installed = live or watch.version
    base = installed or watch.seen
    pool = github.comparable(watch.repo, releases, base, prereleases=watch.prereleases)
    # No starting point means nothing was released when the watch was added.
    new = github.newer_than(pool, base) if base is not None else pool
    return ReleaseStatus(
        watch,
        installed,
        tuple(pool),
        tuple(new),
        checked=None if checked is None else checked.isoformat(timespec="seconds"),
        live=live is not None,
        truncated=len(releases) >= github.PAGE_SIZE and bool(new) and len(new) == len(pool),
    )


# --- editing the list ----------------------------------------------------------------------


async def watch(
    repo: str,
    candidate: ReleaseCandidate | None,
    packages: Sequence[Installed],
    store_path: Path | None,
    unread: set[str],
    *,
    version: str | None = None,
    prereleases: bool = False,
) -> ReleaseStatus:
    """Add `repo` (or update its entry) after checking that GitHub knows it.

    `candidate` is the installed copy found by detection. Its version wins over `version`,
    which is for copies that do not tell. With neither, the newest release becomes the
    starting point and only releases after it count as new. An ignored entry comes back.
    """
    repo = parse_repo(repo)
    checked, releases, failure = await _releases(repo, store_path, refresh=True)
    if failure is not None:
        raise ValueError(failure.error)
    entry = WatchedRepo(repo, repo.rpartition("/")[2], prereleases=prereleases)
    previous = next((w for w in _entries(store_path) if w.repo.lower() == repo.lower()), None)
    if previous is not None:  # changing an entry must not forget what is known about it
        entry = replace(previous, prereleases=prereleases, ignored=False)
    if candidate is not None:
        entry = _link(entry, candidate)
    if version is not None:
        recorded = _checked_version(version)
        if candidate is None or not candidate.version:
            entry = replace(entry, version=recorded)
    entry = replace(entry, auto=False)
    if entry.seen is None:
        entry = replace(entry, seen=_newest_tag(entry, releases))
    _put(entry, store_path)
    return await asyncio.to_thread(_status, entry, packages, releases, checked, candidate, unread)


def unwatch(repo: str, store_path: Path | None) -> None:
    """Take a repository off the list. One that detection finds is ignored from now on, since
    it would come back at the next check otherwise."""
    entry = _find(store_path, repo)
    if entry.linked:
        _put(replace(entry, ignored=True), store_path)
        return
    with closing(store.connect(store_path)) as conn:
        store.watch_remove(conn, entry.repo)


def updated(update: ReleaseUpdate, store_path: Path | None) -> None:
    """Record what `update` installed."""
    entry = _find(store_path, update.repo)
    file_id = entry.file_id
    if update.target is not None and file_id is not None:
        file_id = binaryinfo.file_identity(update.target.lstat())
    _put(
        replace(entry, version=update.tag, path=update.target or entry.path, file_id=file_id),
        store_path,
    )


async def set_version(
    repo: str,
    version: str | None,
    packages: Sequence[Installed],
    store_path: Path | None,
    detection: DetectionReport,
    unread: set[str],
) -> ReleaseStatus:
    """Record which version is installed now; None means the newest release."""
    entry = _find(store_path, repo)
    candidate = next(
        (c for c in detection.candidates if c.repo.lower() == entry.repo.lower()), None
    )
    live = None
    if not _link_problem(entry, candidate, unread):
        live = await asyncio.to_thread(_live_version, entry, packages)
    if live is not None:
        source = entry.manager or str(entry.path)
        raise ValueError(f"{entry.repo}: the installed version ({live}) is read from {source}")
    checked, releases, failure = await _releases(entry.repo, store_path, refresh=False)
    if version is None:
        latest = _compare(entry, None, releases, checked).latest
        if latest is None:
            raise ValueError(failure.error if failure else f"{entry.repo}: no releases found")
        version = latest.tag
    entry = replace(entry, version=_checked_version(version))
    _put(entry, store_path)
    return await asyncio.to_thread(_status, entry, packages, releases, checked, candidate, unread)


def _checked_version(version: str) -> str:
    version = " ".join(github.clean(version).split())
    if not version or len(version) > 100:
        raise ValueError("the version must be 1 to 100 characters long")
    return version
