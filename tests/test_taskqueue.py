from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

import pytest

from santobot.agents import AgentStore
from santobot.db import Database
from santobot.taskqueue import MAX_ATTEMPTS, TaskQueue

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
NOW_ISO = "2026-01-02T03:04:05+00:00"


@pytest.fixture
def agents(db: Database, tmp_path: Path) -> AgentStore:
    store = AgentStore(db, tmp_path / "home")
    store.create("ana")
    store.create("bob")
    return store


@pytest.fixture
def queue(db: Database, agents: AgentStore) -> TaskQueue:
    return TaskQueue(db, now=lambda: NOW)


def test_enqueue_and_get(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "faça  algo\n", source="routine", work_item_id=7)
    assert queue.get(task.id) == task
    assert (task.agent_id, task.prompt, task.source) == ("ana", "faça  algo\n", "routine")
    assert (task.status, task.attempts, task.work_item_id) == ("queued", 0, 7)
    assert (task.created_at, task.started_at, task.finished_at) == (NOW_ISO, None, None)


@pytest.mark.parametrize("prompt", ["", "  \n\t"])
def test_blank_prompt_is_refused(queue: TaskQueue, prompt: str) -> None:
    with pytest.raises(ValueError, match="prompt"):
        queue.enqueue("ana", prompt)
    assert queue.list() == []


def test_get_unknown(queue: TaskQueue) -> None:
    with pytest.raises(LookupError):
        queue.get(99)


def test_list_newest_first_with_filters(queue: TaskQueue) -> None:
    a1, b1, a2 = (queue.enqueue(agent, "x").id for agent in ("ana", "bob", "ana"))
    queue.claim_next("ana")
    assert [t.id for t in queue.list()] == [a2, b1, a1]
    assert [t.id for t in queue.list("ana")] == [a2, a1]
    assert [t.id for t in queue.list("ana", statuses=["running"])] == [a1]
    assert [t.id for t in queue.list(statuses={"queued", "running"}, limit=2)] == [a2, b1]
    assert queue.list(statuses=[]) == []


def test_fifo_and_one_running_per_agent(queue: TaskQueue) -> None:
    first, second, other = (queue.enqueue(agent, "x").id for agent in ("ana", "ana", "bob"))
    claimed = queue.claim_next("ana")
    assert claimed is not None
    assert (claimed.id, claimed.status, claimed.attempts) == (first, "running", 1)
    assert claimed.started_at == NOW_ISO
    assert queue.claim_next("ana") is None
    bobs = queue.claim_next("bob")
    assert bobs is not None and bobs.id == other
    queue.finish(first, status="done")
    claimed = queue.claim_next("ana")
    assert claimed is not None and claimed.id == second


def test_concurrent_claims_from_two_connections(
    db: Database, queue: TaskQueue, tmp_path: Path
) -> None:
    for _ in range(5):
        queue.enqueue("ana", "x")
    other = Database.open(tmp_path / "santobot.db")
    queues = [queue, TaskQueue(other)] * 8
    with ThreadPoolExecutor(8) as pool:
        claimed = list(pool.map(lambda q: q.claim_next("ana"), queues))
    other.close()
    assert len([task for task in claimed if task is not None]) == 1
    assert len(queue.list(statuses=["running"])) == 1


def test_pause_only_stops_the_next_claim(queue: TaskQueue, agents: AgentStore) -> None:
    first, second = queue.enqueue("ana", "x"), queue.enqueue("ana", "y")
    queue.claim_next("ana")
    agents.set_queue_paused("ana", True)
    assert queue.get(first.id).status == "running"
    assert queue.finish(first.id, status="done").status == "done"
    assert queue.claim_next("ana") is None
    agents.set_queue_paused("ana", False)
    claimed = queue.claim_next("ana")
    assert claimed is not None and claimed.id == second.id


def test_finish_records_the_outcome(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "x")
    queue.claim_next("ana")
    done = queue.finish(task.id, status="done", stop_reason="end_turn", result="ok")
    assert (done.status, done.stop_reason, done.result) == ("done", "end_turn", "ok")
    assert (done.error, done.finished_at) == (None, NOW_ISO)


def test_finish_only_from_running(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "x")
    with pytest.raises(ValueError, match="not running"):
        queue.finish(task.id, status="done")
    queue.claim_next("ana")
    for status in ("queued", "running", "nope"):
        with pytest.raises(ValueError, match="status"):
            queue.finish(task.id, status=status)
    queue.finish(task.id, status="failed", error="e")
    with pytest.raises(ValueError, match="not running"):
        queue.finish(task.id, status="done")
    with pytest.raises(LookupError):
        queue.finish(99, status="done")
    assert queue.get(task.id).error == "e"


