"""The GitHub release watch list: detect, add, and compare with published releases.

Called through `overpkg.core.service.Service`. Fetched releases are cached so that every
refresh of a frontend does not spend GitHub's limit of 60 anonymous requests an hour.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from overpkg.core import binaryinfo, github, store
from overpkg.core.models import (
    AdapterFailure,
    DetectionReport,
    Installed,
    Release,
    ReleaseCandidate,
    ReleaseReport,
    ReleaseStatus,
    WatchedRepo,
)

CACHE_TTL = timedelta(hours=1)
_MAX_CONCURRENCY = 8


def parse_repo(text: str) -> str:
    repo = github.parse_repo(text)
    if repo is None:
        raise ValueError(f"not a GitHub repository: {text!r} (expected owner/name or a URL)")
    return repo


def watched(store_path: Path | None) -> list[WatchedRepo]:
    with closing(store.connect(store_path)) as conn:
        return store.watch_list(conn)


def matches(watch: WatchedRepo, text: str) -> bool:
    """True when `text` names this entry: its repository, a URL of it, or its short name."""
    names = {watch.repo.lower(), watch.repo.rpartition("/")[2].lower(), watch.name.lower()}
    return (github.parse_repo(text) or text).lower() in names


def _find(store_path: Path | None, repo: str) -> WatchedRepo:
    for watch in watched(store_path):
        if matches(watch, repo):
            return watch
    raise ValueError(f"{repo} is not watched")


def unwatched(report: DetectionReport, store_path: Path | None) -> DetectionReport:
    """`report` without the repositories that are already on the watch list."""
    known = {w.repo.lower() for w in watched(store_path)}
    return replace(
        report, candidates=tuple(c for c in report.candidates if c.repo.lower() not in known)
    )


# --- checking ----------------------------------------------------------------------------


async def check(
    packages: Sequence[Installed], store_path: Path | None, *, refresh: bool = False
) -> ReleaseReport:
    """Compare every watched repository with its releases. `refresh` skips the cache.

    A repository that cannot be fetched is reported as a failure and keeps the status from
    the last successful fetch, if there was one.
    """
    limit = asyncio.Semaphore(_MAX_CONCURRENCY)

    async def one(watch: WatchedRepo) -> tuple[ReleaseStatus, AdapterFailure | None]:
        async with limit:
            checked, releases, failure = await _releases(watch.repo, store_path, refresh)
            live = await asyncio.to_thread(_live_version, watch, packages)
        return _compare(watch, live, releases, checked), failure

    results = await asyncio.gather(*(one(w) for w in watched(store_path)))
    return ReleaseReport(
        tuple(status for status, _ in results),
        tuple(failure for _, failure in results if failure is not None),
    )


async def _releases(
    repo: str, store_path: Path | None, refresh: bool
) -> tuple[datetime | None, list[Release], AdapterFailure | None]:
    now = datetime.now(UTC)
    with closing(store.connect(store_path)) as conn:
        cached = store.release_cache_get(conn, repo)
    if cached is not None and not refresh and timedelta(0) <= now - cached[0] < CACHE_TTL:
        return cached[0], cached[1], None
    try:
        releases = await github.fetch_releases(repo)
    except Exception as exc:
        failure = AdapterFailure("github", str(exc) or type(exc).__name__)
        return (cached[0], cached[1], failure) if cached is not None else (None, [], failure)
    with closing(store.connect(store_path)) as conn:
        store.release_cache_put(conn, repo, releases, now)
    return now, releases, None


def _live_version(watch: WatchedRepo, packages: Sequence[Installed]) -> str | None:
    """The version the watched package or file has right now, or None."""
    if watch.manager is not None:
        for pkg in packages:
            if pkg.manager == watch.manager and pkg.name == watch.package:
                return pkg.version or None
    elif watch.path is not None:
        origin = binaryinfo.inspect(watch.path)
        if origin is not None and origin.repo.lower() == watch.repo.lower():
            return origin.version or None
    return None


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
    *,
    version: str | None = None,
    prereleases: bool = False,
) -> ReleaseStatus:
    """Add `repo` (or update its entry) after checking that GitHub knows it.

    An explicit `version` is recorded as is; otherwise the version comes from `candidate`,
    the installed copy found by detection. With neither, the newest release becomes the
    starting point and only releases after it count as new.
    """
    repo = parse_repo(repo)
    checked, releases, failure = await _releases(repo, store_path, refresh=True)
    if failure is not None:
        raise ValueError(failure.error)
    entry = WatchedRepo(repo, repo.rpartition("/")[2], prereleases=prereleases)
    if candidate is not None:
        entry = replace(entry, name=candidate.name, version=candidate.version or None)
        if version is None:  # an explicit version must not be overruled by the live one
            entry = replace(
                entry,
                manager=candidate.manager,
                package=candidate.package,
                path=candidate.path,
            )
    if version is not None:
        entry = replace(entry, version=_checked_version(version))
    previous = next((w for w in watched(store_path) if w.repo.lower() == repo.lower()), None)
    if previous is not None:  # changing an entry must not forget what is known about it
        entry = replace(entry, version=entry.version or previous.version, seen=previous.seen)
    if entry.seen is None:
        pool = github.comparable(repo, releases, None, prereleases=prereleases)
        entry = replace(entry, seen=pool[0].tag if pool else None)
    with closing(store.connect(store_path)) as conn:
        store.watch_put(conn, entry)
    return _compare(entry, _live_version(entry, packages), releases, checked)


def unwatch(repo: str, store_path: Path | None) -> None:
    entry = _find(store_path, repo)
    with closing(store.connect(store_path)) as conn:
        store.watch_remove(conn, entry.repo)


async def set_version(
    repo: str, version: str | None, packages: Sequence[Installed], store_path: Path | None
) -> ReleaseStatus:
    """Record which version is installed now; None means the newest release."""
    entry = _find(store_path, repo)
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
    with closing(store.connect(store_path)) as conn:
        store.watch_put(conn, entry)
    return _compare(entry, None, releases, checked)


def _checked_version(version: str) -> str:
    version = " ".join(github.clean(version).split())
    if not version or len(version) > 100:
        raise ValueError("the version must be 1 to 100 characters long")
    return version
