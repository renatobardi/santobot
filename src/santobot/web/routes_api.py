"""What the ``santobot`` command talks to. ``auth.Guard`` has already checked its token.

A request made here is the person's own, and there is deliberately no route that approves,
changes a permission, creates or deletes. Errors are plain text.
"""

from __future__ import annotations

import json
import re
from typing import Any

from fastapi import APIRouter, Request
from starlette.exceptions import HTTPException
from starlette.responses import PlainTextResponse, Response

from santobot import credential
from santobot.agents import Agent
from santobot.core import Core
from santobot.routines import Routine
from santobot.taskqueue import Task
from santobot.web.routes_ui import NotFound

router = APIRouter(prefix="/api/v1")

_ID = re.compile("[0-9]{1,18}")  # what fits SQLite's integers
_NONCE = re.compile("[0-9a-f]{32}")


@router.get("/hello")
async def hello(request: Request, nonce: str = "") -> Response:
    """The one address that needs no token: the client asks who is there before it sends one."""
    if not _NONCE.fullmatch(nonce):
        raise HTTPException(400, "Nonce inválido.")
    return PlainTextResponse(credential.proof(request.app.state.cli_token, nonce))


@router.get("/agents")
async def list_agents(request: Request) -> Response:
    core: Core = request.app.state.core
    agents = [
        {
            "id": agent.id,
            "name": agent.name,
            "paused": agent.queue_paused,
            "running": bool(core.queue.list(agent.id, statuses=["running"])),
            "queued": len(core.queue.list(agent.id, statuses=["queued"], limit=1000)),
            "approvals": len(core.approvals.pending(agent.id)),
        }
        for agent in core.agents.list()
    ]
    return _json(core, {"agents": agents})


@router.post("/tasks")
async def create_task(request: Request) -> Response:
    core: Core = request.app.state.core
    try:
        data = json.loads(await request.body())
    except (ValueError, RecursionError):
        data = None
    name, prompt = (data.get("agent"), data.get("prompt")) if isinstance(data, dict) else (0, 0)
    if not isinstance(name, str) or not isinstance(prompt, str) or not prompt.strip():
        raise HTTPException(400, "Informe o agente e o texto do pedido.")
    # Lone surrogates cannot be stored.
    prompt = prompt.encode("utf-8", "replace").decode("utf-8")
    task = core.send(_agent(core, name).id, prompt, source="cli")
    return _json(core, _task(core, task), 202)


@router.get("/tasks/{task_id}")
async def get_task(request: Request, task_id: str) -> Response:
    core: Core = request.app.state.core
    try:
        task = core.queue.get(_number(task_id))
    except LookupError as exc:
        raise NotFound("Este pedido não existe.") from exc
    return _json(core, _task(core, task))


@router.get("/routines")
async def list_routines(request: Request, agent: str | None = None) -> Response:
    core: Core = request.app.state.core
    agent_id = None if agent is None else _agent(core, agent).id
    return _json(core, {"routines": [_routine(r) for r in core.routines.list(agent_id)]})


@router.post("/routines/{routine_id}/run")
async def run_routine(request: Request, routine_id: str) -> Response:
    core: Core = request.app.state.core
    number = _number(routine_id)
    try:
        fired = core.scheduler.fire_by_hand(number)
    except LookupError as exc:
        raise NotFound("Esta rotina não existe.") from exc
    if not fired:
        raise HTTPException(
            409, "A rotina não foi disparada: está desativada, em execução ou o agente pausado."
        )
    run = core.routines.runs(number, 1)[0]  # the one it has just recorded
    if run.status == "failed":  # recorded, not raised: the clock and events have nobody to tell
        raise HTTPException(500, f"A rotina falhou ao disparar: {run.output}")
    return _json(core, {"fired": True, "task_id": run.task_id}, 202)  # a one-off run has no task


@router.get("/approvals")
async def list_approvals(request: Request) -> Response:
    core: Core = request.app.state.core
    # What the audit holds of each: never the unredacted request that the panel shows.
    approvals = [
        {
            key: getattr(approval, key)
            for key in ("id", "agent_id", "origin", "rule", "title", "reason", "created_at")
        }
        for approval in core.approvals.pending()
    ]
    return _json(core, {"approvals": approvals})


def _agent(core: Core, name: str) -> Agent:
    """By id or by name."""
    agent = core.agents.find(name) or next((a for a in core.agents.list() if a.name == name), None)
    if agent is None:
        raise NotFound("Este agente não existe.")
    return agent


def _number(text: str) -> int:
    return int(text) if _ID.fullmatch(text) else 0  # nothing has id 0


def _task(core: Core, task: Task) -> dict[str, Any]:
    # Without the prompt: until the turn is over it is stored with whatever secrets it holds.
    keys = ("id", "agent_id", "status", "source", "stop_reason", "result", "error")
    times = ("created_at", "started_at", "finished_at")
    # An agent runs one turn at a time, so what it waits for belongs to the running task.
    waiting = task.status == "running" and bool(core.approvals.pending(task.agent_id))
    agent = core.agents.find(task.agent_id)
    return {key: getattr(task, key) for key in (*keys, *times)} | {
        "waiting_approval": waiting,
        "agent_paused": agent is not None and agent.queue_paused,
    }


def _routine(routine: Routine) -> dict[str, Any]:
    keys = ("id", "agent_id", "name", "schedule_kind", "schedule_expr", "runner", "read_only")
    return {key: getattr(routine, key) for key in (*keys, "enabled", "next_run_at", "last_run_at")}


def _json(core: Core, data: dict[str, Any], status: int = 200) -> Response:
    # No secret of this run leaves here, whoever wrote it into a result or a name.
    body = json.dumps(core.audit.redact(data))
    return Response(body, status, media_type="application/json")
