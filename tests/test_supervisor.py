from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider, say_ok
from santobot.agents import AgentStore
from santobot.approvals import Approval, ApprovalBroker
from santobot.audit import Audit
from santobot.db import Database
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy
from santobot.providers.acp import AcpProvider
from santobot.providers.base import ClientHandlers
from santobot.redact import REDACTED
from santobot.runtime import AgentRuntime, ProviderFactory, RuntimeDeps
from santobot.supervisor import FINAL_WRITE_TRIES, Supervisor
from santobot.taskqueue import MAX_ATTEMPTS, Task, TaskQueue

GH = "ghp_" + "a1B2c3D4" * 5


class App:
    """Everything one SantoBot process builds on top of a database file."""

    def __init__(
        self, tmp_path: Path, devin: FakeDevin, factory: ProviderFactory | None = None
    ) -> None:
        self.db = Database.open(tmp_path / "santobot.db")
        self.agents = AgentStore(self.db, tmp_path / "home")
        self.audit = Audit(self.db, tmp_path / "logs")
        self.approvals = ApprovalBroker(self.db, self.audit)
        self.queue = TaskQueue(self.db)
        self.devin = devin
        deps = RuntimeDeps(
            db=self.db,
            agents=self.agents,
            audit=self.audit,
            approvals=self.approvals,
            org_policy=OrgPolicy,
            provider_factory=factory or devin.factory,
            mcp_servers=lambda agent_id: [],
        )
        self.supervisor = Supervisor(
            agents=self.agents,
            queue=self.queue,
            approvals=self.approvals,
            audit=self.audit,
            runtime_factory=lambda agent_id: AgentRuntime(agent_id, deps),
        )

    async def close(self) -> None:
        await self.supervisor.stop()
        self.db.close()

    def statuses(self, agent_id: str = "ana") -> list[str]:
        return [task.status for task in reversed(self.queue.list(agent_id))]

    def payloads(self, kind: str) -> list[dict[str, object]]:
        return [event.payload for event in self.audit.list(kind=kind)]


class Gate:
    """A script that holds every turn until told to go on."""

    def __init__(self) -> None:
        self.entered = asyncio.Semaphore(0)
        self.go = asyncio.Event()
        self.active = 0
        self.most = 0

    async def __call__(self, provider: FakeProvider, prompt: str) -> None:
        self.active += 1
        self.most = max(self.most, self.active)
        self.entered.release()
        try:
            await self.go.wait()
        finally:
            self.active -= 1

    async def wait_turn(self) -> None:
        await asyncio.wait_for(self.entered.acquire(), 5)


async def ask_touch(provider: FakeProvider, prompt: str) -> None:
    await provider.permission("Exec(touch)", "touch a")


@pytest.fixture
def devin() -> FakeDevin:
    return FakeDevin()


@pytest.fixture
async def app(tmp_path: Path, devin: FakeDevin) -> AsyncIterator[App]:
    app = App(tmp_path, devin)
    app.agents.create("ana")
    app.agents.create("bob")
    yield app
    await app.close()


async def pending(app: App, count: int = 1) -> list[int]:
    for _ in range(500):
        rows = app.approvals.pending()
        if len(rows) >= count:
            return [row.id for row in rows]
        await asyncio.sleep(0)
    raise AssertionError("nothing became pending")


async def test_runs_in_order(app: App) -> None:
    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    first = app.supervisor.enqueue("ana", "um")  # before start: waits for it
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "dois", source="routine", work_item_id=4)
    await app.supervisor.wait_idle("ana")
    assert app.devin.last.prompts == ["um", "dois"]
    done = app.queue.get(first.id)
    assert (done.status, done.stop_reason, done.result) == ("done", "end_turn", "ok")
    assert [task.prompt for task in finished] == ["um", "dois"]
    assert {task.status for task in finished} == {"done"}
    assert app.payloads("task.enqueued")[1]["source"] == "routine"
    assert [p["status"] for p in app.payloads("task.finished")] == ["done", "done"]


async def test_unknown_agent(app: App) -> None:
    await app.supervisor.start()
    with pytest.raises(LookupError):
        app.supervisor.enqueue("zé", "x")


