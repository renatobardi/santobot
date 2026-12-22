"""Scheduled routines. They only fire while the app is open: nothing is caught up.

A routine either joins the agent's normal queue, where anything that needs approval
waits for the human, or runs a one-shot ``devin -p`` that can approve nothing beyond
reading (and editing the workspace, when the routine is not read-only).
"""

from __future__ import annotations

import asyncio
import builtins
import contextlib
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

from santobot.agents import Agent, AgentStore
from santobot.audit import Audit
from santobot.db import Database
from santobot.providers.base import (
    FsDenied,
    PermissionDecision,
    PermissionRequest,
    ProviderEvent,
    ProviderTimeout,
)
from santobot.providers.print import PrintProvider
from santobot.schedule import ScheduleError, next_run, validate
from santobot.taskqueue import Task
from santobot.timeutil import to_iso, utcnow

_MAX_OUTPUT = 20_000
_INTERRUPTED = "interrompida: o app foi fechado"

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Routine:
    id: int
    agent_id: str
    name: str
    prompt: str
    schedule_kind: str
    schedule_expr: str
    runner: str
    read_only: bool
    timeout_s: int
    enabled: bool
    next_run_at: str | None
    last_run_at: str | None
    created_at: str


@dataclass(frozen=True)
class RoutineRun:
    id: int
    routine_id: int
    status: str
    task_id: int | None
    output: str | None
    started_at: str
    finished_at: str | None


# Runs one `devin -p` and returns its stdout; raises ProviderTimeout / ProviderError.
PrintRunner = Callable[[Routine, Agent], Awaitable[str]]


def _routine(row: sqlite3.Row) -> Routine:
    flags = {"read_only": bool(row["read_only"]), "enabled": bool(row["enabled"])}
    return Routine(**{**dict(row), **flags})


class RoutineStore:
    def __init__(self, db: Database, *, tz: tzinfo, now: Callable[[], datetime] = utcnow) -> None:
        self._db = db
        self._tz = tz
        self._now = now

    def create(
        self,
        agent_id: str,
        *,
        name: str,
        prompt: str,
        schedule_kind: str,
        schedule_expr: str,
        runner: str = "queue",
        read_only: bool = True,
        timeout_s: int = 600,
    ) -> Routine:
        validate(schedule_kind, schedule_expr)
        if not name.strip() or not prompt.strip():
            raise ValueError("a routine needs a name and a prompt")
        if runner not in ("queue", "print"):
            raise ValueError(f"unknown runner: {runner!r}")
        if timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if not self._db.query_opt("SELECT 1 FROM agents WHERE id = ?", (agent_id,)):
            raise LookupError(f"no such agent: {agent_id!r}")
        next_run_at = self._first_run(schedule_kind, schedule_expr)
        routine_id = self._db.execute(
            "INSERT INTO routines(agent_id, name, prompt, schedule_kind, schedule_expr, runner, "
            "read_only, timeout_s, next_run_at, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                agent_id,
                name.strip(),
                prompt,
                schedule_kind,
                schedule_expr,
                runner,
                int(read_only),
                timeout_s,
                next_run_at,
                to_iso(self._now()),
            ),
        ).lastrowid
        assert routine_id is not None  # an INSERT always sets it
        return self.get(routine_id)

    def get(self, routine_id: int) -> Routine:
        row = self._db.query_opt("SELECT * FROM routines WHERE id = ?", (routine_id,))
        if row is None:
            raise LookupError(f"no such routine: {routine_id}")
        return _routine(row)

    def list(self, agent_id: str | None = None) -> list[Routine]:
        rows = self._db.query(
            "SELECT * FROM routines WHERE ? IS NULL OR agent_id = ? ORDER BY id",
            (agent_id, agent_id),
        )
        return [_routine(row) for row in rows]

    def delete(self, routine_id: int) -> None:
        self.get(routine_id)
        self._db.execute("DELETE FROM routines WHERE id = ?", (routine_id,))

    def set_enabled(self, routine_id: int, enabled: bool) -> None:
        """Enabling schedules from now; a one-shot whose time has passed is refused."""
        routine = self.get(routine_id)
        next_run_at = (
            self._first_run(routine.schedule_kind, routine.schedule_expr) if enabled else None
        )
        self._db.execute(
            "UPDATE routines SET enabled = ?, next_run_at = ? WHERE id = ?",
            (int(enabled), next_run_at, routine_id),
        )

    def due(self, at: datetime) -> builtins.list[Routine]:
        rows = self._db.query(
            "SELECT * FROM routines WHERE enabled = 1 AND next_run_at <= ? "
            "ORDER BY next_run_at, id",
            (to_iso(at),),
        )
        return [_routine(row) for row in rows]

    def advance(self, routine: Routine, at: datetime) -> None:
        """Move past the occurrence due at `at`; a one-shot is spent and gets disabled."""
        upcoming = None
        if routine.schedule_kind != "once":
            upcoming = next_run(routine.schedule_kind, routine.schedule_expr, after=at, tz=self._tz)
        self._db.execute(
            "UPDATE routines SET enabled = ?, next_run_at = ? WHERE id = ?",
            (int(upcoming is not None), upcoming and to_iso(upcoming), routine.id),
        )

    def mark_fired(self, routine_id: int) -> None:
        self._db.execute(
            "UPDATE routines SET last_run_at = ? WHERE id = ?", (to_iso(self._now()), routine_id)
        )

    def runs(self, routine_id: int, limit: int = 20) -> builtins.list[RoutineRun]:
        """Newest first."""
        rows = self._db.query(
            "SELECT * FROM routine_runs WHERE routine_id = ? ORDER BY id DESC LIMIT ?",
            (routine_id, limit),
        )
        return [RoutineRun(**dict(row)) for row in rows]

    def add_run(self, routine_id: int, status: str, *, task_id: int | None = None) -> int:
        """`running` and `queued` runs stay open; any other status is already final."""
        now = to_iso(self._now())
        finished_at = None if status in ("running", "queued") else now
        run_id = self._db.execute(
            "INSERT INTO routine_runs(routine_id, status, task_id, started_at, finished_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (routine_id, status, task_id, now, finished_at),
        ).lastrowid
        assert run_id is not None  # an INSERT always sets it
        return run_id

    def finish_run(self, run_id: int, status: str, output: str) -> None:
        self._db.execute(
            "UPDATE routine_runs SET status = ?, output = ?, finished_at = ? WHERE id = ?",
            (status, output, to_iso(self._now()), run_id),
        )

    def open_run(self, task_id: int) -> tuple[int, int] | None:
        """(run id, routine id) of the run waiting for this queued task."""
        row = self._db.query_opt(
            "SELECT id, routine_id FROM routine_runs WHERE task_id = ? AND status = 'queued'",
            (task_id,),
        )
        return None if row is None else (row["id"], row["routine_id"])

    def has_pending_task(self, routine_id: int) -> bool:
        # The task is the truth: a finish notification lost in a crash must not block forever.
        row = self._db.query_opt(
            "SELECT 1 FROM routine_runs r JOIN tasks t ON t.id = r.task_id "
            "WHERE r.routine_id = ? AND r.status = 'queued' "
            "AND t.status IN ('queued', 'running')",
            (routine_id,),
        )
        return row is not None

    def stale_runs(self) -> builtins.list[sqlite3.Row]:
        """Runs a previous session left open although nothing will ever close them."""
        return self._db.query(
            "SELECT r.id, r.routine_id, t.status AS task_status, t.result, t.error "
            "FROM routine_runs r LEFT JOIN tasks t ON t.id = r.task_id "
            "WHERE r.status = 'running' "
            "OR (r.status = 'queued' AND t.status IN ('done', 'failed', 'cancelled'))"
        )

    def _first_run(self, kind: str, expr: str) -> str:
        upcoming = next_run(kind, expr, after=self._now(), tz=self._tz)
        if upcoming is None:
            raise ScheduleError("A data e hora informadas já passaram.")
        return to_iso(upcoming)


