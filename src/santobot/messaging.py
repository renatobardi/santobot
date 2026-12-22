"""Agent-to-agent messages, shared channels and work items with exactly one owner.

An agent waking another is limited in depth and in number per turn, so that agents cannot keep
each other busy forever while the human is away, and never reaches an agent that runs without
a human gate unless it runs without one itself.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from santobot.agents import AgentStore
from santobot.audit import Audit
from santobot.db import Database
from santobot.taskqueue import Task
from santobot.timeutil import to_iso, utcnow
from santobot.tools import JsonDict, Tool, ToolError, ToolRegistry

MAX_DEPTH = 3
MAX_TRIGGERS_PER_TURN = 5
_MAX_BODY = 8000
_MAX_TITLE = 200
_CHANNEL_NAME = re.compile(r"[a-z0-9-]{1,40}")
_HUMAN = "user"
# Modes without a human gate, each with the sender modes allowed to wake an agent in it. A
# sandboxed agent is not one of them for "full": that would be a way out of the sandbox.
_WAKERS = {"full": ("full",), "full_sandbox": ("full", "full_sandbox")}
_TOO_DEEP = "limite de encadeamento entre agentes atingido"
_TOO_MANY = "limite de mensagens/tarefas por turn atingido"

_log = logging.getLogger(__name__)


class MessagingError(ValueError):
    pass


@dataclass(frozen=True)
class Message:
    id: int
    from_agent: str
    to_agent: str
    body: str
    depth: int
    task_id: int | None
    reply_to: int | None
    created_at: str


@dataclass(frozen=True)
class Channel:
    id: int
    name: str
    created_at: str


@dataclass(frozen=True)
class ChannelMessage:
    id: int
    channel_id: int
    author: str
    body: str
    created_at: str


@dataclass(frozen=True)
class WorkItem:
    id: int
    channel_id: int
    title: str
    body: str
    owner_agent_id: str
    status: str
    created_by: str
    created_at: str
    closed_at: str | None


@dataclass(frozen=True)
class Delegation:
    id: int
    work_item_id: int
    from_agent: str
    to_agent: str
    delegated_by: str
    note: str
    created_at: str


def _text(value: str, what: str, limit: int = _MAX_BODY) -> str:
    if not value.strip():
        raise MessagingError(f"{what} em branco")
    if len(value) > limit:
        raise MessagingError(f"{what} passa de {limit} caracteres")
    return value


class Messaging:
    def __init__(
        self,
        *,
        db: Database,
        agents: AgentStore,
        audit: Audit,
        enqueue: Callable[..., Task],
        now: Callable[[], datetime] = utcnow,
    ) -> None:
        self._db = db
        self._agents = agents
        self._audit = audit
        self._enqueue = enqueue
        self._now = now

    # --- direct messages -----------------------------------------------------------------

    def send(self, from_agent: str, to_agent: str, body: str) -> Message:
        for agent_id in (from_agent, to_agent):
            if self._agents.find(agent_id) is None:
                raise MessagingError(f"agente não existe: {agent_id}")
        if from_agent == to_agent:
            raise MessagingError("um agente não pode mandar mensagem para si mesmo")
        _text(body, "mensagem")
        turn, depth = self._authorize_wake(from_agent, to_agent, "message.blocked")
        prompt = (
            f"[Mensagem do agente {from_agent}]\n{body}\n\n"
            f"(Sua resposta final desta turn será entregue a {from_agent}.)"
        )
        with self._db.transaction():
            task = self._enqueue(to_agent, prompt, source=f"agent:{from_agent}")
            message = self._insert_message(from_agent, to_agent, body, depth, task_id=task.id)
        self._audit.record(
            "message.sent",
            agent_id=from_agent,
            task_id=task.id,
            payload={
                "message_id": message.id,
                "to": to_agent,
                "depth": depth,
                "trigger_task": turn,
                "body": body,
            },
        )
        return message

    def inbox(self, agent_id: str, *, limit: int = 20) -> list[Message]:
        """Messages to the agent, newest first."""
        rows = self._db.query(
            "SELECT * FROM messages WHERE to_agent = ? ORDER BY id DESC LIMIT ?",
            (agent_id, limit),
        )
        return [Message(**dict(row)) for row in rows]

    def handle_task_finished(self, task: Task) -> None:
        """Hand the result of a message's turn back to the sender, without waking anyone."""
        try:
            self._reply(task)
        except Exception:  # it runs inside the worker loop
            _log.exception("could not deliver the reply of task %s", task.id)

    def _reply(self, task: Task) -> None:
        asked = self._db.query_opt(
            "SELECT * FROM messages m WHERE task_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM messages r WHERE r.reply_to = m.id)",
            (task.id,),
        )
        if asked is None:
            return
        if task.status != "done":
            body = f"[sem resposta: tarefa {task.status}]"
        elif task.result:
            body = task.result[:_MAX_BODY]
        else:
            return
        message = self._insert_message(
            asked["to_agent"], asked["from_agent"], body, asked["depth"], reply_to=asked["id"]
        )
        self._audit.record(
            "message.replied",
            agent_id=message.from_agent,
            task_id=task.id,
            payload={"message_id": message.id, "to": message.to_agent, "body": body},
        )

    def _insert_message(
        self,
        from_agent: str,
        to_agent: str,
        body: str,
        depth: int,
        *,
        task_id: int | None = None,
        reply_to: int | None = None,
    ) -> Message:
        created_at = self._timestamp()
        row_id = self._insert(
            "INSERT INTO messages(from_agent, to_agent, body, depth, task_id, reply_to, "
            "created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (from_agent, to_agent, body, depth, task_id, reply_to, created_at),
        )
        return Message(row_id, from_agent, to_agent, body, depth, task_id, reply_to, created_at)

    # --- channels ------------------------------------------------------------------------

    def create_channel(self, name: str, members: Iterable[str] = ()) -> Channel:
        if not _CHANNEL_NAME.fullmatch(name):
            raise MessagingError("nome de canal inválido: use a-z, 0-9 e '-', até 40")
        created_at = self._timestamp()
        with self._db.transaction():
            if self._db.query_opt("SELECT 1 FROM channels WHERE name = ?", (name,)):
                raise MessagingError(f"canal já existe: {name}")
            channel_id = self._insert(
                "INSERT INTO channels(name, created_at) VALUES (?, ?)", (name, created_at)
            )
            for agent_id in members:
                self.add_member(channel_id, agent_id)
        return Channel(channel_id, name, created_at)

    def channels(self) -> list[Channel]:
        rows = self._db.query("SELECT * FROM channels ORDER BY id")
        return [Channel(**dict(row)) for row in rows]

    def members(self, channel_id: int) -> list[str]:
        self._channel(channel_id)
        rows = self._db.query(
            "SELECT agent_id FROM channel_members WHERE channel_id = ? ORDER BY agent_id",
            (channel_id,),
        )
        return [row["agent_id"] for row in rows]

    def add_member(self, channel_id: int, agent_id: str) -> None:
        self._channel(channel_id)
        self._agents.get(agent_id)
        self._db.execute(
            "INSERT OR IGNORE INTO channel_members(channel_id, agent_id) VALUES (?, ?)",
            (channel_id, agent_id),
        )

    def remove_member(self, channel_id: int, agent_id: str) -> None:
        self._db.execute(
            "DELETE FROM channel_members WHERE channel_id = ? AND agent_id = ?",
            (channel_id, agent_id),
        )

    def post(self, channel_id: int, author: str, body: str) -> ChannelMessage:
        """A shared board: posting wakes nobody."""
        self._channel(channel_id)
        self._check_member(channel_id, author)
        _text(body, "mensagem")
        created_at = self._timestamp()
        row_id = self._insert(
            "INSERT INTO channel_messages(channel_id, author, body, created_at) "
            "VALUES (?, ?, ?, ?)",
            (channel_id, author, body, created_at),
        )
        return ChannelMessage(row_id, channel_id, author, body, created_at)

    def read(self, channel_id: int, *, limit: int = 30) -> list[ChannelMessage]:
        """The last ``limit`` messages, oldest first."""
        self._channel(channel_id)
        rows = self._db.query(
            "SELECT * FROM channel_messages WHERE channel_id = ? ORDER BY id DESC LIMIT ?",
            (channel_id, limit),
        )
        return [ChannelMessage(**dict(row)) for row in reversed(rows)]

    # --- owned work items ----------------------------------------------------------------

    def create_work_item(
        self, channel_id: int, *, title: str, body: str = "", owner: str, created_by: str
    ) -> WorkItem:
        channel = self._channel(channel_id)
        self._check_member(channel_id, created_by)
        self._check_member(channel_id, owner, human=False)
        _text(title, "título", _MAX_TITLE)
        if body:
            _text(body, "descrição")
        wake = self._authorize_item_wake(created_by, owner)
        with self._db.transaction():
            item_id = self._insert(
                "INSERT INTO work_items(channel_id, title, body, owner_agent_id, created_by, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (channel_id, title, body, owner, created_by, self._timestamp()),
            )
            item = self._item(item_id)
            task = self._wake_owner(item, channel, f"Criada por {created_by}.")
        self._record_item("work_item.created", item, created_by, task, wake)
        return item

    def delegate(self, work_item_id: int, *, to_agent: str, by: str, note: str = "") -> WorkItem:
        """The only way ownership moves."""
        item = self._open_item_of(work_item_id, by)
        self._check_member(item.channel_id, to_agent, human=False)
        if to_agent == item.owner_agent_id:
            raise MessagingError(f"{to_agent} já é o dono da tarefa")
        if note:
            _text(note, "nota")
        wake = self._authorize_item_wake(by, to_agent)
        with self._db.transaction():
            self._db.execute(
                "INSERT INTO delegations(work_item_id, from_agent, to_agent, delegated_by, "
                "note, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (item.id, item.owner_agent_id, to_agent, by, note, self._timestamp()),
            )
            self._db.execute(
                "UPDATE work_items SET owner_agent_id = ? WHERE id = ?", (to_agent, item.id)
            )
        item = self._item(item.id)
        how = f"Delegada a você por {by}."
        task = self._wake_owner(
            item, self._channel(item.channel_id), f"{how} Nota: {note}" if note else how
        )
        self._record_item("work_item.delegated", item, by, task, wake)
        return item

    def complete(self, work_item_id: int, *, by: str) -> WorkItem:
        self._open_item_of(work_item_id, by)
        self._db.execute(
            "UPDATE work_items SET status = 'done', closed_at = ? WHERE id = ?",
            (self._timestamp(), work_item_id),
        )
        item = self._item(work_item_id)
        self._record_item("work_item.completed", item, by)
        return item

    def work_items(self, channel_id: int, *, status: str | None = None) -> list[WorkItem]:
        self._channel(channel_id)
        rows = self._db.query(
            "SELECT * FROM work_items WHERE channel_id = ? AND status = COALESCE(?, status) "
            "ORDER BY id",
            (channel_id, status),
        )
        return [WorkItem(**dict(row)) for row in rows]

    def open_work_items_owned_by(self, agent_id: str) -> list[WorkItem]:
        rows = self._db.query(
            "SELECT * FROM work_items WHERE owner_agent_id = ? AND status = 'open' ORDER BY id",
            (agent_id,),
        )
        return [WorkItem(**dict(row)) for row in rows]

    def delegations(self, work_item_id: int) -> list[Delegation]:
        rows = self._db.query(
            "SELECT * FROM delegations WHERE work_item_id = ? ORDER BY id", (work_item_id,)
        )
        return [Delegation(**dict(row)) for row in rows]

    def _authorize_wake(self, actor: str, target: str, blocked: str) -> tuple[int, int]:
        """May the agent wake ``target`` now? Returns its running turn and the new depth."""

        def refuse(reason: str) -> MessagingError:
            self._audit.record(blocked, agent_id=actor, payload={"to": target, "reason": reason})
            return MessagingError(reason)

        running = self._db.query_opt(
            "SELECT id FROM tasks WHERE agent_id = ? AND status = 'running'", (actor,)
        )
        if running is None:  # e.g. a background process still holding the bridge token
            raise refuse("só é possível acionar outro agente de dentro de uma turn em execução")
        turn = int(running["id"])
        allowed = _WAKERS.get(self._agents.get(target).permission_mode)
        if allowed is not None and self._agents.get(actor).permission_mode not in allowed:
            raise refuse(
                f"{target} está em modo full e só aceita tarefas de agentes em modo full "
                "ou do usuário"
            )
        # Every accepted wake is tagged with the turn that made it, whichever the operation.
        used = self._db.query_one(
            "SELECT COUNT(*) AS n FROM events "
            "WHERE kind IN ('message.sent', 'work_item.created', 'work_item.delegated') "
            "AND json_extract(payload, '$.trigger_task') = ?",
            (turn,),
        )
        if used["n"] >= MAX_TRIGGERS_PER_TURN:
            raise refuse(_TOO_MANY)
        depth = self._depth_of(turn) + 1
        if depth > MAX_DEPTH:
            raise refuse(_TOO_DEEP)
        return turn, depth

    def _depth_of(self, task_id: int) -> int:
        """Depth of the chain that led to this turn; -1 when no agent started it."""
        message = self._db.query_opt("SELECT depth FROM messages WHERE task_id = ?", (task_id,))
        if message is not None:
            return int(message["depth"])
        # Work item turns have no message row; their depth is in the audit trail. Without
        # this, alternating messages and work items would reset the count.
        for event in self._audit.list(task_id=task_id):
            if event.kind.startswith("work_item.") and "depth" in event.payload:
                return int(event.payload["depth"])
        return -1

    def _channel(self, channel_id: int) -> Channel:
        row = self._db.query_opt("SELECT * FROM channels WHERE id = ?", (channel_id,))
        if row is None:
            raise LookupError(f"canal não existe: {channel_id}")
        return Channel(**dict(row))

    def _item(self, work_item_id: int) -> WorkItem:
        row = self._db.query_opt("SELECT * FROM work_items WHERE id = ?", (work_item_id,))
        if row is None:
            raise LookupError(f"tarefa não existe: #{work_item_id}")
        return WorkItem(**dict(row))

    def _open_item_of(self, work_item_id: int, by: str) -> WorkItem:
        """The item, if it is open and ``by`` may act on it."""
        item = self._item(work_item_id)
        if by != _HUMAN:
            if by != item.owner_agent_id:
                raise MessagingError("só o dono da tarefa ou o usuário pode fazer isso")
            self._check_member(item.channel_id, by)
        if item.status != "open":
            raise MessagingError(f"a tarefa #{item.id} já foi concluída")
        return item

    def _check_member(self, channel_id: int, agent_id: str, *, human: bool = True) -> None:
        if human and agent_id == _HUMAN:
            return
        if agent_id not in self.members(channel_id):
            raise MessagingError(f"{agent_id} não é membro do canal")

    def _authorize_item_wake(self, actor: str, target: str) -> tuple[int, int] | None:
        """None for the human, who is not limited."""
        if actor == _HUMAN:
            return None
        return self._authorize_wake(actor, target, "work_item.blocked")

    def _wake_owner(self, item: WorkItem, channel: Channel, how: str) -> Task:
        prompt = (
            f"[Tarefa #{item.id} no canal {channel.name}] {item.title}\n{how}\n"
            f"{item.body}\n\n"
            "(Você é o dono desta tarefa e só o dono trabalha nela. Para passá-la adiante use "
            f"santo_task_delegate; ao terminar, santo_task_complete, com task_id {item.id}.)"
        )
        return self._enqueue(
            item.owner_agent_id, prompt, source=f"channel:{channel.name}", work_item_id=item.id
        )

    def _record_item(
        self,
        kind: str,
        item: WorkItem,
        by: str,
        task: Task | None = None,
        wake: tuple[int, int] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "work_item_id": item.id,
            "title": item.title,
            "owner": item.owner_agent_id,
            "by": by,
        }
        if wake is not None:
            payload["trigger_task"], payload["depth"] = wake
        self._audit.record(
            kind,
            agent_id=item.owner_agent_id,
            task_id=None if task is None else task.id,
            payload=payload,
        )

    def _insert(self, sql: str, params: tuple[object, ...]) -> int:
        row_id = self._db.execute(sql, params).lastrowid
        assert row_id is not None  # an INSERT always sets it
        return row_id

    def _timestamp(self) -> str:
        return to_iso(self._now())


