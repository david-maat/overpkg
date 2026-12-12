from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

import pytest

from overpkg.core import store
from overpkg.core.models import Scope, Step


def _step_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "manager": "cargo",
        "op": "install",
        "name": "ripgrep",
        "version": "14.1.0",
        "scope": "user",
        "needs_root": False,
        "reversible": True,
    }
    base.update(overrides)
    return base


def test_fresh_db_reaches_current_version_with_journal_table(tmp_path: Path) -> None:
    db_path = tmp_path / "fresh.sqlite3"
    conn = store.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "journal" in tables
    finally:
        conn.close()


def test_migrate_from_v1_and_idempotent_reconnect(tmp_path: Path) -> None:
    db_path = tmp_path / "v1.sqlite3"
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA user_version=1")
    raw.commit()
    raw.close()

    conn1 = store.connect(db_path)
    try:
        assert conn1.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        entry_id = store.journal_add(
            conn1,
            tool="ripgrep",
            from_manager="apt",
            from_name="ripgrep",
            from_version="13.0.0",
            to_manager="cargo",
            to_name="ripgrep",
        )
    finally:
        conn1.close()

    conn2 = store.connect(db_path)
    try:
        assert conn2.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        entry = store.journal_get(conn2, entry_id)
        assert entry.tool == "ripgrep"
    finally:
        conn2.close()


def test_newer_schema_version_raises_runtime_error(tmp_path: Path) -> None:
    db_path = tmp_path / "future.sqlite3"
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA user_version=99")
    raw.commit()
    raw.close()

    with pytest.raises(RuntimeError, match="newer overpkg"):
        store.connect(db_path)


def test_journal_add_and_get_round_trip(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "journal.sqlite3")
    try:
        entry_id = store.journal_add(
            conn,
            tool="fd",
            from_manager="apt",
            from_name="fd-find",
            from_version="9.0.0",
            to_manager="cargo",
            to_name="fd-find",
        )
        entry = store.journal_get(conn, entry_id)
        assert entry.id == entry_id
        assert entry.tool == "fd"
        assert entry.from_manager == "apt"
        assert entry.from_name == "fd-find"
        assert entry.from_version == "9.0.0"
        assert entry.to_manager == "cargo"
        assert entry.to_name == "fd-find"
        assert entry.state == "planned"
        assert entry.steps_done == ()
        assert entry.error is None

        parsed_created = datetime.fromisoformat(entry.created)
        assert parsed_created.tzinfo is not None
    finally:
        conn.close()


def test_journal_update_steps_and_error(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "update.sqlite3")
    try:
        entry_id = store.journal_add(
            conn,
            tool="ripgrep",
            from_manager="apt",
            from_name="ripgrep",
            from_version="13.0.0",
            to_manager="cargo",
            to_name="ripgrep",
        )
        steps = (
            Step(
                manager="cargo",
                op="install",
                name="ripgrep",
                version=None,
                scope=Scope.USER,
                needs_root=False,
                reversible=True,
            ),
            Step(
                manager="apt",
                op="remove",
                name="ripgrep",
                version="13.0.0",
                scope=Scope.SYSTEM,
                needs_root=True,
                reversible=False,
            ),
        )

        store.journal_update(
            conn,
            entry_id,
            state="failed",
            steps_done=steps,
            error="smoke test failed",
        )
        after_fail = store.journal_get(conn, entry_id)
        assert after_fail.state == "failed"
        assert after_fail.steps_done == steps
        assert after_fail.error == "smoke test failed"

        store.journal_update(conn, entry_id, state="done", steps_done=None, error=None)
        after_clear = store.journal_get(conn, entry_id)
        assert after_clear.state == "done"
        assert after_clear.steps_done == steps
        assert after_clear.error is None
    finally:
        conn.close()


def test_journal_missing_id_raises_key_error(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "missing.sqlite3")
    try:
        with pytest.raises(KeyError):
            store.journal_get(conn, 404)
        with pytest.raises(KeyError):
            store.journal_update(conn, 404, state="running")
    finally:
        conn.close()


def test_journal_list_newest_first_and_limit(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "list.sqlite3")
    try:
        ids = [
            store.journal_add(
                conn,
                tool=f"tool-{i}",
                from_manager="apt",
                from_name=f"pkg-{i}",
                from_version="1.0",
                to_manager="cargo",
                to_name=f"pkg-{i}",
            )
            for i in range(5)
        ]

        all_entries = store.journal_list(conn)
        assert [entry.id for entry in all_entries] == list(reversed(ids))

        limited = store.journal_list(conn, limit=2)
        assert [entry.id for entry in limited] == [ids[-1], ids[-2]]
    finally:
        conn.close()


