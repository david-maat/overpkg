"""Typer CLI. A thin view over `overpkg.core.service`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Annotated

import typer

from overpkg import __version__
from overpkg.core.models import AdapterFailure
from overpkg.core.service import Service
from overpkg.views.rows import DupeRow, PackageRow, UpdateRow, filter_rows

app = typer.Typer(no_args_is_help=True, help="One view over every package manager.")

JsonOpt = Annotated[bool, typer.Option("--json", help="Machine-readable output.")]


def _version(value: bool) -> None:
    if value:
        typer.echo(f"overpkg {__version__}")
        raise typer.Exit


@app.callback()
def _root(
    version: Annotated[
        bool, typer.Option("--version", callback=_version, is_eager=True, help="Show version.")
    ] = False,
) -> None:
    pass


@app.command()
def adapters(as_json: JsonOpt = False) -> None:
    """Show known package managers and whether they were found."""
    svc = Service()
    available = {a.id for a in asyncio.run(svc.available_adapters())}
    rows = [
        {"id": a.id, "available": a.id in available, "caps": str(a.caps.name or "none").lower()}
        for a in svc.adapters
    ]
    if as_json:
        typer.echo(json.dumps(rows, indent=2))
        return
    for r in rows:
        mark = "✓" if r["available"] else "·"
        typer.echo(f"{mark} {r['id']:<10} {r['caps']}")


@app.command("list")
def list_(
    manager: Annotated[str | None, typer.Option("--manager", "-m")] = None,
    grep: Annotated[str | None, typer.Argument(help="Filter by name.")] = None,
    as_json: JsonOpt = False,
) -> None:
    """List installed packages from every manager."""
    # Inventory every manager even when filtering: ~/.local/bin entries are only
    # attributed correctly when the other managers' claims are known.
    _service(manager)
    inv = asyncio.run(Service().inventory())
    rows = filter_rows(
        [PackageRow.from_installed(p) for p in inv.packages], manager=manager, text=grep
    )
    multiarch = _multiarch(rows)
    if as_json:
        _echo_json({"packages": [r.as_dict() for r in rows], "failures": _failures(inv.failures)})
    else:
        for r in rows:
            name = (
                f"{r.name}:{r.arch}" if r.arch and r.arch in multiarch.get(r.name, ()) else r.name
            )
            typer.echo(f"{name:<32} {r.version or '-':<20} {r.manager}")
    _finish(inv.failures, as_json)


@app.command()
def dupes(as_json: JsonOpt = False) -> None:
    """Show commands found more than once on PATH and which copy wins."""
    svc = Service()

    async def run() -> tuple[list[DupeRow], tuple[AdapterFailure, ...]]:
        inv = await svc.inventory()
        report = await svc.path_report(inv)
        return [DupeRow.from_resolution(r) for r in report], inv.failures

    rows, failures = asyncio.run(run())
    if as_json:
        _echo_json({"dupes": [r.as_dict() for r in rows], "failures": _failures(failures)})
    else:
        for r in rows:
            typer.echo(r.command)
            typer.echo(f"  * {r.winner.path:<48} {r.winner.owner_label}")
            for s in r.shadowed:
                typer.echo(f"    {s.path:<48} {s.owner_label}")
        if not rows:
            typer.echo("No duplicate commands on PATH.")
    _finish(failures, as_json)


@app.command()
def outdated(
    manager: Annotated[str | None, typer.Option("--manager", "-m")] = None,
    as_json: JsonOpt = False,
) -> None:
    """Show packages with newer versions available (queries the network)."""
    svc = _service(manager)
    report = asyncio.run(svc.outdated())
    rows = [UpdateRow.from_update(u) for u in report.updates]
    if as_json:
        _echo_json({"updates": [r.as_dict() for r in rows], "failures": _failures(report.failures)})
    else:
        for r in rows:
            typer.echo(f"{r.name:<32} {r.current:<16} -> {r.latest:<16} {r.manager}")
        if not rows and not report.failures:
            typer.echo("Everything is up to date.")
        elif not rows:
            typer.echo("No updates found, but some checks failed.")
    _finish(report.failures, as_json)


def _service(manager: str | None) -> Service:
    """A service, narrowed to one manager if asked. Unknown manager ids are an error."""
    svc = Service()
    if manager is None:
        return svc
    known = sorted(a.id for a in svc.adapters)
    if manager not in known:
        typer.echo(f"error: unknown manager {manager!r} (known: {', '.join(known)})", err=True)
        raise typer.Exit(2)
    svc.adapters = [a for a in svc.adapters if a.id == manager]
    return svc


def _multiarch(rows: Sequence[PackageRow]) -> dict[str, set[str]]:
    """Names installed for more than one architecture, with their architectures."""
    seen: dict[str, set[str]] = {}
    for r in rows:
        if r.arch:
            seen.setdefault(r.name, set()).add(r.arch)
    return {name: archs for name, archs in seen.items() if len(archs) > 1}


def _finish(failures: Sequence[AdapterFailure], as_json: bool) -> None:
    """Warn about failed managers and exit 1, since the results are incomplete."""
    if not failures:
        return
    if not as_json:
        _warn(failures)
    raise typer.Exit(1)


def _failures(failures: Sequence[AdapterFailure]) -> list[dict[str, str]]:
    return [{"manager": f.manager, "error": f.error} for f in failures]


def _warn(failures: Sequence[AdapterFailure]) -> None:
    for f in failures:
        typer.echo(f"warning: {f.manager}: {f.error}", err=True)


def _echo_json(data: object) -> None:
    typer.echo(json.dumps(data, indent=2))


def _register_subcommands() -> None:
    from overpkg.cli import frontends, migrate, releases, upgrade

    upgrade.register(app)
    migrate.register(app)
    releases.register(app)
    frontends.register(app)


_register_subcommands()


def main() -> None:
    app()
