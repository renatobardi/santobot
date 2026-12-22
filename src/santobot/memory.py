"""Per-agent memory with full-text search (FTS5, no embeddings).

Every query is scoped by ``agent_id``: one agent never sees another's memories.
"""

from __future__ import annotations

import builtins
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime

from santobot.db import Database
from santobot.redact import redact
from santobot.timeutil import to_iso, utcnow

_MAX_CONTENT = 10_000
_TAG = re.compile(r"[a-z0-9_-]+")


@dataclass(frozen=True)
class Memory:
    id: int
    agent_id: str
    content: str
    tags: tuple[str, ...]
    created_at: str


def _memory(row: sqlite3.Row) -> Memory:
    return Memory(
        row["id"], row["agent_id"], row["content"], tuple(row["tags"].split()), row["created_at"]
    )


class MemoryStore:
    def __init__(self, db: Database, *, now: Callable[[], datetime] = utcnow) -> None:
        self._db = db
        self._now = now

    def remember(self, agent_id: str, content: str, tags: Iterable[str] = ()) -> Memory:
        if not content.strip():
            raise ValueError("memory content is empty")
        if len(content) > _MAX_CONTENT:
            raise ValueError(f"memory content exceeds {_MAX_CONTENT} characters")
        content = redact(content)
        clean = dict.fromkeys(t for tag in tags if _TAG.fullmatch(t := tag.strip().lower()))
        created_at = to_iso(self._now())
        row_id = self._db.execute(
            "INSERT INTO memories(agent_id, content, tags, created_at) VALUES (?, ?, ?, ?)",
            (agent_id, content, " ".join(clean), created_at),
        ).lastrowid
        assert row_id is not None  # an INSERT always sets it
        return Memory(row_id, agent_id, content, tuple(clean), created_at)

    def search(self, agent_id: str, query: str, limit: int = 10) -> list[Memory]:
        # Each word becomes a quoted FTS5 string, so no user input is ever query syntax.
        words = unicodedata.normalize("NFC", query.replace("\x00", " ")).split()
        terms = [
            '"' + word.replace('"', '""') + '"' for word in words if any(map(str.isalnum, word))
        ]
        if not terms:
            return []
        return self._match(agent_id, " ".join(terms), limit) or self._match(
            agent_id, " OR ".join(terms), limit
        )

    def _match(self, agent_id: str, expression: str, limit: int) -> builtins.list[Memory]:
        rows = self._db.query(
            "SELECT m.* FROM memories_fts JOIN memories m ON m.id = memories_fts.rowid "
            "WHERE memories_fts MATCH ? AND m.agent_id = ? "
            "ORDER BY bm25(memories_fts), m.id DESC LIMIT ?",
            (expression, agent_id, limit),
        )
        return [_memory(row) for row in rows]

    def forget(self, agent_id: str, memory_id: int) -> bool:
        cursor = self._db.execute(
            "DELETE FROM memories WHERE id = ? AND agent_id = ?", (memory_id, agent_id)
        )
        return cursor.rowcount == 1

    def list(self, agent_id: str, limit: int = 50) -> list[Memory]:
        rows = self._db.query(
            "SELECT * FROM memories WHERE agent_id = ? ORDER BY id DESC LIMIT ?",
            (agent_id, limit),
        )
        return [_memory(row) for row in rows]
