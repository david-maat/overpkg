"""SQLite storage in XDG folders: inventory snapshots, update cache with TTLs, migration journal."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from overpkg.core.models import (
    JournalEntry,
    MigrationState,
    Op,
    Release,
    ReleaseAsset,
    Scope,
    Step,
    WatchedRepo,
)

SCHEMA_VERSION = 9

_STEP_KEYS: frozenset[str] = frozenset(
    {"manager", "op", "name", "version", "scope", "needs_root", "reversible"}
)
_VALID_OPS: frozenset[str] = frozenset({"install", "remove", "upgrade"})
_VALID_STATES: frozenset[str] = frozenset({"planned", "running", "done", "failed", "rolled-back"})
_JOURNAL_COLUMNS = (
    "id, created, tool, from_manager, from_name, from_version, "
    "to_manager, to_name, state, steps_done, error, pending, created_target, "
    "from_scope, from_arch, from_branch, from_source, to_version"
)
_LOCK_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]{0,199}$")

type _JournalRow = tuple[
    int,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    str,
    str | None,
    str | None,
    int | None,
    str | None,
    str | None,
    str | None,
    str | None,
    str | None,
]


def data_dir() -> Path:
    """Return the XDG data directory for overpkg."""
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "overpkg"


def cache_dir() -> Path:
    """Return the XDG cache directory for overpkg."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "overpkg"


def db_path(path: Path | None = None) -> Path:
    """The SQLite file: `path`, or the default in the XDG data directory."""
    return path or data_dir() / "overpkg.sqlite3"


def connect(path: Path | None = None) -> sqlite3.Connection:
    """Open the SQLite store, enable WAL mode, and run any pending schema migrations."""
    db = db_path(path)
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        _migrate(conn)
    except Exception:
        conn.close()
        raise
    return conn


def _to_v1(conn: sqlite3.Connection) -> None:
    """Placeholder migration for schema v1, which had no tables."""


def _to_v2(conn: sqlite3.Connection) -> None:
    """Create the migration journal table."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS journal("
        "id INTEGER PRIMARY KEY, "
        "created TEXT NOT NULL, "
        "tool TEXT NOT NULL, "
        "from_manager TEXT NOT NULL, "
        "from_name TEXT NOT NULL, "
        "from_version TEXT NOT NULL, "
        "to_manager TEXT NOT NULL, "
        "to_name TEXT NOT NULL, "
        "state TEXT NOT NULL, "
        "steps_done TEXT NOT NULL DEFAULT '[]', "
        "error TEXT)"
    )


def _to_v3(conn: sqlite3.Connection) -> None:
    """Journal the step in flight (`pending`) and whether the destination was ours."""
    conn.execute("ALTER TABLE journal ADD COLUMN pending TEXT")
    conn.execute("ALTER TABLE journal ADD COLUMN created_target INTEGER")


def _to_v4(conn: sqlite3.Connection) -> None:
    """Journal source identity and target version, and clear unverifiable v3 ownership flags."""
    conn.execute("ALTER TABLE journal ADD COLUMN from_scope TEXT")
    conn.execute("ALTER TABLE journal ADD COLUMN from_arch TEXT")
    conn.execute("ALTER TABLE journal ADD COLUMN from_branch TEXT")
    conn.execute("ALTER TABLE journal ADD COLUMN from_source TEXT")
    # Schema v3 set created_target=1 before dispatching the install, so rows that never
    # reached 'done' cannot prove this migration created the destination.
    conn.execute(
        "UPDATE journal SET created_target = NULL WHERE created_target = 1 AND state != 'done'"
    )


def _to_v5(conn: sqlite3.Connection) -> None:
    """Journal the destination version the migration installed (undo checks it)."""
    conn.execute("ALTER TABLE journal ADD COLUMN to_version TEXT")


def _to_v6(conn: sqlite3.Connection) -> None:
    """Create the GitHub release watch list and the cache of fetched releases."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS watched_repos("
        "repo TEXT PRIMARY KEY COLLATE NOCASE, "
        "name TEXT NOT NULL, "
        "version TEXT, "
        "seen TEXT, "
        "manager TEXT, "
        "package TEXT, "
        "path TEXT, "
        "prereleases INTEGER NOT NULL DEFAULT 0)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS release_cache("
        "repo TEXT PRIMARY KEY COLLATE NOCASE, "
        "checked TEXT NOT NULL, "
        "releases TEXT NOT NULL)"
    )


