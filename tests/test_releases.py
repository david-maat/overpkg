"""The watch list through `Service`, with GitHub replaced by a dict."""

from __future__ import annotations

from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from overpkg.core import detect, github, releases, store
from overpkg.core.http import HttpError
from overpkg.core.models import (
    AdapterFailure,
    DetectionReport,
    Installed,
    Inventory,
    Release,
    ReleaseCandidate,
    Scope,
)
from overpkg.core.service import Service
from tests.fakes import RecordingRunner, release


class FakeGitHub:
    def __init__(self) -> None:
        self.repos: dict[str, list[Release]] = {}
        self.fetched: list[str] = []
        self.error: Exception | None = None

    async def fetch(self, repo: str) -> list[Release]:
        self.fetched.append(repo)
        if self.error is not None:
            raise self.error
        repo = repo.lower()  # like GitHub
        if repo not in self.repos:
            raise HttpError(f"{repo}: repository not found (or private)", status=404)
        return self.repos[repo]


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub()
    fake.repos["o/tool"] = [release("v1.2.0"), release("v1.1.0"), release("v1.0.0")]
    monkeypatch.setattr(github, "fetch_releases", fake.fetch)
    return fake


@pytest.fixture
def detected(monkeypatch: pytest.MonkeyPatch) -> list[ReleaseCandidate]:
    found: list[ReleaseCandidate] = []

    async def fake(*_args: object) -> DetectionReport:
        return DetectionReport(tuple(found))

    monkeypatch.setattr(detect, "detect", fake)
    return found


@pytest.fixture
def svc(tmp_path: Path, gh: FakeGitHub, detected: list[ReleaseCandidate]) -> Service:
    return Service([], RecordingRunner(), store_path=tmp_path / "db.sqlite3")


def inventory(version: str) -> Inventory:
    return Inventory((Installed("apt", "tool", version, Scope.SYSTEM),))


DEB = ReleaseCandidate("o/tool", "tool", "1.0.0", "a .deb", "apt", "tool")


async def test_watch_with_explicit_version(svc: Service) -> None:
    status = await svc.watch_release("https://github.com/o/tool", version="1.0.0")
    assert (status.watch.repo, status.installed, status.live) == ("o/tool", "1.0.0", False)
    assert [r.tag for r in status.new] == ["v1.2.0", "v1.1.0"]
    report = await svc.releases()
    assert [s.new for s in report.statuses] == [status.new]


async def test_watch_unknown_version_counts_only_later_releases(
    svc: Service, gh: FakeGitHub
) -> None:
    status = await svc.watch_release("o/tool")
    assert status.installed is None and status.new == ()
    assert status.latest is not None and status.latest.tag == "v1.2.0"
    gh.repos["o/tool"].insert(0, release("v1.3.0"))
    [status] = (await svc.releases(refresh=True)).statuses
    assert status.installed is None
    assert [r.tag for r in status.new] == ["v1.3.0"]


