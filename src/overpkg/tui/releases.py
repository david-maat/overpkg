"""Releases tab: installed software from GitHub, its changelogs, and updating it."""

from __future__ import annotations

import contextlib
from collections.abc import Coroutine, Sequence
from typing import Any

from rich.markup import escape
from rich.text import Text
from textual import on, work
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.message import Message
from textual.widgets import Button, DataTable, Input, Markdown, Static

from overpkg.core.models import AdapterFailure, Inventory, ReleaseStatus, ReleaseUpdate
from overpkg.tui.common import ReviewScreen, root_gate, sudo_keepalive
from overpkg.views.plans import OperationGuard, describe_error
from overpkg.views.releases import (
    ReleaseRow,
    available_updates,
    changelog_markdown,
    is_web_url,
    overview_title,
    release_rows,
    update_summary,
    update_text,
    update_title,
)
from overpkg.views.service import ServiceAPI


class Changelog(Markdown):
    """Release notes. They are untrusted, so only web links open."""

    def on_markdown_link_clicked(self, event: Markdown.LinkClicked) -> None:
        event.prevent_default()  # skip Markdown's own handler, which opens any URL
        if is_web_url(event.href):
            self.app.open_url(event.href)


class ReleasesPane(Vertical):
    """Tab pane for reading what changed in new releases and installing them."""

    DEFAULT_CSS = """
    ReleasesPane #releases-bar { height: auto; }
    ReleasesPane #release-repo { width: 2fr; }
    ReleasesPane #release-version { width: 1fr; margin: 0 1; }
    ReleasesPane #release-add { width: auto; }
    ReleasesPane #releases-table { height: 1fr; min-height: 5; margin: 1 0; }
    ReleasesPane #release-title { height: auto; text-style: bold; }
    ReleasesPane #release-notes { height: 2fr; border: solid $panel; }
    """

    BINDINGS = [  # noqa: RUF012
        Binding("u", "update", "Update"),
        Binding("U", "update_all", "Update all"),
        Binding("i", "installed", "Have latest"),
        Binding("d", "remove", "Ignore/remove"),
        Binding("c", "check", "Check now"),
        Binding("o", "open", "Open on GitHub"),
    ]

    class Failed(Message):
        """Posted after each load with the repositories that could not be checked."""

        def __init__(self, failures: tuple[AdapterFailure, ...]) -> None:
            super().__init__()
            self.failures = failures

    class Updated(Message):
        """Posted after releases were installed: the installed packages may have changed."""

    def __init__(
        self, service: ServiceAPI, *, guard: OperationGuard | None = None, **kwargs: Any
    ) -> None:
        super().__init__(**kwargs)
        self.service = service
        self.operations = guard if guard is not None else OperationGuard()
        self._inventory: Inventory | None = None
        self._rows: dict[str, ReleaseRow] = {}
        self._shown: ReleaseRow | None = None

    def compose(self) -> ComposeResult:
        with Horizontal(id="releases-bar"):
            yield Input(placeholder="owner/name or GitHub URL", id="release-repo")
            yield Input(placeholder="Installed version (optional)", id="release-version")
            yield Button("Add", id="release-add")
        yield DataTable(id="releases-table", cursor_type="row", zebra_stripes=True)
        yield Static("", id="release-title", markup=False)
        with VerticalScroll(id="release-notes"):
            yield Changelog(id="release-changelog")

    def on_mount(self) -> None:
        self.query_one("#releases-table", DataTable).add_columns(
            "Name", "Repository", "Installed", "Latest", "Released", "Status"
        )

    # --- loading ------------------------------------------------------------------------

    def load(self, inventory: Inventory | None, *, refresh: bool = False) -> None:
        """Compare what is installed with its releases, in the background."""
        self._inventory = inventory
        self._load(inventory, refresh)

    @work(exclusive=True, group="releases")
    async def _load(self, inventory: Inventory | None, refresh: bool) -> None:
        table = self.query_one("#releases-table", DataTable)
        table.loading = True
        try:
            current = await self.service.inventory() if refresh or inventory is None else inventory
            report = await self.service.releases(current, refresh=refresh)
            self._inventory = current
        except Exception as exc:
            self.notify(describe_error(exc), severity="error")
            return
        finally:
            table.loading = False
        self._show_rows(release_rows(report))
        self.post_message(self.Failed(report.failures))

    def _show_rows(self, rows: list[ReleaseRow]) -> None:
        table = self.query_one("#releases-table", DataTable)
        current = self._shown.key if self._shown is not None else None
        self._rows = {row.key: row for row in rows}
        table.clear()
        for row in rows:
            cells = (
                row.name,
                row.repo,
                row.installed or "?",
                row.latest,
                row.published,
                row.status_text,
            )
            # Text, not str: tags come from GitHub and must not be parsed as markup.
            table.add_row(*(Text(c) for c in cells), key=row.key)
        if current in self._rows:
            table.move_cursor(row=table.get_row_index(current))
        keys = list(self._rows)
        self._show(self._rows.get(current or "") or (self._rows[keys[0]] if keys else None))

    @on(DataTable.RowHighlighted, "#releases-table")
    def _on_highlighted(self, event: DataTable.RowHighlighted) -> None:
        row = self._rows.get(event.row_key.value or "") if event.row_key else None
        if row is not None and row != self._shown:
            self._show(row)

    def _show(self, row: ReleaseRow | None) -> None:
        """Show the changelog overview of `row` under the table."""
        self._shown = row
        if row is None:
            title = "No installed software from GitHub releases was found."
            text = ""
        elif row.release is not None:
            title = f"{row.repo}: {overview_title(row.release)}"
            if row.update is not None:
                title += f". Press u to update to {row.latest}."
            elif row.blocked:
                title += f". Cannot update: {row.blocked}."
            text = changelog_markdown(row.release)
        else:
            return  # ignored repositories are not listed
        self.query_one("#release-title", Static).update(title)
        self.query_one(Changelog).update(text)
        self.query_one("#release-notes", VerticalScroll).scroll_home(animate=False)

    # --- actions ------------------------------------------------------------------------

    @on(Button.Pressed, "#release-add")
    @on(Input.Submitted, "#release-repo, #release-version")
    def _on_add(self) -> None:
        repo = self.query_one("#release-repo", Input).value.strip()
        version = self.query_one("#release-version", Input).value.strip()
        if not repo:
            self.notify("Enter a repository first")
            return
        self._edit(
            self.service.watch_release(repo, version=version or None, inventory=self._inventory),
            clear=True,
        )

    def action_update(self) -> None:
        row = self._shown
        if row is None:
            self.notify("Select a repository first")
        elif row.update is not None:
            self._start_update([row.update])
        else:
            self.notify(escape(row.blocked or f"{row.name} is up to date"))

    def action_update_all(self) -> None:
        updates = available_updates(list(self._rows.values()))
        if updates:
            self._start_update(updates)
        else:
            self.notify("There is nothing to update")

    def _start_update(self, updates: Sequence[ReleaseUpdate]) -> None:
        token = self.operations.acquire("release update")
        if token is None:
            self.notify(self.operations.reason, severity="warning")
            return
        self._update(updates, token)

    @work(group="release-update")
    async def _update(self, updates: Sequence[ReleaseUpdate], token: int) -> None:
        """Review, authenticate and install, then reload what changed."""
        title = self.query_one("#release-title", Static)
        try:
            review = ReviewScreen(update_title(updates), update_text(updates))
            if not await self.app.push_screen_wait(review):
                return
            needs_root = any(u.needs_root for u in updates)
            if not root_gate(self.app, needs_root):
                self.notify("Root authentication failed; nothing was changed", severity="warning")
                return
            title.update(f"{update_title(updates)}…")
            async with sudo_keepalive() if needs_root else contextlib.nullcontext():
                results = await self.service.update_releases(updates)
            ok = all(r.ok for r in results)
            self.notify(escape(update_summary(results)), severity="information" if ok else "error")
            self.post_message(self.Updated())
        except Exception as exc:
            self.notify(escape(describe_error(exc)), severity="error")
        finally:
            self.operations.release(token)

    def show_progress(self, line: str) -> None:
        self.query_one("#release-title", Static).update(line)

    def action_installed(self) -> None:
        row = self._shown
        if row is None:
            self.notify("Select a repository first")
        elif not row.editable:
            self.notify(f"overpkg reads the installed version from {row.source}")
        else:
            self._edit(self.service.set_release_version(row.repo, inventory=self._inventory))

    def action_remove(self) -> None:
        row = self._shown
        if row is None:
            self.notify("Select a repository first")
            return
        try:
            self.service.unwatch_release(row.repo)
        except Exception as exc:
            self.notify(describe_error(exc), severity="error")
            return
        verb = "Ignoring" if row.detected else "Removed"
        self.notify(f"{verb} {row.repo}. Add it again to undo.")
        self._reload()

    def action_check(self) -> None:
        self._reload(refresh=True)

    def action_open(self) -> None:
        if self._shown is not None:
            self.app.open_url(self._shown.url)

    def _reload(self, *, refresh: bool = False) -> None:
        if refresh or self._inventory is not None:
            self.load(self._inventory, refresh=refresh)

    @work(group="release-edit")
    async def _edit(self, call: Coroutine[Any, Any, ReleaseStatus], *, clear: bool = False) -> None:
        """Run a change to the release list, report the outcome and reload."""
        try:
            status = await call
        except Exception as exc:
            self.notify(describe_error(exc), severity="error")
            return
        if clear:
            self.query_one("#release-repo", Input).value = ""
            self.query_one("#release-version", Input).value = ""
        self._shown = ReleaseRow.from_status(status)  # keeps the row selected after the reload
        self.notify(escape(f"{status.watch.repo}: {overview_title(status)}"))
        self._reload()