def _to_v7(conn: sqlite3.Connection) -> None:
    """Repositories found by detection are on the list by default and can be ignored."""
    conn.execute("ALTER TABLE watched_repos ADD COLUMN auto INTEGER NOT NULL DEFAULT 0")
    conn.execute("ALTER TABLE watched_repos ADD COLUMN ignored INTEGER NOT NULL DEFAULT 0")
    conn.execute("DELETE FROM release_cache")  # fetched before assets were kept


def _to_v8(conn: sqlite3.Connection) -> None:
    """Let detection drop entries it once suggested, such as packages of an apt repository."""
    conn.execute("UPDATE watched_repos SET auto = 1 WHERE manager IS NOT NULL OR path IS NOT NULL")


def _to_v9(conn: sqlite3.Connection) -> None:
    conn.execute("ALTER TABLE watched_repos ADD COLUMN file_id TEXT")


_MIGRATIONS: tuple[Callable[[sqlite3.Connection], None], ...] = (
    _to_v1,
    _to_v2,
    _to_v3,
    _to_v4,
    _to_v5,
    _to_v6,
    _to_v7,
    _to_v8,
    _to_v9,
)


class LockBusy(RuntimeError):
    """Another process holds the lock (a migration or undo of the same tool is running)."""


@contextmanager
def tool_lock(tool: str, path: Path | None = None) -> Generator[None]:
    """Hold an exclusive, non-blocking lock for one tool next to the store at `path`.

    Raises LockBusy if another process (or another open of the lock in this process)
    holds it. The lock file is kept; the kernel releases the lock when the file closes,
    so a crashed holder never leaves a stale lock behind.
    """
    if _LOCK_NAME_RE.fullmatch(tool) is None or ".." in tool:
        raise ValueError(f"invalid tool name for a lock: {tool!r}")
    lock_dir = db_path(path).parent / "locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_dir / f"{tool}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LockBusy(f"a migration or undo of {tool} is already running") from exc
        yield
    finally:
        os.close(fd)


def _read_user_version(conn: sqlite3.Connection) -> int:
    """Read and validate SQLite's `PRAGMA user_version`."""
    row = cast(tuple[int], conn.execute("PRAGMA user_version").fetchone())
    version = row[0]
    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"Database schema version {version} was written by a newer overpkg "
            f"(supported up to {SCHEMA_VERSION})."
        )
    if version < 0:
        raise RuntimeError(f"Invalid database schema version: {version}")
    return version


def _migrate(conn: sqlite3.Connection) -> None:
    """Apply ordered schema migrations from the DB's user_version up to SCHEMA_VERSION.

    Runs the entire upgrade in one explicit IMMEDIATE write transaction so DDL
    statements (such as ALTER TABLE) and PRAGMA user_version commit or roll back
    atomically.
    """
    if _read_user_version(conn) == SCHEMA_VERSION:
        return
    prev_isolation = conn.isolation_level
    conn.isolation_level = None
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            version = _read_user_version(conn)
            pending = _MIGRATIONS[version:]
            if pending:
                for step in pending:
                    step(conn)
                conn.execute(f"PRAGMA user_version={version + len(pending)}")
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = prev_isolation


def steps_to_json(steps: Sequence[Step]) -> str:
    """Serialize steps as a strict JSON array of step objects."""
    payload = [
        {
            "manager": step.manager,
            "op": step.op,
            "name": step.name,
            "version": step.version,
            "scope": step.scope.value,
            "needs_root": step.needs_root,
            "reversible": step.reversible,
        }
        for step in steps
    ]
    return json.dumps(payload)


def steps_from_json(text: str) -> tuple[Step, ...]:
    """Parse and strictly validate a JSON array of serialized steps."""
    raw: object = json.loads(text)
    if not isinstance(raw, list):
        raise ValueError("steps JSON must be a list")
    items = cast(list[object], raw)
    return tuple(_parse_step(item) for item in items)


def _parse_step(item: object) -> Step:
    """Validate and convert one decoded JSON step object into a Step."""
    if not isinstance(item, dict):
        raise ValueError("each step must be a JSON object")
    obj = cast(dict[str, object], item)
    if obj.keys() != _STEP_KEYS:
        raise ValueError(f"step keys must be {sorted(_STEP_KEYS)}, got {sorted(obj.keys())}")

    manager = _require_str(obj["manager"], "manager")
    op = _parse_op(obj["op"])
    name = _require_str(obj["name"], "name")
    version = _require_optional_str(obj["version"], "version")
    scope = _parse_scope(obj["scope"])
    needs_root = _require_bool(obj["needs_root"], "needs_root")
    reversible = _require_bool(obj["reversible"], "reversible")
    return Step(
        manager=manager,
        op=op,
        name=name,
        version=version,
        scope=scope,
        needs_root=needs_root,
        reversible=reversible,
    )