async def test_linked_package_follows_the_inventory(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    status = await svc.watch_release("O/Tool", inventory=inventory("1.0.0-1"))
    assert (status.installed, status.live, len(status.new)) == ("1.0.0-1", True, 2)
    [status] = (await svc.releases(inventory("1.2.0-1"))).statuses
    assert (status.installed, status.new) == ("1.2.0-1", ())
    # The package was removed: fall back to the last recorded version.
    [status] = (await svc.releases(Inventory(()))).statuses
    assert (status.installed, status.live) == ("1.0.0", False)


async def test_linked_file_follows_the_file(
    svc: Service,
    detected: list[ReleaseCandidate],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from overpkg.core import binaryinfo

    version = "1.0.0"
    monkeypatch.setattr(
        binaryinfo, "inspect", lambda _p: binaryinfo.Origin("o/tool", version, "Go")
    )
    detected.append(ReleaseCandidate("o/tool", "tool", version, "Go", path=Path("/x/tool")))
    assert len((await svc.watch_release("o/tool")).new) == 2
    version = "1.2.0"
    [status] = (await svc.releases()).statuses
    assert (status.installed, status.live, status.new) == ("1.2.0", True, ())


async def test_explicit_version_is_not_overruled_by_detection(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    status = await svc.watch_release("o/tool", version="1.1.0", inventory=inventory("1.0.0"))
    assert (status.installed, status.live) == ("1.1.0", False)


async def test_rewatching_keeps_what_is_known(svc: Service, gh: FakeGitHub) -> None:
    await svc.watch_release("o/tool", version="1.1.0")
    gh.repos["o/tool"].insert(
        0, Release("v2.0-rc1", "", "", "2026-12-02T00:00:00Z", True, "https://github.com")
    )
    status = await svc.watch_release("o/tool", prereleases=True)
    assert status.installed == "1.1.0"
    assert status.watch.seen == "v1.2.0"
    assert [r.tag for r in status.new] == ["v2.0-rc1", "v1.2.0"]
    assert len((await svc.releases()).statuses) == 1


@pytest.mark.parametrize("repo", ["nope", "o/missing"])
async def test_watch_rejects_unknown_repositories(svc: Service, repo: str) -> None:
    with pytest.raises(ValueError, match=r"not a GitHub repository|not found"):
        await svc.watch_release(repo)
    assert (await svc.releases()).statuses == ()


async def test_set_version(svc: Service) -> None:
    await svc.watch_release("o/tool")
    assert len((await svc.set_release_version("tool", "1.1.0")).new) == 1
    status = await svc.set_release_version("o/tool")
    assert (status.installed, status.new) == ("v1.2.0", ())
    with pytest.raises(ValueError, match="1 to 100"):
        await svc.set_release_version("o/tool", " ")
    with pytest.raises(ValueError, match="not watched"):
        await svc.set_release_version("o/other", "1")


async def test_set_version_refused_for_linked_packages(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    await svc.watch_release("o/tool", inventory=inventory("1.0.0"))
    with pytest.raises(ValueError, match="read from apt"):
        await svc.set_release_version("o/tool", "1.2.0", inventory("1.0.0"))


async def test_unwatch(svc: Service) -> None:
    await svc.watch_release("o/tool")
    svc.unwatch_release("O/TOOL")
    assert (await svc.releases()).statuses == ()
    with pytest.raises(ValueError, match="not watched"):
        svc.unwatch_release("o/tool")


async def test_detection_hides_watched(svc: Service, detected: list[ReleaseCandidate]) -> None:
    other = ReleaseCandidate("o/other", "other", "", "")
    detected.extend([DEB, other])
    await svc.watch_release("o/tool")
    assert (await svc.detect_releases()).candidates == (other,)


async def test_cache_and_refresh(svc: Service, gh: FakeGitHub) -> None:
    await svc.watch_release("o/tool")
    await svc.releases()
    assert len(gh.fetched) == 1
    await svc.releases(refresh=True)
    assert len(gh.fetched) == 2
    with closing(store.connect(svc.store_path)) as conn:
        old = datetime.now(UTC) - releases.CACHE_TTL - timedelta(seconds=1)
        store.release_cache_put(conn, "o/tool", [release("v1.0.0")], old)
    [status] = (await svc.releases()).statuses
    assert len(gh.fetched) == 3
    assert status.latest is not None and status.latest.tag == "v1.2.0"


async def test_failed_check_keeps_the_last_result(svc: Service, gh: FakeGitHub) -> None:
    await svc.watch_release("o/tool", version="1.0.0")
    gh.error = HttpError("o/tool: offline")
    report = await svc.releases(refresh=True)
    assert report.failures == (AdapterFailure("github", "o/tool: offline"),)
    assert len(report.statuses[0].new) == 2


async def test_truncated_when_every_fetched_release_is_new(svc: Service, gh: FakeGitHub) -> None:
    gh.repos["o/many"] = [release(f"v1.{i}") for i in range(github.PAGE_SIZE, 0, -1)]
    assert (await svc.watch_release("o/many", version="0.1")).truncated
    assert not (await svc.watch_release("o/many", version="1.1")).truncated


async def test_repository_without_releases(svc: Service, gh: FakeGitHub) -> None:
    gh.repos["o/empty"] = []
    status = await svc.watch_release("o/empty")
    assert status.latest is None and status.new == ()
    with pytest.raises(ValueError, match="no releases"):
        await svc.set_release_version("o/empty")
    # The first release ever published is new.
    gh.repos["o/empty"] = [release("v0.1")]
    [status] = (await svc.releases(refresh=True)).statuses
    assert [r.tag for r in status.new] == ["v0.1"]


def test_unreadable_cache_is_ignored(tmp_path: Path) -> None:
    with closing(store.connect(tmp_path / "db")) as conn:
        conn.execute("INSERT INTO release_cache VALUES ('o/r', '2026-01-01', '[{\"x\": 1}]')")
        assert store.release_cache_get(conn, "o/r") is None


def test_upgrade_from_schema_v5_keeps_the_journal(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with closing(store.connect(path)) as conn:
        entry = store.journal_add(
            conn,
            tool="fd",
            from_manager="apt",
            from_name="fd",
            from_version="1",
            to_manager="cargo",
            to_name="fd",
        )
        conn.execute("DROP TABLE watched_repos")
        conn.execute("DROP TABLE release_cache")
        conn.execute("PRAGMA user_version=5")
        conn.commit()
    with closing(store.connect(path)) as conn:
        assert store.watch_list(conn) == []
        assert store.journal_get(conn, entry).tool == "fd"
