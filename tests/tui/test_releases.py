"""Tests for the Releases tab of the Textual TUI."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from rich.text import Text
from textual.app import App, ComposeResult
from textual.pilot import Pilot
from textual.widgets import DataTable, Input, Markdown, Static, Tabs

from overpkg.core.models import AdapterFailure, ReleaseReport
from overpkg.tui.app import OverpkgApp
from overpkg.tui.common import ReviewScreen
from overpkg.tui.releases import Changelog, ReleasesPane
from tests.fakes import FakeService, release_status, release_update, sample_inventory


class _HostApp(App[None]):
    def __init__(self, service: FakeService) -> None:
        super().__init__()
        self.service = service
        self.opened: list[str] = []
        self.updated = 0

    def compose(self) -> ComposeResult:
        yield ReleasesPane(self.service)

    def on_releases_pane_updated(self) -> None:
        self.updated += 1

    def open_url(self, url: str, *, new_tab: bool = True) -> None:
        self.opened.append(url)


async def settle(pilot: Pilot[Any]) -> None:
    await pilot.app.workers.wait_for_complete()
    await pilot.pause()


@asynccontextmanager
async def host(fake: FakeService) -> AsyncIterator[tuple[_HostApp, ReleasesPane, Pilot[None]]]:
    app = _HostApp(fake)
    async with app.run_test(size=(120, 40)) as pilot:
        pane = app.query_one(ReleasesPane)
        pane.load(sample_inventory())
        await settle(pilot)
        pane.query_one("#releases-table", DataTable).focus()
        yield app, pane, pilot
        await settle(pilot)


def rows(pane: ReleasesPane) -> list[list[str]]:
    table = pane.query_one("#releases-table", DataTable)
    return [[str(c) for c in table.get_row_at(i)] for i in range(table.row_count)]


def title(pane: ReleasesPane) -> str:
    return str(pane.query_one("#release-title", Static).content)


async def test_table_and_changelog_follow_the_cursor() -> None:
    async with host(FakeService()) as (_app, pane, pilot):
        assert [(r[1], r[5]) for r in rows(pane)] == [
            ("cli/cli", "2 new"),
            ("junegunn/fzf", "1 new"),
            ("sharkdp/fd", "Up to date"),
        ]
        assert title(pane) == (
            "cli/cli: 2 new releases since 2.80.0. Press u to update to v2.82.0."
        )
        assert "Notes for v2.81.0" in pane.query_one(Changelog).source
        await pilot.press("down", "down")
        await settle(pilot)
        assert title(pane) == "sharkdp/fd: Up to date with v10.0.0"


async def test_update_after_review() -> None:
    fake = FakeService()
    async with host(fake) as (app, pane, pilot):
        await pilot.press("u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("n")
        await settle(pilot)
        assert "update_releases" not in fake.called() and not pane.operations.busy
        await pilot.press("U")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert ("update_releases", ["cli/cli"]) in fake.calls
        assert app.updated == 1 and not pane.operations.busy
        assert any("Updated cli to v2.82.0" in n.message for n in app._notifications)


async def test_update_needing_root_stops_without_it() -> None:
    fake = FakeService()
    first = fake.releases_result.statuses[1]
    fake.releases_result = ReleaseReport((replace(first, update=release_update(first, root=True)),))
    async with host(fake) as (app, _pane, pilot):
        setattr(app, "root_gate", lambda _app: False)  # noqa: B010
        await pilot.press("u")
        await pilot.pause()
        await pilot.press("y")
        await settle(pilot)
        assert "update_releases" not in fake.called()


async def test_blocked_update_says_why() -> None:
    fake = FakeService()
    async with host(fake) as (app, pane, pilot):
        await pilot.press("down")
        await settle(pilot)
        assert title(pane).endswith("Cannot update: v0.76.0 has no program for this system.")
        await pilot.press("u", "down", "u")
        await settle(pilot)
        messages = [n.message for n in app._notifications]
        assert messages == ["v0.76.0 has no program for this system", "fd is up to date"]


async def test_u_updates_the_release_from_the_tab_bar() -> None:
    fake = FakeService()
    app = OverpkgApp(lambda _sink: fake)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot)
        await pilot.press("5")
        app.query_one(Tabs).focus()
        await settle(pilot)
        await pilot.press("u")
        await pilot.pause()
        assert isinstance(app.screen, ReviewScreen)
        await pilot.press("y")
        await settle(pilot)
        assert fake.called().count("inventory") == 2  # everything is reloaded


async def test_add_by_typing() -> None:
    fake = FakeService()
    async with host(fake) as (_app, pane, pilot):
        pane.query_one("#release-version", Input).value = "1.0"
        repo = pane.query_one("#release-repo", Input)
        repo.focus()
        await pilot.press("o", "slash", "r", "enter")
        await settle(pilot)
        assert ("watch_release", ("o/r", "1.0", False)) in fake.calls
        assert repo.value == ""


async def test_failed_add_keeps_the_input() -> None:
    fake = FakeService(fail_watch=ValueError("not found"))
    async with host(fake) as (_app, pane, pilot):
        repo = pane.query_one("#release-repo", Input)
        repo.value = "o/r"
        repo.focus()
        await pilot.press("enter")
        await settle(pilot)
        assert repo.value == "o/r"
        assert len(rows(pane)) == 3


async def test_have_latest_remove_check_and_open() -> None:
    fake = FakeService()
    async with host(fake) as (app, pane, pilot):
        await pilot.press("o", "i")
        await settle(pilot)
        assert app.opened == ["https://github.com/cli/cli/releases"]
        assert ("set_release_version", ("cli/cli", None)) in fake.calls
        assert title(pane) == "cli/cli: Up to date with v2.82.0"
        await pilot.press("d")
        await settle(pilot)
        assert "cli/cli" not in [r[1] for r in rows(pane)]
        await pilot.press("down")
        # sharkdp/fd is linked to apt, so its version cannot be entered by hand.
        await pilot.press("i", "c")
        await settle(pilot)
        assert fake.called().count("set_release_version") == 1
        assert [arg for name, arg in fake.calls if name == "releases"][-1] is True
        assert fake.called()[-2:] == ["inventory", "releases"]


async def test_github_text_is_not_markup() -> None:
    report = ReleaseReport((release_status("o/r", "1", ["[red]v2[/nope]"], 1),))
    async with host(FakeService(releases_result=report)) as (_app, pane, _pilot):
        cell = pane.query_one("#releases-table", DataTable).get_row_at(0)[3]
        assert isinstance(cell, Text) and cell.plain == "[red]v2[/nope]"


@pytest.mark.parametrize(
    ("href", "opened"), [("https://x.y/", ["https://x.y/"]), ("file:///etc/passwd", [])]
)
async def test_only_web_links_open(href: str, opened: list[str]) -> None:
    async with host(FakeService()) as (app, pane, pilot):
        changelog = pane.query_one(Changelog)
        changelog.post_message(Markdown.LinkClicked(changelog, href))
        await pilot.pause()
        assert app.opened == opened


async def test_app_loads_the_tab_and_survives_failures() -> None:
    fake = FakeService(
        releases_result=ReleaseReport((), (AdapterFailure("github", "o/r: offline"),))
    )
    app = OverpkgApp(lambda _sink: fake)
    async with app.run_test(size=(120, 40)) as pilot:
        await settle(pilot)
        await pilot.press("5")
        await settle(pilot)
        assert rows(app.query_one(ReleasesPane)) == []
        assert any("o/r: offline" in n.message for n in app._notifications)
        fake.fail_releases = RuntimeError("database is locked")
        app.action_refresh()
        await settle(pilot)
        assert app.query_one("#packages-table", DataTable).row_count == 4
        assert any("database is locked" in n.message for n in app._notifications)
