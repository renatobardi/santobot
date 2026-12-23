from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from santobot.db import Database, MigrationError, available_migrations


def table_names(db: Database) -> set[str]:
    rows = db.query("SELECT name FROM sqlite_master WHERE type IN ('table', 'view')")
    return {row["name"] for row in rows}


def test_open_creates_core_tables(db: Database) -> None:
    assert {"agents", "sessions", "events"} <= table_names(db)


def test_open_applies_every_migration_and_records_version(db: Database) -> None:
    latest = available_migrations()[-1].version
    assert db.schema_version() == latest


def test_migrations_are_numbered_contiguously_from_one() -> None:
    versions = [m.version for m in available_migrations()]
    assert versions == list(range(1, len(versions) + 1))


def test_reopen_is_idempotent_and_keeps_data(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    first = Database.open(path)
    first.execute(
        "INSERT INTO agents (id, name, workspace, created_at) VALUES (?, ?, ?, ?)",
        ("a1", "Agent One", "/tmp/ws", "2026-01-01T00:00:00+00:00"),
    )
    first.close()

    second = Database.open(path)
    try:
        assert second.query_one("SELECT name FROM agents WHERE id = 'a1'")["name"] == "Agent One"
    finally:
        second.close()


def test_refuses_database_newer_than_the_code(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    Database.open(path).close()
    raw = sqlite3.connect(path)
    raw.execute("PRAGMA user_version = 9999")
    raw.commit()
    raw.close()

    with pytest.raises(MigrationError, match="newer"):
        Database.open(path)


def test_foreign_keys_are_enforced(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO sessions (agent_id, provider_session_id, created_at, last_used_at)"
            " VALUES ('missing', 's', 't', 't')"
        )


def test_agent_permission_mode_is_constrained(db: Database) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO agents (id, name, workspace, permission_mode, created_at)"
            " VALUES ('a', 'A', '/w', 'yolo', 't')"
        )


def test_agent_defaults_to_ask_mode(db: Database) -> None:
    db.execute("INSERT INTO agents (id, name, workspace, created_at) VALUES ('a', 'A', '/w', 't')")
    assert db.query_one("SELECT permission_mode FROM agents")["permission_mode"] == "ask"


def test_events_survive_agent_deletion(db: Database) -> None:
    db.execute("INSERT INTO agents (id, name, workspace, created_at) VALUES ('a', 'A', '/w', 't')")
    db.execute("INSERT INTO events (ts, agent_id, kind, payload) VALUES ('t', 'a', 'k', '{}')")
    db.execute("DELETE FROM agents WHERE id = 'a'")
    assert db.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 1


def test_transaction_rolls_back_on_error(db: Database) -> None:
    with pytest.raises(RuntimeError), db.transaction():
        db.execute(
            "INSERT INTO agents (id, name, workspace, created_at) VALUES ('a', 'A', '/w', 't')"
        )
        raise RuntimeError("boom")
    assert db.query("SELECT id FROM agents") == []


def test_failed_migration_leaves_previous_version(tmp_path: Path) -> None:
    good = tmp_path / "0001_ok.sql"
    good.write_text("CREATE TABLE ok (id INTEGER);")
    bad = tmp_path / "0002_bad.sql"
    bad.write_text("CREATE TABLE half (id INTEGER); THIS IS NOT SQL;")

    with pytest.raises(MigrationError):
        Database.open(tmp_path / "s.db", migrations_dir=tmp_path)

    raw = sqlite3.connect(tmp_path / "s.db")
    try:
        assert raw.execute("PRAGMA user_version").fetchone()[0] == 1
        names = {r[0] for r in raw.execute("SELECT name FROM sqlite_master")}
        assert "ok" in names and "half" not in names
    finally:
        raw.close()


def test_the_trigger_migration_keeps_routines_runs_and_the_id_counter(tmp_path: Path) -> None:
    before = tmp_path / "before"
    before.mkdir()
    for migration in available_migrations()[:5]:
        (before / migration.path.name).write_bytes(migration.path.read_bytes())
    old = Database.open(tmp_path / "s.db", migrations_dir=before)
    old.execute(
        "INSERT INTO agents(id, name, workspace, created_at) VALUES ('ana', 'ana', '/w', 'now')"
    )
    for name in ("kept", "deleted"):
        old.execute(
            "INSERT INTO routines(agent_id, name, prompt, schedule_kind, schedule_expr, "
            "created_at) VALUES ('ana', ?, 'p', 'interval', '1m', 'now')",
            (name,),
        )
    old.execute("INSERT INTO routine_runs(routine_id, status, started_at) VALUES (1, 'done', 'x')")
    old.execute("DELETE FROM routines WHERE name = 'deleted'")
    old.close()

    new = Database.open(tmp_path / "s.db")
    assert new.schema_version() == available_migrations()[-1].version
    assert [row["name"] for row in new.query("SELECT name FROM routines")] == ["kept"]
    [run] = new.query("SELECT routine_id, status, chain, origin FROM routine_runs")
    assert tuple(run) == (1, "done", 0, None)
    # A deleted routine's id never comes back: its webhook address must not be taken over.
    added = new.execute(
        "INSERT INTO routines(agent_id, name, prompt, schedule_kind, schedule_expr, created_at) "
        "VALUES ('ana', 'hook', 'p', 'webhook', '', 'now')"
    ).lastrowid
    assert added == 3
    new.close()


def test_a_database_of_the_followups_gets_the_notice_preferences_next(tmp_path: Path) -> None:
    versions = [migration.version for migration in available_migrations()]
    assert versions == list(range(1, len(versions) + 1))  # none twice: the second would be skipped
    before = tmp_path / "before"
    before.mkdir()
    for migration in available_migrations()[:7]:
        (before / migration.path.name).write_bytes(migration.path.read_bytes())
    Database.open(tmp_path / "s.db", migrations_dir=before).close()

    new = Database.open(tmp_path / "s.db")
    assert new.schema_version() == len(versions)
    assert new.query("SELECT proactive FROM agents") == []  # 0007
    assert new.query("SELECT kind FROM notices_off") == []  # 0008
    new.close()
