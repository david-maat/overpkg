"""GUI tests run headless. Skipped cleanly when PySide6 is not installed."""

import os

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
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