async def test_one_turn_per_agent_but_agents_in_parallel(app: App, devin: FakeDevin) -> None:
    gate = Gate()
    devin.script = gate
    await app.supervisor.start()
    for agent in ("ana", "ana", "bob"):
        app.supervisor.enqueue(agent, "x")
    await gate.wait_turn()
    await gate.wait_turn()
    await asyncio.sleep(0.01)
    assert app.statuses("ana") == ["running", "queued"]
    assert app.statuses("bob") == ["running"]
    gate.go.set()
    await app.supervisor.wait_idle("ana")
    await app.supervisor.wait_idle("bob")
    assert gate.most == 2
    assert app.statuses("ana") == ["done", "done"]


async def test_pause_spares_the_running_turn(app: App, devin: FakeDevin) -> None:
    gate = Gate()
    devin.script = gate
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "um")
    app.supervisor.enqueue("ana", "dois")
    await gate.wait_turn()
    app.supervisor.pause("ana")
    gate.go.set()
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["done", "queued"]
    app.supervisor.resume("ana")
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["done", "done"]
    assert len(app.payloads("queue.paused")) == len(app.payloads("queue.resumed")) == 1


async def test_cancel_queued(app: App, devin: FakeDevin) -> None:
    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    await app.supervisor.start()
    app.supervisor.pause("ana")
    task = app.supervisor.enqueue("ana", "x")
    assert (await app.supervisor.cancel(task.id)).status == "cancelled"
    assert (await app.supervisor.cancel(task.id)).status == "cancelled"
    assert [t.status for t in finished] == ["cancelled"]
    assert devin.spawned == []
    with pytest.raises(LookupError):
        await app.supervisor.cancel(99)


async def test_cancel_running(app: App, devin: FakeDevin) -> None:
    devin.script = ask_touch
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    following = app.supervisor.enqueue("ana", "y")
    await pending(app)
    devin.script = say_ok
    assert (await app.supervisor.cancel(task.id)).status == "cancelled"
    assert devin.last.cancels == 1
    assert app.approvals.recent()[0].status == "expired"
    await app.supervisor.wait_idle("ana")
    assert app.queue.get(following.id).status == "done"
    assert (await app.supervisor.cancel(following.id)).status == "done"


async def test_batch_approval_over_agents(app: App, devin: FakeDevin) -> None:
    devin.script = ask_touch
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "x")
    app.supervisor.enqueue("bob", "x")
    ids = await pending(app, 2)
    app.approvals.decide(ids, approve=True)
    for agent in ("ana", "bob"):
        await app.supervisor.wait_idle(agent)
        assert app.statuses(agent) == ["done"]


async def test_crash_mid_turn_is_retried_in_the_same_session(app: App, devin: FakeDevin) -> None:
    async def crash_once(provider: FakeProvider, prompt: str) -> None:
        devin.script = say_ok
        await provider.crash()

    devin.script = crash_once
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    done = app.queue.get(task.id)
    assert (done.status, done.attempts) == ("done", 2)
    assert len(devin.spawned) == 2
    assert devin.last.resume_asked == "s1"
    assert len(app.payloads("task.requeued")) == 1


async def test_endless_crashes_end_in_failure(app: App, devin: FakeDevin) -> None:
    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    devin.script = lambda provider, prompt: provider.crash()
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    [task] = finished
    assert (task.status, task.attempts) == ("failed", MAX_ATTEMPTS)
    assert task.error
    assert len(app.payloads("task.requeued")) == MAX_ATTEMPTS - 1
    assert len(app.payloads("task.failed")) == 1


async def test_errors_and_bad_callbacks_do_not_stop_the_worker(app: App, devin: FakeDevin) -> None:
    async def fail_once(provider: FakeProvider, prompt: str) -> None:
        devin.script = say_ok
        raise ValueError("boom")

    def bad(task: Task) -> None:
        raise RuntimeError("callback")

    seen: list[str] = []
    app.supervisor.on_task_finished(bad)
    app.supervisor.on_task_finished(lambda task: seen.append(app.queue.get(task.id).status))
    devin.script = fail_once
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    app.supervisor.enqueue("ana", "y")
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["failed", "done"]
    assert app.queue.get(task.id).error == "boom"
    assert seen == ["failed", "done"]


