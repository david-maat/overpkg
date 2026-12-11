"""Adapter discovery through the `overpkg.adapters` entry-point group."""

from __future__ import annotations

from importlib.metadata import entry_points

from overpkg.core.adapter import Adapter

GROUP = "overpkg.adapters"


def discover() -> list[Adapter]:
    """Instantiate every registered adapter, sorted by id. Broken plugins are skipped."""
    adapters: list[Adapter] = []
    for ep in entry_points(group=GROUP):
        try:
            cls = ep.load()
            adapters.append(cls())
        except Exception:
            continue
    return sorted(adapters, key=lambda a: a.id)
