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
    _require("tui", "textual")
    from overpkg.tui import run

    run()


def gui() -> None:
    """Open the desktop GUI (needs the `gui` extra)."""
    # Debian packages each Qt module separately, so PySide6 alone proves little.
    _require("gui", "PySide6", "PySide6.QtWidgets", "PySide6.QtSvg")
    from overpkg.gui import run

    raise typer.Exit(run())


def _require(extra: str, *modules: str) -> None:
    """Exit with an install hint when an optional frontend dependency is missing.

    List a parent package before its submodules: `find_spec` raises for a submodule whose
    parent is absent.
    """
    if any(find_spec(module) is None for module in modules):
        if _installed_by_apt():
            hint = f"sudo apt install {_APT_PACKAGES[extra]}"
        else:
            hint = f"pip install 'overpkg[{extra}]'"
        typer.echo(f"error: `overpkg {extra}` needs the {extra} extra: {hint}", err=True)
        raise typer.Exit(1)


def _installed_by_apt() -> bool:
    """True when overpkg runs from Debian's system dist-packages (the .deb install)."""
    return Path(overpkg.__file__).parent.parent == Path("/usr/lib/python3/dist-packages")
