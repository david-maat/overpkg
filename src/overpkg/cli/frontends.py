"""`overpkg tui` (v0.2) and `overpkg gui` (v0.3). Imports Textual/Qt lazily."""

from __future__ import annotations

from importlib.util import find_spec

import typer


def register(app: typer.Typer) -> None:
    """Add the `tui` and `gui` commands to `app`."""
    app.command()(tui)
    app.command()(gui)


def tui() -> None:
    """Open the interactive terminal UI (needs the `tui` extra)."""
    _require("textual", "tui")
    from overpkg.tui import run

    run()


def gui() -> None:
    """Open the desktop GUI (needs the `gui` extra)."""
    _require("PySide6", "gui")
    from overpkg.gui import run

    raise typer.Exit(run())


def _require(module: str, extra: str) -> None:
    """Exit with an install hint when an optional frontend dependency is missing."""
    if find_spec(module) is None:
        typer.echo(
            f"error: `overpkg {extra}` needs the {extra} extra: pip install 'overpkg[{extra}]'",
            err=True,
        )
        raise typer.Exit(1)
