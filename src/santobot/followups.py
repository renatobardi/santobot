"""Follow-ups: one-shot routines that an agent schedules for itself.

Nothing of the agent's permissions is stored with them: the turn of a follow-up is judged by
whatever the agent holds when it runs.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, timedelta

from santobot.agents import AgentStore
from santobot.audit import Audit
from santobot.messaging import Messaging
from santobot.redact import redact
from santobot.routines import (
    FOLLOWUP_CEILING,
    MAX_FOLLOWUPS_PER_ROOT,
    Routine,
    RoutineStore,
)
from santobot.schedule import ScheduleError
from santobot.tools import JsonDict, Tool, ToolError, ToolRegistry

MAX_PENDING = 10
MIN_AHEAD = timedelta(seconds=60)
MAX_AHEAD = timedelta(days=30)
MAX_REQUEST = 2000
# How many follow-ups may follow one another with nobody else asking for anything.
MAX_CHAIN_DEPTH = 5
_MAX_NAME = 40


def _schema(properties: JsonDict) -> JsonDict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


def register_followup_tools(
    registry: ToolRegistry,
    *,
    routines: RoutineStore,
    agents: AgentStore,
    messaging: Messaging,
    audit: Audit,
) -> None:
    def record(kind: str, routine: Routine) -> None:
        payload = {"routine_id": routine.id, "name": routine.name}
        audit.record(kind, agent_id=routine.agent_id, payload=payload)

    def check_time(when: str) -> None:
        now = routines.now()
        try:
            instant = routines.once_at(when)
            ahead = None if instant is None else instant.astimezone(UTC) - now
        except ScheduleError as exc:
            raise ToolError(str(exc)) from exc
        except OverflowError as exc:  # a year at the edge of what a date can hold
            raise ToolError("Data e hora inválidas.") from exc
        current = f"Agora são {routines.local_time(now)}."
        if ahead is None:
            raise ToolError(f"Essa data e hora já passou. {current}")
        if ahead < MIN_AHEAD:
            raise ToolError(f"O retorno precisa ser daqui a pelo menos 60 segundos. {current}")
        if ahead > MAX_AHEAD:
            raise ToolError(
                f"O retorno pode ser no máximo daqui a {MAX_AHEAD.days} dias. {current}"
            )

    async def create(agent_id: str, arguments: JsonDict) -> str:
        if not agents.get(agent_id).proactive:
            raise ToolError("Proatividade desligada pelo usuário: nada foi agendado.")
        when, request = arguments["when"], redact(arguments["request"])
        if not request.strip():
            raise ToolError("argument 'request' must not be blank")
        check_time(when)
        if len(routines.pending_followups(agent_id)) >= MAX_PENDING:
            raise ToolError(f"Limite de {MAX_PENDING} retornos pendentes atingido.")
        origin = messaging.turn_origin(agent_id)
        if origin is None:
            raise ToolError("Nenhum pedido em execução para este agente.")
        origin["followup"] = origin.get("followup", 0) + 1
        if origin["followup"] > MAX_CHAIN_DEPTH:
            raise ToolError(f"Limite de {MAX_CHAIN_DEPTH} retornos seguidos atingido.")
        if routines.followup_firings(origin["root"]) >= MAX_FOLLOWUPS_PER_ROOT:
            raise ToolError(f"{FOLLOWUP_CEILING[0].upper()}{FOLLOWUP_CEILING[1:]}.")
        title = " ".join(request.split())
        if len(title) > _MAX_NAME:
            title = f"{title[:_MAX_NAME].rstrip()}…"
        routine = routines.create(
            agent_id,
            name=f"Retorno: {title}",
            prompt=request,
            schedule_kind="once",
            schedule_expr=when,
            origin=origin,
        )
        record("routine.followup_created", routine)
        return f"Retorno #{routine.id} agendado para {when}."

    async def list_pending(agent_id: str, arguments: JsonDict) -> str:
        lines = [
            f"#{r.id} em {r.schedule_expr}: {' ⏎ '.join(r.prompt.splitlines())}"
            for r in routines.pending_followups(agent_id)
        ]
        return "\n".join(lines) or "Nenhum retorno pendente."

    async def cancel(agent_id: str, arguments: JsonDict) -> str:
        wanted = arguments["id"]
        found = next((r for r in routines.pending_followups(agent_id) if r.id == wanted), None)
        if found is None:
            raise ToolError(f"retorno pendente não existe: #{wanted}")
        routines.delete(found.id)
        record("routine.followup_cancelled", found)
        return f"Retorno #{found.id} cancelado."

    def add(
        name: str,
        description: str,
        properties: JsonDict,
        handler: Callable[[str, JsonDict], Awaitable[str]],
        *,
        read_only: bool = False,
    ) -> None:
        registry.register(Tool(name, description, _schema(properties), handler, read_only))

    add(
        "santo_followup_create",
        "Schedule one later turn for yourself, to come back to something. It fires once, only "
        "while SantoBot is open, and runs with the permissions you have at that moment. At most "
        f"{MAX_PENDING} pending, at least {int(MIN_AHEAD.total_seconds())} seconds and at most "
        f"{MAX_AHEAD.days} days ahead.",
        {
            "when": {
                "type": "string",
                "description": "Local date and time of this computer, ISO-8601: 2027-01-31T14:30",
            },
            "request": {"type": "string", "minLength": 1, "maxLength": MAX_REQUEST},
        },
        create,
    )
    add(
        "santo_followup_list",
        "List your pending follow-ups, soonest first.",
        {},
        list_pending,
        read_only=True,
    )
    add(
        "santo_followup_cancel",
        "Cancel one of your pending follow-ups.",
        {"id": {"type": "integer", "minimum": 1}},
        cancel,
    )
