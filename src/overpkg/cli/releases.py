"""`overpkg releases`: watch GitHub repositories for new releases."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine, Sequence
from typing import Annotated, Any, NoReturn

import typer

from overpkg.core.models import AdapterFailure, ReleaseCandidate, ReleaseStatus
from overpkg.core.releases import matches
from overpkg.core.service import Service
from overpkg.views.releases import MAX_NOTES, ReleaseRow, changelog_markdown, overview_title
from overpkg.views.releases import release_rows as build_rows

group = typer.Typer(no_args_is_help=True, help="Watch GitHub repositories for new releases.")

RepoArg = Annotated[str, typer.Argument(metavar="REPO", help="owner/name or a GitHub URL.")]
WatchedArg = Annotated[
    str, typer.Argument(metavar="REPO", help="A watched repository; its short name is enough.")
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
RefreshOpt = Annotated[
    bool, typer.Option("--refresh", help="Ask GitHub now instead of using results under 1h old.")
]


def register(app: typer.Typer) -> None:
    app.add_typer(group, name="releases")


@group.command("list")
def list_(refresh: RefreshOpt = False, as_json: JsonOpt = False) -> None:
    """Show watched repositories and which have new releases."""
    report = asyncio.run(Service().releases(refresh=refresh))
    rows = build_rows(report)
    if as_json:
        _echo_json({"releases": [r.as_dict() for r in rows]}, report.failures)
    elif not rows:
        typer.echo(
            "Nothing is watched. Try `overpkg releases detect` or `overpkg releases add REPO`."
        )
    for row in () if as_json else rows:
        latest = f"{row.latest or '-'} ({row.published})" if row.published else row.latest or "-"
        typer.echo(f"{row.repo:<36} {row.installed or '-':<16} {latest:<28} {row.status_text}")
    _finish(report.failures, as_json)


@group.command()
def detect(
    add_all: Annotated[bool, typer.Option("--add", help="Watch everything that is found.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Find installed software that came from GitHub releases."""
    svc = Service()

    async def run() -> tuple[tuple[ReleaseCandidate, ...], list[AdapterFailure], list[str]]:
        inv = await svc.inventory()
        report = await svc.detect_releases(inv)
        failures = [*inv.failures, *report.failures]
        added: list[str] = []
        for candidate in report.candidates if add_all else ():
            try:
                added.append((await svc.watch_release(candidate.repo, inventory=inv)).watch.repo)
            except ValueError as exc:
                failures.append(AdapterFailure("github", str(exc)))
        return report.candidates, failures, added

    found, failures, added = asyncio.run(run())
    rows = [ReleaseRow.from_candidate(c) for c in found]
    if as_json:
        _echo_json({"detected": [r.as_dict() for r in rows], "added": added}, failures)
    else:
        for row in rows:
            mark = "+ " if row.repo in added else ""
            typer.echo(f"{mark}{row.repo:<36} {row.installed or '-':<16} {row.name}: {row.source}")
        if not rows:
            typer.echo("Found nothing new from GitHub releases.")
        elif not add_all:
            typer.echo("\nWatch one with `overpkg releases add REPO`, or all with `--add`.")
    _finish(failures, as_json)


@group.command()
def add(
    repo: RepoArg,
    version: Annotated[
        str | None,
        typer.Option("--version", "-V", help="Installed version, if overpkg cannot tell."),
    ] = None,
    pre: Annotated[bool, typer.Option("--pre", help="Include pre-releases.")] = False,
    as_json: JsonOpt = False,
) -> None:
    """Watch a repository. Links it to the installed copy when one is detected."""
    _edit(Service().watch_release(repo, version=version, prereleases=pre), "Watching", as_json)


@group.command("set")
def set_(
    repo: WatchedArg,
    version: Annotated[
        str | None, typer.Argument(help="Installed version (default: the latest release).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Record which version you have installed, for copies overpkg cannot inspect."""
    _edit(Service().set_release_version(repo, version), "Updated", as_json)


@group.command()
def remove(repo: WatchedArg, as_json: JsonOpt = False) -> None:
    """Stop watching a repository."""
    try:
        Service().unwatch_release(repo)
    except ValueError as exc:
        _fail(exc)
    if as_json:
        typer.echo(json.dumps({"removed": repo}, indent=2))
    else:
        typer.echo(f"Stopped watching {repo}.")


@group.command()
def log(
    repo: Annotated[
        str | None, typer.Argument(metavar="[REPO]", help="Default: all with new releases.")
    ] = None,
    limit: Annotated[
        int, typer.Option("--limit", "-n", min=1, help="Full notes per repository.")
    ] = MAX_NOTES,
    refresh: RefreshOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Show the changelogs of releases newer than what you have."""
    report = asyncio.run(Service().releases(refresh=refresh))
    if repo is None:
        chosen = [s for s in report.statuses if s.new]
    else:
        chosen = [_match(repo, report.statuses)]
    if as_json:
        rows = [ReleaseRow.from_status(s).as_dict(notes=True) for s in chosen]
        _echo_json({"releases": rows}, report.failures)
    else:
        for status in chosen:
            typer.echo(f"# {status.watch.repo}: {overview_title(status)}\n")
            if text := changelog_markdown(status, limit=limit):
                typer.echo(f"{text}\n")
        if not chosen:
            typer.echo("No new releases.")
    _finish(report.failures, as_json)


def _match(repo: str, statuses: Sequence[ReleaseStatus]) -> ReleaseStatus:
    for status in statuses:
        if matches(status.watch, repo):
            return status
    _fail(ValueError(f"{repo} is not watched"))


def _edit(work: Coroutine[Any, Any, ReleaseStatus], verb: str, as_json: bool) -> None:
    try:
        status = asyncio.run(work)
    except ValueError as exc:
        _fail(exc)
    row = ReleaseRow.from_status(status)
    if as_json:
        typer.echo(json.dumps(row.as_dict(), indent=2))
        return
    typer.echo(f"{verb} {row.repo}: {overview_title(status)}.")
    if status.installed is None:
        typer.echo(
            "The installed version is unknown, so only later releases count as new. "
            f"Set it with `overpkg releases set {row.repo} VERSION`."
        )


def _fail(exc: Exception) -> NoReturn:
    typer.echo(f"error: {exc}", err=True)
    raise typer.Exit(1)


def _echo_json(data: dict[str, object], failures: Sequence[AdapterFailure]) -> None:
    data["failures"] = [{"manager": f.manager, "error": f.error} for f in failures]
    typer.echo(json.dumps(data, indent=2))


def _finish(failures: Sequence[AdapterFailure], as_json: bool) -> None:
    """Warn about failed checks and exit 1, since the results are incomplete."""
    if not failures:
        return
    if not as_json:
        for f in failures:
            typer.echo(f"warning: {f.manager}: {f.error}", err=True)
    raise typer.Exit(1)