def _require_str(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"step field {field!r} must be a string")
    return value


def _require_optional_str(value: object, field: str) -> str | None:
    if value is not None and not isinstance(value, str):
        raise ValueError(f"step field {field!r} must be a string or null")
    return value


def _require_bool(value: object, field: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"step field {field!r} must be a boolean")
    return value


def _parse_op(value: object) -> Op:
    if not isinstance(value, str) or value not in _VALID_OPS:
        raise ValueError(f"invalid step op: {value!r}")
    return cast(Op, value)


def _parse_scope(value: object) -> Scope:
    if not isinstance(value, str):
        raise ValueError(f"step field 'scope' must be a string, got {type(value).__name__}")
    return Scope(value)


def _parse_state(value: object) -> MigrationState:
    if not isinstance(value, str) or value not in _VALID_STATES:
        raise ValueError(f"invalid migration state: {value!r}")
    return cast(MigrationState, value)


def _row_to_entry(raw: object) -> JournalEntry:
    """Decode a database row from the journal table into a JournalEntry."""
    (
        entry_id,
        created,
        tool,
        from_manager,
        from_name,
        from_version,
        to_manager,
        to_name,
        state,
        steps_done,
        error,
        pending,
        created_target,
        from_scope,
        from_arch,
        from_branch,
        from_source,
        to_version,
    ) = cast(_JournalRow, raw)
    pending_steps = steps_from_json(pending) if pending is not None else ()
    if len(pending_steps) > 1:
        raise ValueError("journal 'pending' holds more than one step")
    return JournalEntry(
        id=entry_id,
        created=created,
        tool=tool,
        from_manager=from_manager,
        from_name=from_name,
        from_version=from_version,
        to_manager=to_manager,
        to_name=to_name,
        state=_parse_state(state),
        steps_done=steps_from_json(steps_done),
        error=error,
        pending=pending_steps[0] if pending_steps else None,
        created_target=None if created_target is None else bool(created_target),
        from_scope=None if from_scope is None else _parse_scope(from_scope),
        from_arch=from_arch,
        from_branch=from_branch,
        from_source=from_source,
        to_version=to_version,
    )


def journal_add(
    conn: sqlite3.Connection,
    *,
    tool: str,
    from_manager: str,
    from_name: str,
    from_version: str,
    to_manager: str,
    to_name: str,
    state: MigrationState = "planned",
    created: str | None = None,
    created_target: bool | None = None,
    from_scope: Scope | None = None,
    from_arch: str | None = None,
    from_branch: str | None = None,
    from_source: str | None = None,
    to_version: str | None = None,
) -> int:
    """Insert a new migration journal entry and return its row id."""
    validated_state = _parse_state(state)
    timestamp = created if created is not None else datetime.now(UTC).isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO journal("
        "created, tool, from_manager, from_name, from_version, to_manager, to_name, state, "
        "created_target, from_scope, from_arch, from_branch, from_source, to_version) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            timestamp,
            tool,
            from_manager,
            from_name,
            from_version,
            to_manager,
            to_name,
            validated_state,
            None if created_target is None else int(created_target),
            None if from_scope is None else from_scope.value,
            from_arch,
            from_branch,
            from_source,
            to_version,
        ),
    )
    conn.commit()
    if cur.lastrowid is None:
        raise RuntimeError("INSERT into journal did not produce a row id")
    return cur.lastrowid


def journal_set_created_target(
    conn: sqlite3.Connection,
    entry_id: int,
    created_target: bool,
    to_version: str | None = None,
) -> None:
    """Record whether this migration created the destination package and its observed version."""
    cur = conn.execute(
        "UPDATE journal SET created_target = ?, to_version = ? WHERE id = ?",
        (int(created_target), to_version, entry_id),
    )
    conn.commit()
    if cur.rowcount == 0:
        raise KeyError(entry_id)


