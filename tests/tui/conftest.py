"""Shared fixtures for TUI tests."""

import pytest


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
