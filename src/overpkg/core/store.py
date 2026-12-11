"""SQLite storage in XDG folders: inventory snapshots, update cache with TTLs, migration journal."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

SCHEMA_VERSION = 1


def data_dir() -> Path:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "overpkg"


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "overpkg"


def connect(path: Path | None = None) -> sqlite3.Connection:
    db = path or data_dir() / "overpkg.sqlite3"
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    conn.execute("PRAGMA journal_mode=WAL")
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    (version,) = conn.execute("PRAGMA user_version").fetchone()
    if version >= SCHEMA_VERSION:
        return
    # Tables are added as features land: snapshots (v0.1), update_cache (v0.1), journal (v0.3).
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    conn.commit()