def test_released_task_is_first_in_line_until_attempts_run_out(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "x")
    queue.enqueue("ana", "later")
    for attempt in range(1, MAX_ATTEMPTS + 1):
        claimed = queue.claim_next("ana")
        assert claimed is not None and (claimed.id, claimed.attempts) == (task.id, attempt)
        released = queue.release(task.id, error=f"crash {attempt}")
        assert released.error == f"crash {attempt}"
        assert released.status == ("queued" if attempt < MAX_ATTEMPTS else "failed")
        assert (released.finished_at is None) == (attempt < MAX_ATTEMPTS)
    with pytest.raises(ValueError, match="not running"):
        queue.release(task.id, error="again")
    with pytest.raises(LookupError):
        queue.release(99, error="x")


def test_success_after_a_crash_clears_the_error(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "x")
    queue.claim_next("ana")
    queue.release(task.id, error="crash")
    queue.claim_next("ana")
    assert queue.finish(task.id, status="done").error is None


def test_cancel_queued(queue: TaskQueue) -> None:
    task = queue.enqueue("ana", "x")
    assert queue.cancel_queued(task.id) is True
    cancelled = queue.get(task.id)
    assert (cancelled.status, cancelled.finished_at) == ("cancelled", NOW_ISO)
    assert queue.cancel_queued(task.id) is False
    assert queue.cancel_queued(99) is False
    running = queue.enqueue("ana", "y")
    queue.claim_next("ana")
    assert queue.cancel_queued(running.id) is False
    assert queue.get(running.id).status == "running"


def test_recover_after_a_kill(queue: TaskQueue, tmp_path: Path) -> None:
    ana, bob = queue.enqueue("ana", "x"), queue.enqueue("bob", "y")
    waiting = queue.enqueue("ana", "z")
    queue.claim_next("ana")
    for _ in range(MAX_ATTEMPTS - 1):
        queue.claim_next("bob")
        queue.release(bob.id, error="crash")
    queue.claim_next("bob")

    reopened = Database.open(tmp_path / "santobot.db")  # a new process on the same file
    recovered = TaskQueue(reopened)
    states = {t.id: (t.status, t.attempts) for t in recovered.recover_interrupted()}
    assert states == {ana.id: ("queued", 1), bob.id: ("failed", MAX_ATTEMPTS)}
    assert recovered.get(bob.id).error
    assert recovered.get(waiting.id).attempts == 0
    again = recovered.claim_next("ana")
    assert again is not None and (again.id, again.attempts) == (ana.id, 2)
    reopened.close()


def test_cancel_queued_for_work_item(queue: TaskQueue) -> None:
    running = queue.enqueue("ana", "a", work_item_id=7)
    queue.claim_next("ana")
    hit = [queue.enqueue("ana", prompt, work_item_id=7) for prompt in ("b", "c")]
    queue.enqueue("ana", "other item", work_item_id=8)
    queue.enqueue("ana", "no item")
    queue.enqueue("bob", "other agent", work_item_id=7)

    cancelled = queue.cancel_queued_for_work_item(7, "ana")

    assert [(t.id, t.status, t.finished_at) for t in cancelled] == [
        (t.id, "cancelled", NOW_ISO) for t in hit
    ]
    assert queue.get(running.id).status == "running"
    assert len(queue.list(statuses=("queued",))) == 3
    assert queue.cancel_queued_for_work_item(7, "ana") == []


SECRET = "ghp_" + "a1B2c3D4" * 5


@pytest.mark.parametrize("end", ["done", "failed", "cancelled", "crashes", "never ran"])
def test_secrets_leave_the_prompt_once_it_is_no_longer_needed(queue: TaskQueue, end: str) -> None:
    task = queue.enqueue("ana", f"use {SECRET} aqui")
    if end == "never ran":
        queue.cancel_queued(task.id)
    elif end == "crashes":
        for _ in range(MAX_ATTEMPTS):
            running = queue.claim_next("ana")
            assert running is not None and SECRET in running.prompt  # the turn needs it
            queue.release(task.id, error="crash")
    else:
        queue.claim_next("ana")
        assert SECRET in queue.get(task.id).prompt
        queue.finish(task.id, status=end)
    assert queue.get(task.id).prompt == "use [REDACTED] aqui"