async def test_worker_survives_a_database_error(
    app: App, devin: FakeDevin, monkeypatch: pytest.MonkeyPatch
) -> None:
    await app.supervisor.start()
    await app.supervisor.wait_idle("ana")
    claim = app.queue.claim_next

    def broken(agent_id: str) -> Task | None:
        monkeypatch.setattr(app.queue, "claim_next", claim)
        raise OSError("disk")

    monkeypatch.setattr(app.queue, "claim_next", broken)
    monkeypatch.setattr("santobot.supervisor.RETRY_S", 0.01)
    app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["done"]


async def test_a_result_that_cannot_be_stored_at_first_is_not_lost(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    finish, failures = app.queue.finish, iter(range(2))

    def flaky(task_id: int, **kwargs: Any) -> Task:
        if next(failures, None) is not None:
            raise sqlite3.OperationalError("disk I/O error")
        return finish(task_id, **kwargs)

    monkeypatch.setattr(app.queue, "finish", flaky)
    monkeypatch.setattr("santobot.supervisor.RETRY_S", 0.001)
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    done = app.queue.get(task.id)
    assert (done.status, done.result, done.attempts) == ("done", "ok", 1)


@pytest.mark.parametrize("operation", ["finish", "release"])
async def test_a_task_that_could_not_be_closed_does_not_wedge_the_agent(
    app: App, devin: FakeDevin, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    async def crash_once(provider: FakeProvider, prompt: str) -> None:
        devin.script = say_ok
        await provider.crash()

    if operation == "release":
        devin.script = crash_once
    real, failures = getattr(app.queue, operation), iter(range(FINAL_WRITE_TRIES))

    def broken(task_id: int, **kwargs: Any) -> Task:
        if next(failures, None) is not None:
            raise sqlite3.OperationalError("disk I/O error")
        task: Task = real(task_id, **kwargs)
        return task

    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    monkeypatch.setattr(app.queue, operation, broken)
    monkeypatch.setattr("santobot.supervisor.RETRY_S", 0.001)
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "um")
    app.supervisor.enqueue("ana", "dois")
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["failed", "done"]
    assert [task.status for task in finished] == ["failed", "done"]
    assert finished[0].error


async def test_an_unwritable_audit_does_not_swallow_the_end_of_a_task(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    record = app.audit.record

    def broken(kind: str, **kwargs: Any) -> Any:
        if kind == "task.finished":
            raise OSError("disk")
        return record(kind, **kwargs)

    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    monkeypatch.setattr(app.audit, "record", broken)
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    assert [task.status for task in finished] == ["done"]


async def test_a_stray_cancellation_does_not_kill_the_worker(app: App, devin: FakeDevin) -> None:
    async def cancelled_inside(provider: FakeProvider, prompt: str) -> None:
        devin.script = say_ok
        raise asyncio.CancelledError

    devin.script = cancelled_inside
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "um")
    app.supervisor.enqueue("ana", "dois")
    await app.supervisor.wait_idle("ana")
    assert app.statuses() == ["failed", "done"]


async def test_the_stored_result_is_redacted(app: App, devin: FakeDevin) -> None:
    devin.script = lambda provider, prompt: provider.say(f"o token é {GH}.")
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    assert app.queue.get(task.id).result == f"o token é {REDACTED}."


async def test_a_refused_claim_never_runs(app: App, devin: FakeDevin) -> None:
    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)

    def broken(task: Task) -> str | None:
        if task.prompt == "quebra":
            raise RuntimeError("boom")
        return None

    app.supervisor.on_task_claimed(lambda task: "não pode" if task.prompt == "ruim" else None)
    app.supervisor.on_task_claimed(broken)
    await app.supervisor.start()
    for prompt in ("ruim", "quebra", "boa"):
        app.supervisor.enqueue("ana", prompt)
    await app.supervisor.wait_idle("ana")
    assert [(t.status, t.error) for t in finished] == [
        ("failed", "não pode"),
        ("failed", "boom"),
        ("done", None),
    ]
    assert devin.last.prompts == ["boa"]


