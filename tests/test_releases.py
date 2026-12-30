"""The release list through `Service`, with GitHub replaced by a dict."""

from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import replace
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
    ReleaseAsset,
    ReleaseCandidate,
    Scope,
    WatchedRepo,
)
from overpkg.core.service import Service
from tests.fakes import FakeAdapter, RecordingRunner, release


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
MISSING = ReleaseCandidate("o/missing", "missing", "1", "")
UNKNOWN = ReleaseCandidate("o/unknown", "unknown", "", "", path=Path("/x/unknown"))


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
    detected.clear()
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


async def test_detected_software_is_on_the_list_by_itself(
    svc: Service, gh: FakeGitHub, detected: list[ReleaseCandidate]
) -> None:
    gh.repos["o/empty"] = []
    detected += [DEB, ReleaseCandidate("o/empty", "empty", "1", ""), MISSING, UNKNOWN]
    gh.repos["o/unknown"] = [release("v3"), release("v2")]
    report = await svc.releases(inventory("1.0.0"))
    # Repositories without releases or that are gone are left out, without complaints.
    assert [s.watch.repo for s in report.statuses] == ["o/tool", "o/unknown"]
    assert report.failures == ()
    tool, unknown = report.statuses
    assert (tool.installed, tool.live, len(tool.new)) == ("1.0.0", True, 2)
    # Nothing is new when the version is unknown, until a later release appears.
    assert (unknown.installed, unknown.new, unknown.watch.seen) == (None, (), "v3")
    gh.repos["o/unknown"].insert(0, release("v4"))
    report = await svc.releases(inventory("1.0.0"), refresh=True)
    assert [r.tag for r in report.statuses[1].new] == ["v4"]


