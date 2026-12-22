"""SQLite access: one connection, WAL, foreign keys on, forward-only migrations.

SQLite is the source of truth for the whole app. Calls are synchronous on purpose:
this is a single-user local process and every statement is sub-millisecond, so the
simplicity beats an async driver. A lock serialises access across threads.
"""

from __future__ import annotations

import re
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
_MIGRATION_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")

Params = Sequence[Any] | dict[str, Any]


class MigrationError(RuntimeError):
    """The schema could not be brought to the version this code expects."""


@dataclass(frozen=True)
class Migration:
    version: int
    path: Path


def available_migrations(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for path in directory.iterdir():
        match = _MIGRATION_NAME.match(path.name)
        if match:
            found.append(Migration(int(match.group(1)), path))
    return sorted(found, key=lambda m: m.version)


class Database:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self._lock = threading.RLock()
        self._depth = 0

    @classmethod
    def open(cls, path: Path | str, *, migrations_dir: Path = MIGRATIONS_DIR) -> Database:
        """Open (creating if needed) the database at ``path`` and migrate it."""
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: we issue BEGIN/COMMIT ourselves so DDL is transactional.
        conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA busy_timeout = 5000")
        database = cls(conn)
        try:
            database._migrate(migrations_dir)
        except BaseException:
            conn.close()
            raise
        return database

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def schema_version(self) -> int:
        return int(self.query_one("PRAGMA user_version")[0])

    def execute(self, sql: str, params: Params = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def query(self, sql: str, params: Params = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    def query_one(self, sql: str, params: Params = ()) -> sqlite3.Row:
        """Return the single expected row; raises LookupError when there is none."""
        row = self.query_opt(sql, params)
        if row is None:
            raise LookupError(f"no row for: {sql}")
        return row

    def query_opt(self, sql: str, params: Params = ()) -> sqlite3.Row | None:
        with self._lock:
            row: sqlite3.Row | None = self._conn.execute(sql, params).fetchone()
            return row

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Atomic block. Nested use joins the outer transaction."""
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self._conn.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")
            finally:
                self._depth = 0

    def _migrate(self, directory: Path) -> None:
        migrations = available_migrations(directory)
        latest = migrations[-1].version if migrations else 0
        current = self.schema_version()
        if current > latest:
            raise MigrationError(
                f"database schema v{current} is newer than this SantoBot (v{latest}); "
                "upgrade SantoBot instead of downgrading the data"
            )
        for migration in migrations:
            if migration.version <= current:
                continue
            script = migration.path.read_text(encoding="utf-8")
            try:
                self._conn.executescript(
                    f"BEGIN IMMEDIATE;\n{script}\n"
                    f"PRAGMA user_version = {migration.version};\nCOMMIT;"
                )
            except sqlite3.Error as exc:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise MigrationError(f"migration {migration.path.name} failed: {exc}") from exc