# --- tools ---------------------------------------------------------------------------------


def _flat(text: str) -> str:
    """One entry per line: a multi-line body could otherwise pass for other entries."""
    return " ⏎ ".join(text.splitlines())


def _schema(properties: JsonDict, *required: str) -> JsonDict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


_TEXT: JsonDict = {"type": "string", "minLength": 1, "maxLength": _MAX_BODY}
_NAME: JsonDict = {"type": "string"}
_LIMIT: JsonDict = {"type": "integer", "minimum": 1, "maximum": 50}
_ID: JsonDict = {"type": "integer", "minimum": 1}


def register_messaging_tools(
    registry: ToolRegistry, messaging: Messaging, agents: AgentStore
) -> None:
    def joined(agent_id: str, name: str) -> int:
        """Id of the channel, which the calling agent must belong to."""
        for channel in messaging.channels():
            if channel.name == name and agent_id in messaging.members(channel.id):
                return channel.id
        raise ToolError(f"canal não encontrado ou você não é membro: {name}")

    async def list_agents(agent_id: str, arguments: JsonDict) -> str:
        lines = [f"{a.id} — {a.name}" for a in agents.list() if a.id != agent_id]
        return "\n".join(lines) or "Nenhum outro agente."

    async def send_message(agent_id: str, arguments: JsonDict) -> str:
        message = messaging.send(agent_id, arguments["to"], arguments["message"])
        return (
            f"Mensagem #{message.id} na fila de {message.to_agent}. A resposta chegará na sua "
            "caixa de entrada (santo_read_messages) depois que a turn dele terminar."
        )

    async def read_messages(agent_id: str, arguments: JsonDict) -> str:
        lines = []
        for m in messaging.inbox(agent_id, limit=arguments.get("limit", 20)):
            reply = "" if m.reply_to is None else f" [resposta a #{m.reply_to}]"
            lines.append(f"#{m.id} de {m.from_agent}{reply}: {_flat(m.body)}")
        return "\n".join(lines) or "Nenhuma mensagem."

    async def channel_read(agent_id: str, arguments: JsonDict) -> str:
        channel_id = joined(agent_id, arguments["channel"])
        posts = messaging.read(channel_id, limit=arguments.get("limit", 30))
        items = messaging.work_items(channel_id, status="open")
        lines = ["Mensagens:", *(f"{p.author}: {_flat(p.body)}" for p in posts)]
        lines.append("Tarefas abertas:")
        lines += [f"#{i.id} [dono: {i.owner_agent_id}] {_flat(i.title)}" for i in items]
        return "\n".join(lines)

    async def channel_post(agent_id: str, arguments: JsonDict) -> str:
        channel_id = joined(agent_id, arguments["channel"])
        messaging.post(channel_id, agent_id, arguments["message"])
        return "Publicado no canal."

    async def task_create(agent_id: str, arguments: JsonDict) -> str:
        item = messaging.create_work_item(
            joined(agent_id, arguments["channel"]),
            title=arguments["title"],
            body=arguments.get("body", ""),
            owner=arguments.get("owner", agent_id),
            created_by=agent_id,
        )
        return f"Tarefa #{item.id} criada; dono: {item.owner_agent_id}."

    async def task_delegate(agent_id: str, arguments: JsonDict) -> str:
        item = messaging.delegate(
            arguments["task_id"],
            to_agent=arguments["to"],
            by=agent_id,
            note=arguments.get("note", ""),
        )
        return f"Tarefa #{item.id} delegada; novo dono: {item.owner_agent_id}."

    async def task_complete(agent_id: str, arguments: JsonDict) -> str:
        item = messaging.complete(arguments["task_id"], by=agent_id)
        return f"Tarefa #{item.id} concluída."

    def add(
        name: str,
        description: str,
        schema: JsonDict,
        handler: Callable[[str, JsonDict], Awaitable[str]],
        *,
        read_only: bool = False,
    ) -> None:
        async def guarded(agent_id: str, arguments: JsonDict) -> str:
            try:
                return await handler(agent_id, arguments)
            except (MessagingError, LookupError) as exc:
                raise ToolError(str(exc)) from exc

        registry.register(Tool(name, description, schema, guarded, read_only))

    add(
        "santo_list_agents",
        "List the other agents you can message, one 'id — name' per line.",
        _schema({}),
        list_agents,
        read_only=True,
    )
    add(
        "santo_send_message",
        "Ask another agent for something. It is queued as a new turn for them; their final "
        "answer arrives later in your inbox (santo_read_messages), not in this call.",
        _schema({"to": _NAME, "message": _TEXT}, "to", "message"),
        send_message,
    )
    add(
        "santo_read_messages",
        "Read your inbox, newest first: messages and replies from other agents.",
        _schema({"limit": _LIMIT}),
        read_messages,
        read_only=True,
    )
    add(
        "santo_channel_read",
        "Read the latest messages of a shared channel and its open tasks with their owners.",
        _schema({"channel": _NAME, "limit": _LIMIT}, "channel"),
        channel_read,
        read_only=True,
    )
    add(
        "santo_channel_post",
        "Post a message on a shared channel you belong to. It wakes no one.",
        _schema({"channel": _NAME, "message": _TEXT}, "channel", "message"),
        channel_post,
    )
    add(
        "santo_task_create",
        "Create a task in a channel with exactly one owner (you, if omitted). The owner gets "
        "a new turn to work on it.",
        _schema(
            {
                "channel": _NAME,
                "title": {"type": "string", "minLength": 1, "maxLength": _MAX_TITLE},
                "body": {"type": "string", "maxLength": _MAX_BODY},
                "owner": _NAME,
            },
            "channel",
            "title",
        ),
        task_create,
    )
    add(
        "santo_task_delegate",
        "Hand a task you own over to another member of its channel, who gets a new turn.",
        _schema(
            {"task_id": _ID, "to": _NAME, "note": {"type": "string", "maxLength": _MAX_BODY}},
            "task_id",
            "to",
        ),
        task_delegate,
    )
    add(
        "santo_task_complete",
        "Mark a task you own as done.",
        _schema({"task_id": _ID}, "task_id"),
        task_complete,
    )
