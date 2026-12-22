"""Runs the queue: one worker per agent, one turn at a time each, agents in parallel."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from santobot.agents import AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.permissions.modes import PermissionMode
from santobot.providers.base import ProviderCrashed
from santobot.redact import redact
from santobot.runtime import AgentRuntime
from santobot.taskqueue import Task, TaskQueue

RETRY_S = 1.0  # after an unexpected error outside a turn, e.g. a full disk

_log = logging.getLogger(__name__)


@dataclass
class _Worker:
    agent_id: str
    runtime: AgentRuntime
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    idle: asyncio.Event = field(default_factory=asyncio.Event)
    loop: asyncio.Task[None] | None = None

    def nudge(self) -> None:
        self.idle.clear()
        self.wake.set()


class Supervisor:
    def __init__(
        self,
        *,
        agents: AgentStore,
        queue: TaskQueue,
        approvals: ApprovalBroker,
        audit: Audit,
        runtime_factory: Callable[[str], AgentRuntime],
    ) -> None:
        self._agents = agents
        self._queue = queue
        self._approvals = approvals
        self._audit = audit
        self._runtime_factory = runtime_factory
        self._workers: dict[str, _Worker] = {}
        self._callbacks: list[Callable[[Task], None]] = []

    async def start(self) -> None:
        self._approvals.expire_orphans()
        for task in self._queue.recover_interrupted():
            self._record("task.recovered", task, {"status": task.status})
            if task.status == "failed":
                self._finished(task)
        for agent in self._agents.list():
            self.add_agent(agent.id)

    async def stop(self) -> None:
        """Turns in flight stay 'running' in the database: the next start recovers them."""
        workers = list(self._workers.values())
        self._workers.clear()
        results = await asyncio.gather(*map(self._shut_down, workers), return_exceptions=True)
        for result in results:
            if isinstance(result, Exception):
                _log.error("a worker did not stop cleanly", exc_info=result)

    def add_agent(self, agent_id: str) -> None:
        if agent_id in self._workers:
            return
        worker = _Worker(agent_id, self._runtime_factory(agent_id))
        worker.loop = asyncio.create_task(self._work(worker))
        self._workers[agent_id] = worker

    async def remove_agent(self, agent_id: str) -> None:
        worker = self._workers.pop(agent_id, None)
        if worker is not None:
            await self._shut_down(worker)
        self._approvals.expire_for_agent(agent_id)

    def enqueue(
        self, agent_id: str, prompt: str, *, source: str = "user", work_item_id: int | None = None
    ) -> Task:
        self._agents.get(agent_id)
        task = self._queue.enqueue(agent_id, prompt, source=source, work_item_id=work_item_id)
        self._record("task.enqueued", task, {"source": source})
        self._nudge(agent_id)
        return task

    def pause(self, agent_id: str) -> None:
        """No further task starts; the running turn goes on."""
        self._agents.set_queue_paused(agent_id, True)
        self._audit.record("queue.paused", agent_id=agent_id)

    def resume(self, agent_id: str) -> None:
        self._agents.set_queue_paused(agent_id, False)
        self._audit.record("queue.resumed", agent_id=agent_id)
        self._nudge(agent_id)

    async def cancel(self, task_id: int) -> Task:
        """Cancel a queued or running task and return its final state."""
        task = self._queue.get(task_id)
        if self._queue.cancel_queued(task_id):
            task = self._queue.get(task_id)
            self._finished(task)
            return task
        worker = self._workers.get(task.agent_id)
        if task.status == "running" and worker is not None:
            await worker.runtime.cancel()  # the worker has finished the row when this returns
        return self._queue.get(task_id)

    async def wait_idle(self, agent_id: str, timeout: float = 5.0) -> None:  # noqa: ASYNC109
        """Return when the agent has nothing running and nothing it could start."""
        async with asyncio.timeout(timeout):
            await self._workers[agent_id].idle.wait()

    def on_task_finished(self, callback: Callable[[Task], None]) -> None:
        self._callbacks.append(callback)

    def effective_mode(self, agent_id: str) -> PermissionMode:
        """What the agent may do right now: ASK while it has no open session."""
        worker = self._workers.get(agent_id)
        return (worker and worker.runtime.effective_mode) or PermissionMode.ASK

    def _nudge(self, agent_id: str) -> None:
        if worker := self._workers.get(agent_id):
            worker.nudge()

    async def _shut_down(self, worker: _Worker) -> None:
        assert worker.loop is not None  # set by add_agent
        worker.loop.cancel()
        await asyncio.wait({worker.loop})
        await worker.runtime.stop()

    async def _work(self, worker: _Worker) -> None:
        while True:
            worker.wake.clear()  # before looking, so that nothing enqueued later is missed
            try:
                task = self._queue.claim_next(worker.agent_id)
                if task is not None:
                    await self._run(worker, task)
                    continue
            except Exception:
                _log.exception("worker of %s failed outside a turn", worker.agent_id)
                await asyncio.sleep(RETRY_S)
                continue
            worker.idle.set()
            await worker.wake.wait()

    async def _run(self, worker: _Worker, task: Task) -> None:
        try:
            result = await worker.runtime.run_turn(task)
        except ProviderCrashed as exc:
            task = self._queue.release(task.id, error=_message(exc))
            requeued = task.status == "queued"
            kind = "task.requeued" if requeued else "task.failed"
            self._record(kind, task, {"attempts": task.attempts, "error": task.error})
            if requeued:
                return
        except Exception as exc:
            task = self._queue.finish(task.id, status="failed", error=_message(exc))
        else:
            task = self._queue.finish(
                task.id,
                status="cancelled" if result.stop_reason == "cancelled" else "done",
                stop_reason=result.stop_reason,
                result=result.text,
            )
        self._finished(task)

    def _finished(self, task: Task) -> None:
        self._record("task.finished", task, {"status": task.status, "error": task.error})
        for callback in self._callbacks:
            try:
                callback(task)
            except Exception:
                _log.exception("a task-finished callback failed")

    def _record(self, kind: str, task: Task, payload: dict[str, object]) -> None:
        self._audit.record(kind, agent_id=task.agent_id, task_id=task.id, payload=payload)


def _message(exc: Exception) -> str:
    return redact(str(exc)) or type(exc).__name__