async def test_cancel_work_item(app: App, devin: FakeDevin) -> None:
    gate = Gate()
    devin.script = gate
    finished: list[Task] = []
    app.supervisor.on_task_finished(finished.append)
    await app.supervisor.start()
    app.supervisor.enqueue("bob", "dele", work_item_id=7)
    running = app.supervisor.enqueue("ana", "a", work_item_id=7)
    queued = app.supervisor.enqueue("ana", "b", work_item_id=7)
    other = app.supervisor.enqueue("ana", "c", work_item_id=8)
    await gate.wait_turn()
    await gate.wait_turn()

    await app.supervisor.cancel_work_item(7, "ana")

    assert app.queue.get(running.id).status == "cancelled"
    assert app.queue.get(queued.id).status == "cancelled"
    assert {t.id for t in finished} == {running.id, queued.id}
    assert app.statuses("bob") == ["running"]
    await gate.wait_turn()  # the next task of the agent has started
    await app.supervisor.cancel_work_item(7, "ana")
    assert app.queue.get(other.id).status == "running"
    gate.go.set()
    await app.supervisor.wait_idle("ana")
    assert app.queue.get(other.id).status == "done"


async def test_a_killed_process_is_recovered(tmp_path: Path, app: App, devin: FakeDevin) -> None:
    # The first process dies in the middle of a turn, with an approval on screen.
    for _ in range(MAX_ATTEMPTS):
        app.queue.enqueue("bob", "x")
    lost = app.queue.enqueue("ana", "importante")
    app.queue.claim_next("ana")
    doomed = app.queue.claim_next("bob")
    assert doomed is not None
    for _ in range(MAX_ATTEMPTS - 1):
        app.queue.release(doomed.id, error="crash")
        app.queue.claim_next("bob")
    waiting = asyncio.create_task(
        app.approvals.request("ana", origin="acp", rule="Exec(x)", title="x", task_id=lost.id)
    )
    await asyncio.sleep(0)

    second = App(tmp_path, devin)
    finished: list[Task] = []
    second.supervisor.on_task_finished(finished.append)
    await second.supervisor.start()
    assert second.approvals.recent()[0].status == "expired"
    assert finished[0].id == doomed.id and finished[0].status == "failed"
    await second.supervisor.wait_idle("ana")
    again = second.queue.get(lost.id)
    assert (again.status, again.attempts) == ("done", 2)
    assert len(second.payloads("task.recovered")) == 2
    await second.close()
    waiting.cancel()


async def test_stop_leaves_the_turn_for_the_next_start(
    tmp_path: Path, app: App, devin: FakeDevin
) -> None:
    devin.script = ask_touch
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    await pending(app)
    await app.supervisor.stop()
    await app.supervisor.stop()
    assert app.queue.get(task.id).status == "running"
    assert app.approvals.pending() == []
    assert devin.last.closed
    devin.script = say_ok
    second = App(tmp_path, devin)
    await second.supervisor.start()
    await second.supervisor.wait_idle("ana")
    assert second.queue.get(task.id).status == "done"
    await second.close()


async def test_agents_come_and_go(app: App, devin: FakeDevin) -> None:
    await app.supervisor.start()
    app.agents.create("zoe")
    app.supervisor.add_agent("zoe")
    app.supervisor.add_agent("zoe")
    devin.script = ask_touch
    app.supervisor.enqueue("zoe", "x")
    await pending(app)
    await app.supervisor.remove_agent("zoe")
    assert app.approvals.pending() == []
    assert devin.last.closed
    app.agents.delete("zoe")
    assert app.queue.list("zoe") == []
    await app.supervisor.remove_agent("zoe")
    with pytest.raises(LookupError):
        app.supervisor.enqueue("zoe", "x")


async def test_effective_mode(app: App) -> None:
    app.agents.set_permission_mode("ana", "full")
    assert app.supervisor.effective_mode("ana") is PermissionMode.ASK
    await app.supervisor.start()
    assert app.supervisor.effective_mode("ana") is PermissionMode.ASK
    app.supervisor.enqueue("ana", "x")
    await app.supervisor.wait_idle("ana")
    assert app.supervisor.effective_mode("ana") is PermissionMode.FULL
    assert app.supervisor.effective_mode("nobody") is PermissionMode.ASK