def test_invalid_state_in_db_raises_value_error(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "badstate.sqlite3")
    try:
        conn.execute(
            "INSERT INTO journal("
            "created, tool, from_manager, from_name, from_version, to_manager, to_name, state"
            ") VALUES ('2026-01-01T00:00:00+00:00', 'rg', 'apt', 'ripgrep', '1', "
            "'cargo', 'ripgrep', 'bogus')"
        )
        conn.commit()
        with pytest.raises(ValueError, match="state"):
            store.journal_get(conn, 1)
    finally:
        conn.close()


@pytest.mark.parametrize(
    "payload",
    [
        json.dumps([_step_dict(extra="nope")]),
        json.dumps([{k: v for k, v in _step_dict().items() if k != "reversible"}]),
        json.dumps([_step_dict(op="purge")]),
        json.dumps([_step_dict(scope="global")]),
        json.dumps([_step_dict(needs_root="yes")]),
        json.dumps([_step_dict(needs_root=1)]),
        json.dumps([_step_dict(reversible="no")]),
        json.dumps([_step_dict(manager=123)]),
        json.dumps([_step_dict(name=None)]),
        json.dumps([_step_dict(version=123)]),
        json.dumps(_step_dict()),
        json.dumps(["not-a-dict"]),
    ],
)
def test_steps_from_json_rejects_invalid_payloads(payload: str) -> None:
    with pytest.raises(ValueError):
        store.steps_from_json(payload)


# --- schema v3: pending step, created_target, tool lock ------------------------------


def _v2_db_with_row(db_path: Path) -> None:
    """A journal as schema v2 wrote it (no pending/created_target columns)."""
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA user_version=1")
    store._to_v2(raw)  # pyright: ignore[reportPrivateUsage]
    raw.execute(
        "INSERT INTO journal(created, tool, from_manager, from_name, from_version, "
        "to_manager, to_name, state, steps_done) VALUES "
        "('2026-01-01T00:00:00+00:00', 'ripgrep', 'apt', 'ripgrep', '13.0', "
        "'cargo', 'ripgrep', 'done', '[]')"
    )
    raw.execute("PRAGMA user_version=2")
    raw.commit()
    raw.close()


def test_v2_journal_migrates_to_current_with_unknown_fields(tmp_path: Path) -> None:
    db_path = tmp_path / "v2.sqlite3"
    _v2_db_with_row(db_path)
    conn = store.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        (entry,) = store.journal_list(conn)
        assert entry.state == "done"
        assert entry.pending is None
        assert entry.created_target is None
        assert entry.from_scope is None
        assert entry.from_arch is None
        assert entry.from_branch is None
        assert entry.from_source is None
        assert entry.to_version is None
    finally:
        conn.close()


def _v3_db_with_rows(db_path: Path, rows: list[tuple[str, int | None]]) -> None:
    """A journal as schema v3 wrote it (with pending and created_target columns)."""
    raw = sqlite3.connect(db_path)
    raw.execute("PRAGMA user_version=1")
    store._to_v2(raw)  # pyright: ignore[reportPrivateUsage]
    store._to_v3(raw)  # pyright: ignore[reportPrivateUsage]
    for state, created_target in rows:
        raw.execute(
            "INSERT INTO journal(created, tool, from_manager, from_name, from_version, "
            "to_manager, to_name, state, steps_done, created_target) VALUES "
            "('2026-01-01T00:00:00+00:00', 'ripgrep', 'apt', 'ripgrep', '13.0', "
            "'cargo', 'ripgrep', ?, '[]', ?)",
            (state, created_target),
        )
    raw.execute("PRAGMA user_version=3")
    raw.commit()
    raw.close()


def test_v3_upgrade_clears_unverifiable_created_target_flags(tmp_path: Path) -> None:
    """Upgrading from v3 resets created_target=1 to None on non-done rows only."""
    db_path = tmp_path / "v3.sqlite3"
    _v3_db_with_rows(
        db_path,
        [
            ("done", 1),
            ("running", 1),
            ("failed", 1),
            ("planned", 1),
            ("rolled-back", 1),
            ("running", 0),
            ("done", None),
        ],
    )
    conn = store.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        entries = list(reversed(store.journal_list(conn)))
        assert [(e.state, e.created_target, e.to_version) for e in entries] == [
            ("done", True, None),
            ("running", None, None),
            ("failed", None, None),
            ("planned", None, None),
            ("rolled-back", None, None),
            ("running", False, None),
            ("done", None, None),
        ]
    finally:
        conn.close()


