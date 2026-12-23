"""Persistent FIFO queue of turns: at most one running per agent, and it survives crashes."""

from __future__ import annotations

import builtins
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime

from santobot.db import Database
from santobot.redact import redact
from santobot.timeutil import to_iso, utcnow

MAX_ATTEMPTS = 3
_FINAL = ("done", "failed", "cancelled")


@dataclass(frozen=True)
class Task:
    id: int
    agent_id: str
    prompt: str
    source: str
    status: str
    attempts: int
    stop_reason: str | None
    result: str | None
    error: str | None
    work_item_id: int | None
    created_at: str
    started_at: str | None
    finished_at: str | None
    image: str | None  # id of a crop of the screen, see ``santobot.screen``


def _task(row: sqlite3.Row) -> Task:
    return Task(**dict(row))


class TaskQueue:
    def __init__(self, db: Database, *, now: Callable[[], datetime] = utcnow) -> None:
        self._db = db
        self._now = now

    def enqueue(
        self,
        agent_id: str,
        prompt: str,
        *,
        source: str = "user",
        work_item_id: int | None = None,
        image: str | None = None,
    ) -> Task:
        if not prompt.strip():
            raise ValueError("the prompt is blank")
        task_id = self._db.execute(
            "INSERT INTO tasks(agent_id, prompt, source, work_item_id, created_at, image) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (agent_id, prompt, source, work_item_id, self._timestamp(), image),
        ).lastrowid
        assert task_id is not None  # an INSERT always sets it
        return self.get(task_id)

    def get(self, task_id: int) -> Task:
        row = self._db.query_opt("SELECT * FROM tasks WHERE id = ?", (task_id,))
        if row is None:
            raise LookupError(f"no such task: {task_id}")
        return _task(row)

    def list(
        self,
        agent_id: str | None = None,
        *,
        statuses: Collection[str] | None = None,
        limit: int = 100,
    ) -> list[Task]:
        """Newest first."""
        where, params = ["1"], builtins.list[str | int]()
        if agent_id is not None:
            where.append("agent_id = ?")
            params.append(agent_id)
        if statuses is not None:
            where.append(f"status IN ({', '.join('?' * len(statuses))})")
            params.extend(statuses)
        rows = self._db.query(
            # Only fixed text and placeholders are interpolated; values are bound.
            f"SELECT * FROM tasks WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT ?",  # noqa: S608
            (*params, limit),
        )
        return [_task(row) for row in rows]

    def claim_next(self, agent_id: str) -> Task | None:
        """Start the agent's oldest queued task, unless it is paused or already busy."""
        with self._db.transaction():
            row = self._db.query_opt(
                "SELECT t.id FROM tasks t JOIN agents a ON a.id = t.agent_id "
                "WHERE t.agent_id = ? AND t.status = 'queued' AND a.queue_paused = 0 "
                "AND NOT EXISTS "
                "(SELECT 1 FROM tasks r WHERE r.agent_id = t.agent_id AND r.status = 'running') "
                "ORDER BY t.id LIMIT 1",
                (agent_id,),
            )
            if row is None:
                return None
            self._db.execute(
                "UPDATE tasks SET status = 'running', started_at = ?, attempts = attempts + 1 "
                "WHERE id = ?",
                (self._timestamp(), row["id"]),
            )
            return self.get(row["id"])

    def finish(
        self,
        task_id: int,
        *,
        status: str,
        stop_reason: str | None = None,
        result: str | None = None,
        error: str | None = None,
    ) -> Task:
        if status not in _FINAL:
            raise ValueError(f"not a final status: {status!r}")
        with self._db.transaction():
            # Only a turn needs the secrets a prompt may hold, and no other will run it.
            prompt = redact(self._running(task_id).prompt)
            self._db.execute(
                "UPDATE tasks SET status = ?, stop_reason = ?, result = ?, error = ?, "
                "prompt = ?, finished_at = ? WHERE id = ?",
                (status, stop_reason, result, error, prompt, self._timestamp(), task_id),
            )
            return self.get(task_id)

    def release(self, task_id: int, *, error: str) -> Task:
        """Give back a task whose turn was interrupted; it fails once out of attempts."""
        with self._db.transaction():
            if self._running(task_id).attempts >= MAX_ATTEMPTS:
                return self.finish(task_id, status="failed", error=error)
            self._db.execute(
                "UPDATE tasks SET status = 'queued', started_at = NULL, error = ? WHERE id = ?",
                (error, task_id),
            )
            return self.get(task_id)

    def cancel_queued(self, task_id: int) -> bool:
        with self._db.transaction():
            row = self._db.query_opt(
                "SELECT prompt FROM tasks WHERE id = ? AND status = 'queued'", (task_id,)
            )
            if row is None:
                return False
            self._db.execute(
                "UPDATE tasks SET status = 'cancelled', prompt = ?, finished_at = ? WHERE id = ?",
                (redact(row["prompt"]), self._timestamp(), task_id),
            )
            return True

    def cancel_queued_for_work_item(self, work_item_id: int, agent_id: str) -> builtins.list[Task]:
        """Cancel what the agent has not started yet for that work item, oldest first."""
        with self._db.transaction():
            rows = self._db.query(
                "SELECT id FROM tasks WHERE work_item_id = ? AND agent_id = ? "
                "AND status = 'queued' ORDER BY id",
                (work_item_id, agent_id),
            )
            return [self.get(row["id"]) for row in rows if self.cancel_queued(row["id"])]

    def recover_interrupted(self) -> builtins.list[Task]:
        """At startup: whatever is still 'running' was cut off when the process died."""
        with self._db.transaction():
            rows = self._db.query("SELECT id FROM tasks WHERE status = 'running' ORDER BY id")
            return [
                self.release(row["id"], error="Interrompida: o SantoBot parou durante a execução.")
                for row in rows
            ]

    def _running(self, task_id: int) -> Task:
        task = self.get(task_id)
        if task.status != "running":
            raise ValueError(f"task {task_id} is not running")
        return task

    def _timestamp(self) -> str:
        return to_iso(self._now())