class Scheduler:
    def __init__(
        self,
        *,
        store: RoutineStore,
        agents: AgentStore,
        audit: Audit,
        enqueue: Callable[..., Task],
        print_runner: PrintRunner,
        now: Callable[[], datetime] = utcnow,
        tick_s: float = 15.0,
    ) -> None:
        self._store = store
        self._agents = agents
        self._audit = audit
        self._enqueue = enqueue
        self._print_runner = print_runner
        self._now = now
        self._tick_s = tick_s
        self._stopping = asyncio.Event()
        # routine id -> (task, routine, run id): at most one print run per routine.
        self._prints: dict[int, tuple[asyncio.Task[None], Routine, int]] = {}

    def start_up(self) -> None:
        """Once, before the loop: record what was missed while the app was closed."""
        for row in self._store.stale_runs():
            routine = self._store.get(row["routine_id"])
            if row["task_status"] is None:  # a print run died with the app
                self._close(routine, row["id"], "failed", error=_INTERRUPTED)
            else:
                self._close_queued(
                    routine, row["id"], row["task_status"], row["result"], row["error"]
                )
        at = self._now()
        for routine in self._store.due(at):
            self._store.advance(routine, at)
            self._store.add_run(routine.id, "missed")
            self._record("routine.missed", routine)

    async def tick(self) -> None:
        """Fire everything that is due."""
        at = self._now()
        for routine in self._store.due(at):
            try:
                # Advance first, so that a crash while firing cannot fire it twice.
                self._store.advance(routine, at)
                self._fire(routine)
            except Exception as exc:
                _log.exception("routine %s failed to fire", routine.id)
                run_id = self._store.add_run(routine.id, "running")
                self._close(routine, run_id, "failed", error=str(exc))

    async def run_forever(self) -> None:
        while not self._stopping.is_set():
            try:
                await self.tick()
            except Exception:
                _log.exception("the scheduler tick failed")
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(self._tick_s):
                    await self._stopping.wait()

    async def stop(self) -> None:
        """End the loop and cancel print runs, which kills their process trees."""
        self._stopping.set()
        in_flight = list(self._prints.values())
        for task, _, _ in in_flight:
            task.cancel()
        if not in_flight:
            return
        await asyncio.wait([task for task, _, _ in in_flight])
        for task, routine, run_id in in_flight:
            if task.cancelled():
                self._close(routine, run_id, "failed", error=_INTERRUPTED)

    def handle_task_finished(self, task: Task) -> None:
        if found := self._store.open_run(task.id):
            run_id, routine_id = found
            routine = self._store.get(routine_id)
            self._close_queued(routine, run_id, task.status, task.result, task.error)

    def _fire(self, routine: Routine) -> None:
        agent = self._agents.find(routine.agent_id)
        if agent is None:
            self._store.set_enabled(routine.id, False)
            self._record("routine.disabled", routine, {"reason": "agent no longer exists"})
            return
        busy = routine.id in self._prints or self._store.has_pending_task(routine.id)
        if busy:
            self._store.add_run(routine.id, "missed")
            self._record("routine.skipped", routine)
            return
        self._store.mark_fired(routine.id)
        if routine.runner == "queue":
            queued = self._enqueue(agent.id, routine.prompt, source=f"routine:{routine.id}")
            self._store.add_run(routine.id, "queued", task_id=queued.id)
            self._record("routine.fired", routine, task_id=queued.id)
            return
        run_id = self._store.add_run(routine.id, "running")
        self._record("routine.fired", routine)
        task = asyncio.create_task(self._run_print(routine, agent, run_id))
        self._prints[routine.id] = (task, routine, run_id)
        task.add_done_callback(lambda _: self._prints.pop(routine.id, None))

    async def _run_print(self, routine: Routine, agent: Agent, run_id: int) -> None:
        try:
            output = await self._print_runner(routine, agent)
        except ProviderTimeout as exc:
            self._close(routine, run_id, "timeout", error=str(exc))
        except Exception as exc:
            self._close(routine, run_id, "failed", error=str(exc))
        else:
            self._close(routine, run_id, "done", output=output)

    def _close_queued(
        self,
        routine: Routine,
        run_id: int,
        task_status: str,
        result: str | None,
        error: str | None,
    ) -> None:
        if task_status == "done":
            self._close(routine, run_id, "done", output=result or "")
        else:
            self._close(routine, run_id, "failed", error=result or error or task_status)

    def _close(
        self, routine: Routine, run_id: int, status: str, *, output: str = "", error: str = ""
    ) -> None:
        kind = {"done": "routine.finished", "timeout": "routine.timeout"}.get(
            status, "routine.failed"
        )
        key = "output" if status == "done" else "error"
        # The audit redacts the payload; the run row stores that redacted copy.
        event = self._record(kind, routine, {key: output or error})
        self._store.finish_run(run_id, status, event[key][:_MAX_OUTPUT])

    def _record(
        self,
        kind: str,
        routine: Routine,
        extra: dict[str, Any] | None = None,
        *,
        task_id: int | None = None,
    ) -> dict[str, Any]:
        payload = {"routine_id": routine.id, "name": routine.name, "runner": routine.runner}
        return self._audit.record(
            kind, agent_id=routine.agent_id, task_id=task_id, payload={**payload, **(extra or {})}
        ).payload