def test_atomic_schema_upgrade_rolls_back_ddl_on_fault(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failure mid-migration leaves user_version and columns unchanged so retry works."""
    db_path = tmp_path / "fault.sqlite3"
    _v2_db_with_row(db_path)

    def _faulty_v3(conn: sqlite3.Connection) -> None:
        conn.execute("ALTER TABLE journal ADD COLUMN pending TEXT")
        conn.execute("ALTER TABLE no_such_table ADD COLUMN created_target INTEGER")

    monkeypatch.setattr(
        store,
        "_MIGRATIONS",
        (
            store._to_v1,  # pyright: ignore[reportPrivateUsage]
            store._to_v2,  # pyright: ignore[reportPrivateUsage]
            _faulty_v3,
            store._to_v4,  # pyright: ignore[reportPrivateUsage]
        ),
    )
    with pytest.raises(sqlite3.OperationalError):
        store.connect(db_path)

    raw = sqlite3.connect(db_path)
    try:
        assert raw.execute("PRAGMA user_version").fetchone() == (2,)
        cols = {row[1] for row in raw.execute("PRAGMA table_info(journal)").fetchall()}
        assert "pending" not in cols
        assert "created_target" not in cols
    finally:
        raw.close()

    monkeypatch.undo()
    conn = store.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone() == (store.SCHEMA_VERSION,)
        assert conn.isolation_level == ""
        (entry,) = store.journal_list(conn)
        assert entry.tool == "ripgrep"
    finally:
        conn.close()


def test_source_identity_and_set_created_target_round_trip(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "v4.sqlite3")
    try:
        entry_id = store.journal_add(
            conn,
            tool="ripgrep",
            from_manager="apt",
            from_name="ripgrep",
            from_version="13.0",
            to_manager="cargo",
            to_name="ripgrep",
            created_target=False,
            from_scope=Scope.SYSTEM,
            from_arch="amd64",
            from_branch="stable",
            from_source="/home/user/.config/mise/config.toml",
        )
        entry = store.journal_get(conn, entry_id)
        assert entry.created_target is False
        assert entry.from_scope is Scope.SYSTEM
        assert entry.from_arch == "amd64"
        assert entry.from_branch == "stable"
        assert entry.from_source == "/home/user/.config/mise/config.toml"
        assert entry.to_version is None

        store.journal_set_created_target(conn, entry_id, True, to_version="14.1.0")
        updated = store.journal_get(conn, entry_id)
        assert updated.created_target is True
        assert updated.to_version == "14.1.0"
        assert store.journal_list(conn) == [updated]

        with pytest.raises(KeyError):
            store.journal_set_created_target(conn, 404, True)
    finally:
        conn.close()


def test_pending_step_and_created_target_round_trip(tmp_path: Path) -> None:
    conn = store.connect(tmp_path / "db.sqlite3")
    try:
        entry_id = store.journal_add(
            conn,
            tool="ripgrep",
            from_manager="apt",
            from_name="ripgrep",
            from_version="13.0",
            to_manager="cargo",
            to_name="ripgrep",
            created_target=True,
        )
        step = Step("apt", "remove", "ripgrep", None, Scope.SYSTEM, True)
        store.journal_update(conn, entry_id, state="running", steps_done=(), pending=step)
        entry = store.journal_get(conn, entry_id)
        assert entry.pending == step
        assert entry.created_target is True
        # Every update states the pending step; omitting it clears it.
        store.journal_update(conn, entry_id, state="running", steps_done=(step,))
        entry = store.journal_get(conn, entry_id)
        assert entry.pending is None and entry.steps_done == (step,)
        assert entry.created_target is True
    finally:
        conn.close()


def test_tool_lock_is_exclusive_and_released(tmp_path: Path) -> None:
    db = tmp_path / "db.sqlite3"
    with store.tool_lock("ripgrep", db):
        with (
            pytest.raises(store.LockBusy, match="already running"),
            store.tool_lock("ripgrep", db),
        ):
            pass
        with store.tool_lock("fd", db):  # other tools are independent
            pass
    with store.tool_lock("ripgrep", db):  # released on exit
        pass


@pytest.mark.parametrize("name", ["", "../x", "a/b", ".hidden"])
def test_tool_lock_rejects_unsafe_names(tmp_path: Path, name: str) -> None:
    with (
        pytest.raises(ValueError, match="invalid tool name"),
        store.tool_lock(name, tmp_path / "db.sqlite3"),
    ):
        pass


def test_v4_journal_gains_to_version(tmp_path):
    """A journal created at schema v4 (before to_version existed) is upgraded and listable."""
    import sqlite3

    db = tmp_path / "v4.sqlite3"
    conn = sqlite3.connect(db)
    for step in store._MIGRATIONS[:4]:  # pyright: ignore[reportPrivateUsage]
        step(conn)
    conn.execute("PRAGMA user_version=4")
    conn.commit()
    conn.close()
    with closing(store.connect(db)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == store.SCHEMA_VERSION
        assert store.journal_list(conn, 10) == []