def journal_update(
    conn: sqlite3.Connection,
    entry_id: int,
    *,
    state: MigrationState,
    steps_done: Sequence[Step] | None = None,
    error: str | None = None,
    pending: Step | None = None,
) -> None:
    """Update a journal entry's state, error and pending step in one transaction.

    `steps_done` is left unchanged when None. `pending` is always written: None clears it,
    so every update states exactly which step (if any) is in flight.
    """
    validated_state = _parse_state(state)
    pending_json = steps_to_json((pending,)) if pending is not None else None
    if steps_done is None:
        cur = conn.execute(
            "UPDATE journal SET state = ?, error = ?, pending = ? WHERE id = ?",
            (validated_state, error, pending_json, entry_id),
        )
    else:
        cur = conn.execute(
            "UPDATE journal SET state = ?, steps_done = ?, error = ?, pending = ? WHERE id = ?",
            (validated_state, steps_to_json(steps_done), error, pending_json, entry_id),
        )
    conn.commit()
    if cur.rowcount == 0:
        raise KeyError(entry_id)


def journal_get(conn: sqlite3.Connection, entry_id: int) -> JournalEntry:
    """Fetch a single journal entry by id, raising KeyError if missing."""
    raw: object = conn.execute(
        f"SELECT {_JOURNAL_COLUMNS} FROM journal WHERE id = ?",
        (entry_id,),
    ).fetchone()
    if raw is None:
        raise KeyError(entry_id)
    return _row_to_entry(raw)


def journal_list(conn: sqlite3.Connection, limit: int = 50) -> list[JournalEntry]:
    """Return journal entries newest first (highest id first), up to limit."""
    rows = cast(
        list[object],
        conn.execute(
            f"SELECT {_JOURNAL_COLUMNS} FROM journal ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall(),
    )
    return [_row_to_entry(row) for row in rows]


# --- GitHub release watch list ---------------------------------------------------------

type _WatchRow = tuple[
    str, str, str | None, str | None, str | None, str | None, str | None, int, int, int, str | None
]


def watch_put(conn: sqlite3.Connection, watch: WatchedRepo) -> None:
    """Add `watch`, replacing an existing entry for the same repository."""
    conn.execute(
        "INSERT OR REPLACE INTO watched_repos("
        "repo, name, version, seen, manager, package, path, prereleases, auto, ignored, file_id) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            watch.repo,
            watch.name,
            watch.version,
            watch.seen,
            watch.manager,
            watch.package,
            None if watch.path is None else str(watch.path),
            int(watch.prereleases),
            int(watch.auto),
            int(watch.ignored),
            watch.file_id,
        ),
    )
    conn.commit()


def watch_list(conn: sqlite3.Connection) -> list[WatchedRepo]:
    """Every repository on the list, ignored ones included, by name."""
    rows = cast(
        list[_WatchRow],
        conn.execute(
            "SELECT repo, name, version, seen, manager, package, path, prereleases, "
            "auto, ignored, file_id FROM watched_repos "
            "ORDER BY name COLLATE NOCASE, repo COLLATE NOCASE"
        ).fetchall(),
    )
    return [
        WatchedRepo(
            repo,
            name,
            version,
            seen,
            manager,
            package,
            Path(path) if path else None,
            bool(pre),
            bool(auto),
            bool(ignored),
            file_id,
        )
        for repo, name, version, seen, manager, package, path, pre, auto, ignored, file_id in rows
    ]


def watch_remove(conn: sqlite3.Connection, repo: str) -> bool:
    """Drop a repository and its cached releases. False when it was not watched."""
    cur = conn.execute("DELETE FROM watched_repos WHERE repo = ?", (repo,))
    conn.execute("DELETE FROM release_cache WHERE repo = ?", (repo,))
    conn.commit()
    return cur.rowcount > 0


def release_cache_put(
    conn: sqlite3.Connection, repo: str, releases: Sequence[Release], checked: datetime
) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO release_cache(repo, checked, releases) VALUES (?, ?, ?)",
        (
            repo,
            checked.isoformat(timespec="seconds"),
            json.dumps([asdict(r) for r in releases]),
        ),
    )
    conn.commit()


def release_cache_get(conn: sqlite3.Connection, repo: str) -> tuple[datetime, list[Release]] | None:
    """When `repo` was last fetched and what it returned, or None. Unreadable rows are None."""
    row = cast(
        tuple[str, str] | None,
        conn.execute(
            "SELECT checked, releases FROM release_cache WHERE repo = ?", (repo,)
        ).fetchone(),
    )
    if row is None:
        return None
    try:
        items = cast(list[dict[str, Any]], json.loads(row[1]))
        return datetime.fromisoformat(row[0]), [_release(item) for item in items]
    except (ValueError, TypeError, KeyError):
        return None  # only a cache: fetch again


def _release(item: dict[str, Any]) -> Release:
    assets = cast(list[dict[str, Any]], item.pop("assets"))
    return Release(**item, assets=tuple(ReleaseAsset(**a) for a in assets))
