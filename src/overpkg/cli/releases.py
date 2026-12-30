"""`overpkg releases`: follow and install GitHub releases."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine, Sequence
from typing import Annotated, Any, NoReturn

import typer

from overpkg.cli.upgrade import make_printer
from overpkg.core.events import EventSink, null_sink
from overpkg.core.models import (
    AdapterFailure,
    ReleaseReport,
    ReleaseStatus,
    ReleaseUpdate,
    ReleaseUpdateResult,
)
from overpkg.core.releases import matches
from overpkg.core.service import Service
from overpkg.views.releases import (
    MAX_NOTES,
    ReleaseRow,
    available_updates,
    changelog_markdown,
    overview_title,
    update_dict,
    update_text,
)
from overpkg.views.releases import release_rows as build_rows

group = typer.Typer(
    no_args_is_help=True, help="Follow and install the GitHub releases of what you have."
)

RepoArg = Annotated[str, typer.Argument(metavar="REPO", help="owner/name or a GitHub URL.")]
WatchedArg = Annotated[
    str, typer.Argument(metavar="REPO", help="A listed repository; its short name is enough.")
]
JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]
RefreshOpt = Annotated[
    bool, typer.Option("--refresh", help="Ask GitHub now instead of using results under 1h old.")
]


def register(app: typer.Typer) -> None:
    app.add_typer(group, name="releases")


def _service(on_event: EventSink = null_sink) -> Service:
    return Service(on_event=on_event)


@group.command("list")
def list_(refresh: RefreshOpt = False, as_json: JsonOpt = False) -> None:
    """Show installed software from GitHub, repositories you added, and their new releases."""
    report = asyncio.run(_service().releases(refresh=refresh))
    rows = build_rows(report)
    if as_json:
        ignored = [w.repo for w in report.ignored]
        _echo_json({"releases": [r.as_dict() for r in rows], "ignored": ignored}, report.failures)
    elif not rows:
        typer.echo(
            "No installed software from GitHub releases was found. "
            "Add a repository with `overpkg releases add REPO`."
        )
    for row in () if as_json else rows:
        latest = f"{row.latest or '-'} ({row.published})" if row.published else row.latest or "-"
        typer.echo(f"{row.repo:<36} {row.installed or '-':<16} {latest:<28} {row.status_text}")
    if not as_json and any(r.status == "new" for r in rows):
        typer.echo("\nInstall them with `overpkg releases update NAME` or `--all`.")
    if not as_json and report.ignored:
        typer.echo(f"\nIgnored: {', '.join(w.repo for w in report.ignored)}")
    _finish(report.failures, as_json)


@group.command()
def update(
    repos: Annotated[
        list[str] | None,
        typer.Argument(metavar="[REPO]...", help="Listed repositories; short names are enough."),
    ] = None,
    all_: Annotated[bool, typer.Option("--all", help="Everything with a new release.")] = False,
    dry_run: Annotated[
        bool, typer.Option("--dry-run", help="Show the plan without making changes.")
    ] = False,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip the confirmation prompt.")] = False,
    refresh: RefreshOpt = False,
    as_json: JsonOpt = False,
) -> None:
    """Install the latest release over your copy, the way that copy was installed."""
    names = list(repos or ())
    if bool(names) == all_:
        _usage("name repositories or pass --all" + (", not both" if all_ else ""))
    if as_json and not yes and not dry_run:
        _usage("--json needs --yes (or --dry-run)")
    svc = _service(make_printer(as_json))
    report = asyncio.run(svc.releases(refresh=refresh))
    chosen, blocked = _updates(report, names)
    failures = list(report.failures)
    if names:  # asked for, so not being able to is an error
        failures += [AdapterFailure("github", f"{name}: {why}") for name, why in blocked.items()]
    results: list[ReleaseUpdateResult] = []
    if not as_json:
        typer.echo(update_text(chosen) or "Nothing to update.")
        for name, why in {} if names else blocked.items():
            typer.echo(f"note: skipping {name}: {why}", err=True)
    if chosen and not dry_run:
        if not as_json and any(u.needs_root for u in chosen):
            typer.echo("\nSome updates need root: you will be asked for your password.")
        if not yes and not typer.confirm("Proceed?", default=False):
            typer.echo("Aborted.")
            raise typer.Exit(1)
        results = asyncio.run(svc.update_releases(chosen))
    if as_json:
        done = [{"repo": r.update.repo, "ok": r.ok, "error": r.error or None} for r in results]
        updates = [update_dict(u) for u in chosen]
        _echo_json({"updates": updates, "blocked": blocked, "results": done}, failures)
    for r in () if as_json else results:
        name = f"{r.update.name} {r.update.tag}"
        typer.echo(f"✓ {name}" if r.ok else f"✗ {name}: {r.error}")
    _finish(failures, as_json)
    if any(not r.ok for r in results):
        raise typer.Exit(1)


def _updates(
    report: ReleaseReport, names: Sequence[str]
) -> tuple[list[ReleaseUpdate], dict[str, str]]:
    """The updates to run, and why the others that were asked for cannot be."""
    rows = [ReleaseRow.from_status(s) for s in report.statuses]
    if not names:
        skipped = {r.name: r.blocked for r in rows if r.status == "new" and r.blocked}
        return available_updates(rows), skipped
    chosen: dict[str, ReleaseUpdate] = {}
    blocked: dict[str, str] = {}
    for name in names:
        status = _match(name, report.statuses)
        if status.update is not None:
            chosen[status.watch.repo] = status.update
        elif status.blocked:
            blocked[status.watch.name] = status.blocked
    return list(chosen.values()), blocked


def _usage(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(2)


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
    """Add a repository overpkg does not find by itself, or bring back an ignored one."""
    _edit(_service().watch_release(repo, version=version, prereleases=pre), "Added", as_json)


@group.command("set")
def set_(
    repo: WatchedArg,
    version: Annotated[
        str | None, typer.Argument(help="Installed version (default: the latest release).")
    ] = None,
    as_json: JsonOpt = False,
) -> None:
    """Record which version you have installed, for copies overpkg cannot inspect."""
    _edit(_service().set_release_version(repo, version), "Updated", as_json)


@group.command()
def remove(repo: WatchedArg, as_json: JsonOpt = False) -> None:
    """Take a repository off the list. Installed software is ignored until you add it again."""
    try:
        _service().unwatch_release(repo)
    except ValueError as exc:
        _fail(exc)
    if as_json:
        typer.echo(json.dumps({"removed": repo}, indent=2))
    else:
        typer.echo(f"Removed {repo} from the list.")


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
    report = asyncio.run(_service().releases(refresh=refresh))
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
    _fail(ValueError(f"{repo} is not on the release list"))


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