class _RefuseAll:
    """Print mode has no callbacks: the provider only reports the answer."""

    async def on_event(self, event: ProviderEvent) -> None:
        pass

    async def on_permission(self, request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.REJECT

    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str:
        raise FsDenied("not available in print mode")

    async def write_text_file(self, path: str, content: str) -> None:
        raise FsDenied("not available in print mode")


def print_config(read_only: bool) -> dict[str, Any]:
    """Devin config of one print run. Read-only denies what `auto` mode would refuse anyway."""
    deny = ["Write(**)", "Exec(*)"] if read_only else []
    return {"version": 1, "permissions": {"allow": [], "ask": [], "deny": deny}}


def make_print_runner(*, agents: AgentStore, command: Sequence[str] = ("devin",)) -> PrintRunner:
    async def run(routine: Routine, agent: Agent) -> str:
        fd, name = tempfile.mkstemp(  # created 0600
            prefix="routine-", suffix=".json", dir=agents.agent_dir(agent.id)
        )
        config = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(print_config(routine.read_only), out)
            provider = PrintProvider(
                _RefuseAll(),
                command=command,
                config_path=config,
                model=agent.model,
                timeout_s=routine.timeout_s,
                permission_mode="auto" if routine.read_only else "accept-edits",
            )
            await provider.start()
            try:
                await provider.open_session(cwd=agent.workspace)
                return (await provider.prompt(routine.prompt)).text
            finally:
                await provider.close()
        finally:
            os.unlink(config)

    return run
