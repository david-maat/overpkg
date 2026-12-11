"""Typer CLI. A thin view over `overpkg.core.service`."""

from __future__ import annotations

import asyncio
import json
from typing import Annotated

import typer

from overpkg import __version__
from overpkg.core.service import Service
from overpkg.views.rows import PackageRow, filter_rows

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
    inv = asyncio.run(Service().inventory())
    rows = filter_rows(
        [PackageRow.from_installed(p) for p in inv.packages], manager=manager, text=grep
    )
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "packages": [r.as_dict() for r in rows],
                    "failures": [{"manager": f.manager, "error": f.error} for f in inv.failures],
                },
                indent=2,
            )
        )
        return
    for r in rows:
        typer.echo(f"{r.name:<32} {r.version:<20} {r.manager}")
    for f in inv.failures:
        typer.echo(f"warning: {f.manager}: {f.error}", err=True)


@app.command()
def dupes(as_json: JsonOpt = False) -> None:
    """Show commands installed more than once and which copy wins on PATH."""
    typer.echo("dupes: not implemented yet (v0.1)", err=True)
    raise typer.Exit(2)


@app.command()
def outdated(as_json: JsonOpt = False) -> None:
    """Show packages with newer versions available."""
    typer.echo("outdated: not implemented yet (v0.1)", err=True)
    raise typer.Exit(2)


def main() -> None:
    app()