async def test_over_the_real_acp_adapter(tmp_path: Path, devin: FakeDevin) -> None:
    script = Path(__file__).parent / "fakes" / "fake_acp_agent.py"
    scenario, record = tmp_path / "scenario.json", tmp_path / "record.jsonl"
    call = {"toolCallId": "t1", "title": "Criar", "rawInput": {"command": "touch z"}}
    permission = {
        "toolCall": {
            "toolCallId": "t1",
            "_meta": {
                "cognition.ai/editableCommand": "touch z",
                "cognition.ai/permissionRule": "Exec(touch)",
            },
        },
        "options": [{"optionId": k, "name": k, "kind": k} for k in ("allow_once", "reject_once")],
    }
    write = {"path": str(tmp_path / "ws" / "a.txt"), "content": "x"}
    turn = [
        {"update": {"sessionUpdate": "tool_call", **call}},
        {"request": "session/request_permission", "params": permission},
        {"request": "fs/write_text_file", "params": write},
    ]
    scenario.write_text(json.dumps({"record": str(record), "turns": [turn]}))

    def factory(handlers: ClientHandlers, **options: Any) -> AcpProvider:
        env = {"FAKE_ACP_SCENARIO": str(scenario)}
        return AcpProvider(handlers, command=(sys.executable, str(script)), env=env, **options)

    async def next_approval() -> Approval:
        for _ in range(500):
            if rows := app.approvals.pending():
                return rows[0]
            await asyncio.sleep(0.01)
        raise AssertionError("nothing became pending")

    app = App(tmp_path, devin, factory)
    (tmp_path / "ws").mkdir()
    app.agents.create("ana", workspace=tmp_path / "ws")
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "x")
    exec_row = await next_approval()
    assert (exec_row.title, exec_row.detail["command"]) == ("Criar", "touch z")
    app.approvals.decide([exec_row.id], approve=True)
    assert (await next_approval()).rule.startswith("Write(")
    # The adapter does not know about this wait: cancelling has to release it by itself.
    assert (await app.supervisor.cancel(task.id)).status == "cancelled"
    assert not (tmp_path / "ws" / "a.txt").exists()
    replies = [json.loads(line) for line in record.read_text().splitlines()]
    answers = {r["reply_to"]: r["reply"] for r in replies if "reply_to" in r}
    chosen = answers["session/request_permission"]["result"]["outcome"]
    assert chosen == {"outcome": "selected", "optionId": "allow_once"}
    assert "error" in answers["fs/write_text_file"]
    await app.close()


async def test_a_turn_under_way_is_told_apart_from_a_cancelled_one(
    app: App, devin: FakeDevin
) -> None:
    seen: list[int | None] = []
    gate = Gate()
    devin.script = gate
    await app.supervisor.start()
    assert app.supervisor.turn("ana") is None
    task = app.supervisor.enqueue("ana", "um")
    await gate.wait_turn()
    seen.append(app.supervisor.turn("ana"))
    cancel = asyncio.create_task(app.supervisor.cancel(task.id))
    await asyncio.sleep(0.01)
    seen.append(app.supervisor.turn("ana"))  # cancelled, though the turn is not over yet
    gate.go.set()
    await cancel
    assert seen[0] is not None and seen[1] is None
    assert app.supervisor.turn("zé") is None


async def test_each_attempt_at_a_task_is_a_turn_of_its_own(app: App, devin: FakeDevin) -> None:
    seen: list[int | None] = []

    async def crash_once(provider: FakeProvider, prompt: str) -> None:
        seen.append(app.supervisor.turn("ana"))
        if len(seen) == 1:
            await provider.crash()
        await say_ok(provider, prompt)

    devin.script = crash_once
    await app.supervisor.start()
    task = app.supervisor.enqueue("ana", "um")
    await app.supervisor.wait_idle("ana")
    assert app.queue.get(task.id).attempts == 2
    assert None not in seen and seen[0] != seen[1]
