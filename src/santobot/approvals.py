"""Pending approvals: an agent's action waits here until a human decides.

Nothing is ever approved except by an explicit ``decide`` call. Not thread-safe: use it from
the event loop thread only.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from santobot.audit import Audit
from santobot.db import Database
from santobot.permissions.rules import Action, Rule, narrowest_rule
from santobot.redact import redact, redact_obj
from santobot.timeutil import to_iso, utcnow

# For whoever budgets the time of its own work: when set, gets the seconds that each wait for a
# person took in this task (and in those it starts).
waited: ContextVar[list[float] | None] = ContextVar("santobot_waited", default=None)


@dataclass(frozen=True)
class Approval:
    id: int
    agent_id: str
    task_id: int | None
    origin: str
    rule: str
    title: str
    detail: dict[str, Any]
    reason: str
    status: str
    decided_by: str | None
    created_at: str
    decided_at: str | None
    redacted: bool  # the stored text hides something: see ``ApprovalBroker.raw_detail``


def _approval(row: sqlite3.Row) -> Approval:
    return Approval(
        **{
            **dict(row),
            "detail": json.loads(row["detail"]),
            "redacted": bool(row["redacted"]),
        }
    )


class ApprovalBroker:
    def __init__(self, db: Database, audit: Audit, *, now: Callable[[], datetime] = utcnow) -> None:
        self._db = db
        self._audit = audit
        self._now = now
        self._waiters: dict[int, asyncio.Future[bool]] = {}
        self._raw: dict[int, str] = {}  # unredacted requests, never written anywhere
        # What each pending request would do, and who can tell whether a rule would settle it.
        self._standing: dict[int, tuple[Sequence[Action], Callable[[Rule], bool]]] = {}

    async def request(
        self,
        agent_id: str,
        *,
        origin: str,
        rule: str,
        title: str,
        detail: Mapping[str, Any] | None = None,
        reason: str = "",
        task_id: int | None = None,
        actions: Sequence[Action] = (),
        covered_by: Callable[[Rule], bool] | None = None,
    ) -> bool:
        """Suspend until a human approves (True) or the request is rejected or expires (False).

        ``covered_by`` says whether the request would need nobody if the agent had one more
        allow rule; with it and ``actions`` the human can approve for good.
        """
        fields = {"rule": rule, "title": title, "detail": detail or {}, "reason": reason}
        # Plain JSON types, storable as UTF-8.
        text = json.dumps(fields, ensure_ascii=False, default=str)
        raw = text.encode("utf-8", "replace").decode("utf-8")
        plain = json.loads(raw)
        clean = redact_obj(plain)
        with self._db.transaction():
            approval_id = self._db.execute(
                "INSERT INTO approvals"
                "(agent_id, task_id, origin, rule, title, detail, reason, created_at, redacted) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    agent_id,
                    task_id,
                    origin,
                    clean["rule"],
                    clean["title"],
                    json.dumps(clean["detail"], ensure_ascii=False),
                    clean["reason"],
                    to_iso(self._now()),
                    int(clean != plain),
                ),
            ).lastrowid
            assert approval_id is not None  # an INSERT always sets it
            self._record("approval.requested", self._get(approval_id))
        waiter: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._waiters[approval_id] = waiter
        self._raw[approval_id] = raw
        if covered_by is not None:
            self._standing[approval_id] = (tuple(actions), covered_by)
        loop = asyncio.get_running_loop()
        began = loop.time()
        try:
            return await waiter
        except asyncio.CancelledError:
            self._expire("id = ?", approval_id)
            raise
        finally:
            self._waiters.pop(approval_id, None)
            self._raw.pop(approval_id, None)
            self._standing.pop(approval_id, None)
            if (spent := waited.get()) is not None:
                spent.append(loop.time() - began)

    def decide(
        self, approval_ids: Iterable[int], *, approve: bool, decided_by: str = "human"
    ) -> list[Approval]:
        """Answer every listed request that is still pending; the others are skipped."""
        status = "approved" if approve else "rejected"
        # The audit is part of the transaction: what cannot be recorded is not approved.
        with self._db.transaction():
            decided = [
                approval
                for approval_id in approval_ids
                if (approval := self._settle(approval_id, status, decided_by))
            ]
        for approval in decided:
            self._wake(approval.id, approve)
        return decided

    def standing_rule(self, approval_id: int) -> str | None:
        """The narrowest allow rule that would have spared the human this pending request."""
        actions = self._standing[approval_id][0] if approval_id in self._standing else ()
        rules = filter(None, map(narrowest_rule, actions))
        return next((rule.text for rule in rules if self.covers(approval_id, rule)), None)

    def covers(self, approval_id: int, rule: Rule) -> bool:
        """Whether, with ``rule`` allowed, this pending request would not have been asked."""
        if approval_id not in self._standing or not self._waiting(approval_id):
            return False
        if redact(rule.text) != rule.text:  # a rule is stored and shown: it may name no secret
            return False
        return self._standing[approval_id][1](rule)

    def _waiting(self, approval_id: int) -> bool:
        waiter = self._waiters.get(approval_id)
        return waiter is not None and not waiter.done()

    def pending(self, agent_id: str | None = None) -> list[Approval]:
        """Oldest first."""
        rows = self._db.query(
            "SELECT * FROM approvals WHERE status = 'pending' AND agent_id = coalesce(?, agent_id) "
            "ORDER BY id",
            (agent_id,),
        )
        return [_approval(row) for row in rows]

    def recent(self, limit: int = 50) -> list[Approval]:
        """Newest first, whatever the status."""
        rows = self._db.query("SELECT * FROM approvals ORDER BY id DESC LIMIT ?", (limit,))
        return [_approval(row) for row in rows]

    def raw_detail(self, approval_id: int) -> str | None:
        """The request exactly as it will run, for the human to judge; ``None`` once resolved.

        A JSON object with the keys ``rule``, ``title``, ``detail`` and ``reason``.
        """
        return self._raw.get(approval_id)

    def expire_for_agent(self, agent_id: str) -> int:
        return self._expire("agent_id = ?", agent_id)

    def expire_orphans(self) -> int:
        """At startup: whoever waited for these died with the previous process."""
        return self._expire("1")

    def _expire(self, condition: str, *params: int | str) -> int:
        rows = self._db.query(
            # The condition is one of the literals above; values are bound.
            f"SELECT id FROM approvals WHERE status = 'pending' AND {condition} ORDER BY id",  # noqa: S608
            params,
        )
        try:
            with self._db.transaction():
                for row in rows:
                    self._settle(row["id"], "expired", None)
        finally:
            for row in rows:
                self._wake(row["id"], False)
        return len(rows)

    def _settle(self, approval_id: int, status: str, decided_by: str | None) -> Approval | None:
        """Move a pending row to its final status, or ``None`` if it is not pending."""
        changed = self._db.execute(
            "UPDATE approvals SET status = ?, decided_by = ?, decided_at = ? "
            "WHERE id = ? AND status = 'pending'",
            (status, decided_by, to_iso(self._now()), approval_id),
        ).rowcount
        if not changed:
            return None
        approval = self._get(approval_id)
        self._record(f"approval.{status}", approval)
        return approval

    def _get(self, approval_id: int) -> Approval:
        return _approval(self._db.query_one("SELECT * FROM approvals WHERE id = ?", (approval_id,)))

    def _wake(self, approval_id: int, approved: bool) -> None:
        self._raw.pop(approval_id, None)
        waiter = self._waiters.get(approval_id)
        if waiter is not None and not waiter.done():
            waiter.set_result(approved)

    def _record(self, kind: str, approval: Approval) -> None:
        self._audit.record(
            kind,
            agent_id=approval.agent_id,
            task_id=approval.task_id,
            payload={
                "approval_id": approval.id,
                "origin": approval.origin,
                "rule": approval.rule,
                "title": approval.title,
                "reason": approval.reason,
                "decided_by": approval.decided_by,
            },
        )
