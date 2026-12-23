from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from santobot.approvals import ApprovalBroker, waited
from santobot.audit import Audit
from santobot.db import Database
from santobot.permissions.rules import Action, Rule, RuleKind, parse_rule
from santobot.redact import REDACTED

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
NOW_ISO = "2026-01-02T03:04:05+00:00"
GH = "ghp_" + "a1B2c3D4" * 5


@pytest.fixture
def audit(db: Database, tmp_path: Path) -> Audit:
    return Audit(db, tmp_path / "logs")


@pytest.fixture
def broker(db: Database, audit: Audit) -> ApprovalBroker:
    return ApprovalBroker(db, audit, now=lambda: NOW)


async def ask(broker: ApprovalBroker, agent: str = "ana", **kwargs: Any) -> asyncio.Task[bool]:
    """Start a request and return once it is pending."""
    options = {"origin": "acp", "rule": "Exec(touch)", "title": "touch a", **kwargs}
    task = asyncio.create_task(broker.request(agent, **options))
    await asyncio.sleep(0)
    return task


async def answer(task: asyncio.Task[bool]) -> bool:
    return await asyncio.wait_for(task, 0.2)


def kinds(audit: Audit) -> list[str]:
    return [event.kind for event in audit.list()]


async def test_waits_until_approved(broker: ApprovalBroker, audit: Audit) -> None:
    task = await ask(broker, detail={"command": "touch a"}, reason="porque sim", task_id=3)
    [row] = broker.pending()
    assert (row.agent_id, row.task_id, row.origin, row.rule) == ("ana", 3, "acp", "Exec(touch)")
    assert (row.title, row.detail, row.reason) == ("touch a", {"command": "touch a"}, "porque sim")
    assert (row.status, row.created_at, row.decided_at) == ("pending", NOW_ISO, None)
    await asyncio.sleep(0.01)
    assert not task.done()

    [decided] = broker.decide([row.id], approve=True, decided_by="renato")
    assert (decided.status, decided.decided_by, decided.decided_at) == (
        "approved",
        "renato",
        NOW_ISO,
    )
    assert await answer(task) is True
    assert broker.pending() == []
    assert kinds(audit) == ["approval.requested", "approval.approved"]
    event = audit.list(kind="approval.approved")[0]
    assert (event.agent_id, event.task_id) == ("ana", 3)
    assert event.payload["approval_id"] == row.id
    assert event.payload["decided_by"] == "renato"


async def test_rejected(broker: ApprovalBroker, audit: Audit) -> None:
    task = await ask(broker)
    [decided] = broker.decide([broker.pending()[0].id], approve=False)
    assert (decided.status, decided.decided_by) == ("rejected", "human")
    assert await answer(task) is False
    assert kinds(audit)[-1] == "approval.rejected"


async def test_batch_over_several_agents_leaves_the_rest_pending(broker: ApprovalBroker) -> None:
    tasks = [await ask(broker, agent) for agent in ("ana", "bob", "ana")]
    ids = [row.id for row in broker.pending()]
    assert ids == sorted(ids)
    decided = broker.decide([ids[1], 999, ids[0], ids[1]], approve=True)
    assert {row.id for row in decided} == {ids[0], ids[1]}
    assert [await answer(task) for task in tasks[:2]] == [True, True]
    assert not tasks[2].done()
    assert [row.id for row in broker.pending()] == [ids[2]]
    assert broker.pending("bob") == []
    assert [row.id for row in broker.pending("ana")] == [ids[2]]
    broker.expire_for_agent("ana")
    assert await answer(tasks[2]) is False


async def test_a_decision_is_final(broker: ApprovalBroker, audit: Audit) -> None:
    task = await ask(broker)
    approval_id = broker.pending()[0].id
    broker.decide([approval_id], approve=False)
    assert broker.decide([approval_id], approve=True) == []
    assert broker.recent()[0].status == "rejected"
    assert await answer(task) is False
    assert kinds(audit) == ["approval.requested", "approval.rejected"]


async def test_cancelled_request_expires(broker: ApprovalBroker, audit: Audit) -> None:
    task = await ask(broker)
    approval_id = broker.pending()[0].id
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    [row] = broker.recent()
    assert (row.status, row.decided_by, row.decided_at) == ("expired", None, NOW_ISO)
    assert broker.decide([approval_id], approve=True) == []
    assert kinds(audit) == ["approval.requested", "approval.expired"]


async def test_expire_by_agent(broker: ApprovalBroker, audit: Audit) -> None:
    one = await ask(broker, task_id=1)
    two = await ask(broker, task_id=2)
    bob = await ask(broker, "bob", task_id=3)
    assert broker.expire_for_agent("ana") == 2
    assert await answer(one) is False
    assert await answer(two) is False
    assert not bob.done()
    assert broker.expire_for_agent("ana") == 0
    assert kinds(audit).count("approval.expired") == 2
    broker.decide([broker.pending()[0].id], approve=True)
    assert await answer(bob) is True


async def test_orphans_of_a_dead_process_expire(
    broker: ApprovalBroker, db: Database, audit: Audit
) -> None:
    task = await ask(broker)
    restarted = ApprovalBroker(db, audit)
    assert restarted.expire_orphans() == 1
    assert restarted.pending() == []
    assert restarted.recent()[0].status == "expired"
    task.cancel()