async def test_detected_entries_leave_with_the_software(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    await svc.releases(inventory("1.0.0"))
    detected.clear()
    # apt could not be read: the package may still be there.
    failed = Inventory((), (AdapterFailure("apt", "locked"),))
    assert len((await svc.releases(failed)).statuses) == 1
    assert (await svc.releases(Inventory(()))).statuses == ()


async def test_managed_software_is_listed_only_when_added(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    await svc.releases(inventory("1.0.0"))
    detected[:] = [replace(DEB, managed=True)]
    assert (await svc.releases(inventory("1.0.0"))).statuses == ()  # apt took over
    assert (await svc.watch_release("o/tool", inventory=inventory("1.0.0"))).live
    assert len((await svc.releases(inventory("1.0.0"))).statuses) == 1


async def test_added_entry_is_linked_once_detected(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    await svc.watch_release("o/tool", version="1.1.0")
    detected.append(ReleaseCandidate("o/tool", "tool", "", "", path=Path("/x/tool")))
    [status] = (await svc.releases()).statuses
    assert (status.watch.path, status.installed) == (Path("/x/tool"), "1.1.0")
    # Another copy took over: the recorded version was not its version.
    detected[:] = [ReleaseCandidate("o/tool", "tool", "", "", path=Path("/y/tool"))]
    [status] = (await svc.releases()).statuses
    assert (status.watch.path, status.installed) == (Path("/y/tool"), None)
    detected.clear()
    assert len((await svc.releases()).statuses) == 1  # added by hand, so it stays


async def test_version_in_use_wins_over_older_ones(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(ReleaseCandidate("o/tool", "tool", "1.2.0", "", "mise", "ubi:o/tool"))
    old = Installed("mise", "ubi:o/tool", "1.0.0", Scope.USER, explicit=False)
    new = Installed("mise", "ubi:o/tool", "1.2.0", Scope.USER, (Path("/x/tool"),))
    [status] = (await svc.releases(Inventory((old, new)))).statuses
    assert (status.installed, status.new) == ("1.2.0", ())


async def test_ignored_until_added_again(svc: Service, detected: list[ReleaseCandidate]) -> None:
    detected.append(DEB)
    await svc.releases(inventory("1.0.0"))
    svc.unwatch_release("tool")
    report = await svc.releases(inventory("1.0.0"))
    assert report.statuses == () and [w.repo for w in report.ignored] == ["o/tool"]
    with pytest.raises(ValueError, match="not on the release list"):
        svc.unwatch_release("tool")
    assert (await svc.watch_release("o/tool", inventory=inventory("1.0.0"))).live
    report = await svc.releases(inventory("1.0.0"))
    assert len(report.statuses) == 1 and report.ignored == ()


async def test_readable_version_wins_over_an_entered_one(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    status = await svc.watch_release("o/tool", version="1.1.0", inventory=inventory("1.0.0"))
    assert (status.installed, status.live) == ("1.0.0", True)


async def test_many_failures_are_one_message(
    svc: Service, gh: FakeGitHub, detected: list[ReleaseCandidate]
) -> None:
    detected += [ReleaseCandidate(f"o/r{i}", f"r{i}", "1", "") for i in range(5)]
    gh.error = HttpError("offline")
    [failure] = (await svc.releases()).failures
    assert failure.error == "5 repositories could not be checked, first offline"


async def test_update_is_offered_or_explained(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    status = await svc.watch_release("o/tool", version="1.0.0")
    assert status.update is None and "did not find an installed copy" in status.blocked
    assert (await svc.set_release_version("o/tool")).blocked == ""
    detected.append(DEB)
    [status] = (await svc.releases(inventory("1.0.0"))).statuses
    assert "no .deb" in status.blocked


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
    with pytest.raises(ValueError, match="not on the release list"):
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
    with pytest.raises(ValueError, match="not on the release list"):
        svc.unwatch_release("o/tool")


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


def test_cache_keeps_assets(tmp_path: Path) -> None:
    asset = ReleaseAsset("a", "https://github.com/o/r/releases/download/v1/a", 1, "sha256:0")
    entry = replace(release("v1"), assets=(asset,))
    with closing(store.connect(tmp_path / "db")) as conn:
        store.release_cache_put(conn, "o/r", [entry], datetime.now(UTC))
        cached = store.release_cache_get(conn, "o/r")
    assert cached is not None and cached[1] == [entry]


def test_upgrade_from_schema_v7_lets_detection_clean_up(tmp_path: Path) -> None:
    path = tmp_path / "db"
    entries = [WatchedRepo("o/a", "a"), WatchedRepo("o/b", "b", manager="apt", package="b")]
    with closing(store.connect(path)) as conn:
        for entry in entries:
            store.watch_put(conn, entry)
        conn.execute("ALTER TABLE watched_repos DROP COLUMN file_id")
        conn.execute("PRAGMA user_version=7")
        conn.commit()
    with closing(store.connect(path)) as conn:
        assert [w.auto for w in store.watch_list(conn)] == [False, True]


def test_upgrade_from_schema_v6_keeps_the_list(tmp_path: Path) -> None:
    path = tmp_path / "db"
    with closing(store.connect(path)) as conn:
        store.watch_put(conn, WatchedRepo("o/r", "r", "1.0", "v1"))
        store.release_cache_put(conn, "o/r", [], datetime.now(UTC))
        conn.execute("ALTER TABLE watched_repos DROP COLUMN auto")
        conn.execute("ALTER TABLE watched_repos DROP COLUMN ignored")
        conn.execute("ALTER TABLE watched_repos DROP COLUMN file_id")
        conn.execute("PRAGMA user_version=6")
        conn.commit()
    with closing(store.connect(path)) as conn:
        assert store.watch_list(conn) == [WatchedRepo("o/r", "r", "1.0", "v1")]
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


async def test_manual_cargo_watch_detaches_after_switch_to_registry(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(detect, "default_dirs", tuple)
    runner = RecordingRunner()
    cargo = Installed("cargo", "tool", "1.0.0", Scope.USER, source="git+https://github.com/o/tool")
    packages = [cargo]
    svc = Service([FakeAdapter("cargo", packages)], runner, store_path=tmp_path / "list.db")
    initial = await svc.watch_release("o/tool")
    assert initial.update is not None
    failed = Inventory((), (AdapterFailure("cargo", "receipt is temporarily unreadable"),))
    [unreadable] = (await svc.releases(failed)).statuses
    assert unreadable.watch.manager == "cargo"
    assert unreadable.update is None
    assert "could not verify" in unreadable.blocked
    [recovered] = (await svc.releases(Inventory((cargo,)))).statuses
    assert recovered.update is not None
    packages[:] = [replace(cargo, source="crates.io")]
    [result] = await svc.update_releases([initial.update])
    assert not result.ok and "could not verify the cargo installation" in result.error
    assert not runner.calls
    [stale] = (await svc.releases()).statuses
    assert not stale.watch.linked
    assert stale.update is None
    assert stale.new and not stale.live


async def test_manual_loose_file_watch_does_not_accept_a_same_name_replacement(
    tmp_path: Path, gh: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests.test_release_update import elf, program

    project = "burntsushi/ripgrep"
    asset = ReleaseAsset("ripgrep-linux-amd64", "https://example.invalid", 100)
    gh.repos[project] = [replace(release("v2.0"), assets=(asset,)), release("v1.0")]
    path = program(tmp_path, "rg")
    monkeypatch.setattr(detect, "default_dirs", lambda: (path.parent,))
    svc = Service([], RecordingRunner(), store_path=tmp_path / "list.db")
    initial = await svc.watch_release(project, version="1.0")
    assert initial.update is not None
    assert initial.watch.file_id is not None
    retired = path.with_name("retired")
    await asyncio.to_thread(path.rename, retired)
    [missing] = (await svc.releases()).statuses
    assert missing.update is None
    await asyncio.to_thread(path.write_bytes, elf("unrelated"))
    await asyncio.to_thread(path.chmod, 0o750)
    [stale] = (await svc.releases()).statuses
    assert stale.new and stale.update is None
    assert "original installation" in stale.blocked
    assert not stale.watch.auto
    confirmed = await svc.watch_release(project, version="1.0")
    assert confirmed.update is not None and confirmed.watch.file_id != initial.watch.file_id


async def test_ignore_survives_apt_starting_to_offer_updates(
    svc: Service, detected: list[ReleaseCandidate]
) -> None:
    detected.append(DEB)
    await svc.releases(inventory("1.0.0"))
    svc.unwatch_release("tool")
    detected[:] = [replace(DEB, managed=True)]
    managed = await svc.releases(inventory("1.0.0"))
    assert not managed.statuses and [entry.repo for entry in managed.ignored] == ["o/tool"]
    detected[:] = [DEB]
    local = await svc.releases(inventory("1.0.0"))
    assert not local.statuses and [entry.repo for entry in local.ignored] == ["o/tool"]
