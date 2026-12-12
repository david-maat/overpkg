"""GUI tests run headless. Skipped cleanly when PySide6 is not installed."""

import os

import pytest

os.environ["QT_QPA_PLATFORM"] = "offscreen"  # also when the session exports wayland/xcb
pytest.importorskip("PySide6.QtWidgets")


@pytest.fixture(autouse=True)
def small_curated_map(monkeypatch: pytest.MonkeyPatch) -> None:
    """Frontend tests use a fixed curated map, independent of the shipped identity.toml."""
    curated = {
        "ripgrep": {
            "binaries": ["rg"],
            "smoke": ["rg", "--version"],
            "apt": "ripgrep",
            "cargo": "ripgrep",
        },
    }
    monkeypatch.setattr("overpkg.views.migration.load_curated", lambda: curated)


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the GUI's QSettings (theme, density, scan on launch) out of the user's config."""
    from PySide6.QtCore import QSettings

    QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, str(tmp_path))
