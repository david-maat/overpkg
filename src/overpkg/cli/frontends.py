"""`overpkg tui` (v0.2) and `overpkg gui` (v0.3). Imports Textual/Qt lazily."""

from __future__ import annotations

from importlib.util import find_spec
from pathlib import Path

import typer

import overpkg

# Debian packages for each extra, for installs from the overpkg .deb.
_APT_PACKAGES = {
    "tui": "python3-textual",
    "gui": "python3-pyside6.qtwidgets python3-pyside6.qtsvg",
}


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
        if _installed_by_apt():
            hint = f"sudo apt install {_APT_PACKAGES[extra]}"
        else:
            hint = f"pip install 'overpkg[{extra}]'"
        typer.echo(f"error: `overpkg {extra}` needs the {extra} extra: {hint}", err=True)
        raise typer.Exit(1)


def _installed_by_apt() -> bool:
    """True when overpkg runs from Debian's system dist-packages (the .deb install)."""
    return Path(overpkg.__file__).parent.parent == Path("/usr/lib/python3/dist-packages")