async def test_detail_is_redacted_everywhere(
    broker: ApprovalBroker, db: Database, audit: Audit
) -> None:
    task = await ask(
        broker,
        title=f"echo {GH}",
        rule=f"Exec(echo {GH})",
        detail={"command": f"echo {GH}", "path": Path("/tmp/a"), "bad": "a\ud800b"},
    )
    [row] = broker.pending()
    assert row.detail["command"] == f"echo {REDACTED}"
    assert row.detail["path"] == str(Path("/tmp/a"))
    stored = str([tuple(r) for r in db.query("SELECT * FROM approvals")])
    assert GH not in stored + str(audit.list()) + str(row)
    task.cancel()


async def test_the_human_can_see_what_was_redacted(
    broker: ApprovalBroker, db: Database, audit: Audit
) -> None:
    task = await ask(broker, title=f"echo {GH}", detail={"command": f"echo {GH}"})
    plain = await ask(broker, "bob", detail={"command": "ls"})
    secret_row, plain_row = broker.pending()
    assert (secret_row.redacted, plain_row.redacted) == (True, False)

    raw = broker.raw_detail(secret_row.id)
    assert raw is not None
    assert json.loads(raw) == {
        "rule": "Exec(touch)",
        "title": f"echo {GH}",
        "detail": {"command": f"echo {GH}"},
        "reason": "",
    }
    # Only in memory: neither the database nor a restarted app has it.
    assert GH not in str([tuple(r) for r in db.query("SELECT * FROM approvals")])
    assert ApprovalBroker(db, audit).raw_detail(secret_row.id) is None

    [decided] = broker.decide([secret_row.id], approve=False)
    assert decided.redacted is True
    assert broker.raw_detail(secret_row.id) is None
    broker.expire_for_agent("bob")
    assert broker.raw_detail(plain_row.id) is None
    assert (await answer(task), await answer(plain)) == (False, False)


async def test_recent_is_newest_first(broker: ApprovalBroker) -> None:
    tasks = [await ask(broker) for _ in range(3)]
    ids = [row.id for row in broker.pending()]
    broker.decide([ids[0]], approve=True)
    assert [row.id for row in broker.recent()] == ids[::-1]
    assert [row.id for row in broker.recent(limit=1)] == [ids[2]]
    for task in tasks:
        task.cancel()


async def test_no_approval_without_an_audit_trail(
    db: Database, tmp_path: Path, broker: ApprovalBroker, audit: Audit
) -> None:
    task = await ask(broker)
    approval_id = broker.pending()[0].id
    logs = tmp_path / "logs"
    for file in logs.iterdir():
        file.unlink()
    logs.rmdir()
    logs.write_text("not a directory")
    with pytest.raises(OSError):
        broker.decide([approval_id], approve=True)
    assert [row.id for row in broker.pending()] == [approval_id]
    assert broker.raw_detail(approval_id) is not None  # still pending: still shown
    await asyncio.sleep(0)
    assert not task.done()
    with pytest.raises(OSError):  # expiring still releases the waiter, as a refusal
        broker.expire_for_agent("ana")
    assert await answer(task) is False


# --- approving for good --------------------------------------------------------------------------

STATUS = Action(RuleKind.EXEC, "git status --short")


def only(text: str) -> Any:
    wanted = parse_rule(text)
    return lambda rule: rule == wanted


async def test_a_request_offers_the_narrowest_rule_that_would_settle_it(
    broker: ApprovalBroker,
) -> None:
    task = await ask(broker, actions=[STATUS], covered_by=only("Exec(git status)"))
    [approval] = broker.pending()
    assert broker.standing_rule(approval.id) == "Exec(git status)"
    assert broker.covers(approval.id, parse_rule("Exec(git status)"))
    assert not broker.covers(approval.id, parse_rule("Exec(git)"))
    broker.decide([approval.id], approve=True)
    assert await answer(task)
    # Once answered there is nothing left to turn into a rule.
    assert broker.standing_rule(approval.id) is None
    assert not broker.covers(approval.id, parse_rule("Exec(git status)"))


async def test_no_rule_is_offered_when_none_would_settle_the_request(
    broker: ApprovalBroker,
) -> None:
    refused: list[Rule] = []

    def never(rule: Rule) -> bool:
        refused.append(rule)
        return False

    tasks = [
        await ask(broker, actions=[STATUS], covered_by=never),  # an org rule asks, say
        await ask(broker, actions=[Action(RuleKind.EXEC, "a && b")], covered_by=lambda r: True),
        await ask(broker),  # the caller did not say what would run
    ]
    assert [broker.standing_rule(a.id) for a in broker.pending()] == [None, None, None]
    assert refused == [parse_rule("Exec(git status)")]
    for task in tasks:
        task.cancel()


async def test_the_second_action_may_be_the_one_that_names_the_rule(
    broker: ApprovalBroker,
) -> None:
    actions = [Action(RuleKind.WRITE, "notes.md"), Action(RuleKind.WRITE, "/work/notes.md")]
    task = await ask(broker, actions=actions, covered_by=only("Write(/work/notes.md)"))
    [approval] = broker.pending()
    assert broker.standing_rule(approval.id) == "Write(/work/notes.md)"
    task.cancel()


async def test_the_time_spent_waiting_for_a_person_is_told(broker: ApprovalBroker) -> None:
    spent: list[float] = []
    waited.set(spent)  # this test's task and those it starts
    task = await ask(broker)
    await asyncio.sleep(0.05)
    broker.decide([broker.pending()[0].id], approve=True)
    assert await answer(task)
    assert len(spent) == 1 and 0.04 < spent[0] < 5
