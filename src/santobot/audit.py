"""Audit trail of everything the agent did: SQLite table, daily JSONL file and live bus.

Payloads are redacted before they reach any of the three.
"""

from __future__ import annotations

import builtins
import json
import math
import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from santobot.bus import EventBus
from santobot.db import Database
from santobot.paths import ensure_private_dir
from santobot.redact import redact_obj
from santobot.timeutil import to_iso, utcnow

_MAX_STRING = 20_000


@dataclass(frozen=True)
class Event:
    id: int
    ts: str
    agent_id: str | None
    session_id: str | None
    task_id: int | None
    kind: str
    payload: dict[str, Any]


def _jsonable(value: Any) -> Any:
    """Plain JSON types only, so that whatever gets stringified is also redacted."""
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    if isinstance(value, Mapping):
        return {str(_jsonable(k)): _jsonable(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [_jsonable(item) for item in value]
    # Lone surrogates cannot be written as UTF-8.
    return str(value).encode("utf-8", "replace").decode("utf-8")


def _truncate(value: Any) -> Any:
    if isinstance(value, str) and len(value) > _MAX_STRING:
        return f"{value[:_MAX_STRING]}…[truncated {len(value) - _MAX_STRING} chars]"
    if isinstance(value, dict):
        return {k: _truncate(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_truncate(item) for item in value]
    return value


class Audit:
    def __init__(
        self,
        db: Database,
        log_dir: Path,
        bus: EventBus | None = None,
        *,
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._log_dir = log_dir
        self._bus = bus
        self._now = now
        self._secrets: set[str] = set()

    def add_secret(self, secret: str) -> None:
        self._secrets.add(secret)

    def redact(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """``payload`` without the secrets that the trail itself would hide."""
        clean: dict[str, Any] = redact_obj(_jsonable(payload), self._secrets)
        return clean

    def record(
        self,
        kind: str,
        *,
        agent_id: str | None = None,
        session_id: str | None = None,
        task_id: int | None = None,
        payload: Mapping[str, Any] | None = None,
    ) -> Event:
        clean = self._clean(payload or {})
        ts = to_iso(self._now())
        row_id = self._db.execute(
            "INSERT INTO events(ts, agent_id, session_id, task_id, kind, payload) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (ts, agent_id, session_id, task_id, kind, _dumps(clean)),
        ).lastrowid
        assert row_id is not None  # an INSERT always sets it
        event = Event(row_id, ts, agent_id, session_id, task_id, kind, clean)
        if self._bus is not None:
            self._bus.publish(asdict(event))
        self._append(event)
        return event

    def publish_transient(
        self, kind: str, *, agent_id: str, task_id: int | None = None, payload: Mapping[str, Any]
    ) -> None:
        """Show something live without keeping it: bus only, no row and no log line."""
        if self._bus is None:
            return
        self._bus.publish(
            {
                "id": None,
                "ts": to_iso(self._now()),
                "agent_id": agent_id,
                "session_id": None,
                "task_id": task_id,
                "kind": kind,
                "payload": self._clean(payload),
            }
        )

    def _clean(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        # Redact first, truncate second: a cut must never leave half a secret behind.
        clean: dict[str, Any] = _truncate(redact_obj(_jsonable(payload), self._secrets))
        return clean

    def _append(self, event: Event) -> None:
        ensure_private_dir(self._log_dir)
        path = self._log_dir / f"audit-{event.ts[:10]}.jsonl"
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        with os.fdopen(fd, "ab") as log:  # closing flushes
            log.write(f"{_dumps(asdict(event))}\n".encode())

    def list(
        self,
        *,
        agent_id: str | None = None,
        kind: str | None = None,
        task_id: int | None = None,
        after_id: int = 0,
        limit: int = 200,
    ) -> list[Event]:
        where = ["id > ?"]
        params: builtins.list[str | int] = [after_id]
        filters: tuple[tuple[str, str | int | None], ...] = (
            ("agent_id", agent_id),
            ("kind", kind),
            ("task_id", task_id),
        )
        for column, value in filters:
            if value is not None:
                where.append(f"{column} = ?")
                params.append(value)
        return self._select(where, params, "ASC", limit)

    def tail(self, *, agent_id: str | None = None, limit: int = 200) -> builtins.list[Event]:
        where = [] if agent_id is None else ["agent_id = ?"]
        params = [] if agent_id is None else [agent_id]
        return self._select(where, params, "DESC", limit)[::-1]

    def _select(
        self, where: builtins.list[str], params: builtins.list[Any], order: str, limit: int
    ) -> builtins.list[Event]:
        # Only fixed column names and keywords are interpolated; values are bound.
        clause = f"WHERE {' AND '.join(where)}" if where else ""
        rows = self._db.query(
            f"SELECT * FROM events {clause} ORDER BY id {order} LIMIT ?",  # noqa: S608
            (*params, limit),
        )
        return [
            Event(
                row["id"],
                row["ts"],
                row["agent_id"],
                row["session_id"],
                row["task_id"],
                row["kind"],
                json.loads(row["payload"]),
            )
            for row in rows
        ]


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
