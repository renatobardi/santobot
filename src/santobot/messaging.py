"""Agent-to-agent messages, shared channels and work items with exactly one owner.

An agent waking another is limited in depth, in number per turn and in total per request, so
that agents cannot keep each other busy forever while the human is away. It never wakes an agent
allowed to do more than itself or held back by less, and a sandboxed agent wakes only sandboxed
ones. A channel message that fires another agent's routine counts as waking it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from santobot.agents import Agent, AgentStore
from santobot.audit import Audit
from santobot.db import Database
from santobot.permissions.modes import PermissionMode
from santobot.permissions.rules import Rule, RuleKind, RuleSyntaxError, parse_rule
from santobot.redact import redact
from santobot.taskqueue import Task
from santobot.timeutil import to_iso, utcnow
from santobot.tools import JsonDict, Tool, ToolError, ToolRegistry

MAX_DEPTH = 3
MAX_TRIGGERS_PER_TURN = 5
MAX_TURNS_PER_ROOT = 20
_MAX_BODY = 8000
_MAX_TITLE = 200
_CHANNEL_NAME = re.compile(r"[a-z0-9-]{1,40}")
_HUMAN = "user"


def _by(actor: str) -> str:
    """Who did it, in a prompt the human also reads: never the identifier of the human."""
    return "pelo usuário" if actor == _HUMAN else f"por {actor}"


# Categories that release something of the agent's own workspace.
_WORKSPACE_CATEGORIES = frozenset({"workspace_read", "shell_read", "build_test"})
# How much each permission mode releases without asking; higher releases more.
_MODE_RANK = {"ask": 0, "accept_edits": 1, "smart": 2, "full_sandbox": 3, "full": 4}
_UNCONFIRMED = "não foi possível confirmar quem fez este pedido"
_TOO_DEEP = "limite de encadeamento entre agentes atingido"
_TOO_MANY = "limite de mensagens/tarefas por turn atingido"
_TOO_MANY_PER_ROOT = "limite total de turns entre agentes para este pedido atingido"
_PROACTIVITY_OFF = "a proatividade do agente está desligada"
# Audit events that record the turn an agent message or work item created.
_WAKE_KINDS = "('message.sent', 'work_item.created', 'work_item.delegated', 'routine.fired')"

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


def _parsed(rule: str) -> Rule | None:
    try:
        return parse_rule(rule)
    except RuleSyntaxError:
        return None


def _relative(rule: Rule | None) -> bool:
    """Whether what the rule covers depends on the workspace of whoever holds it."""
    if rule is None or rule.kind not in (RuleKind.READ, RuleKind.WRITE):
        return False
    return not Path(os.path.expanduser(rule.pattern)).is_absolute()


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
        cancel_work_item: Callable[[int, str], Awaitable[None]] | None = None,
        now: Callable[[], datetime] = utcnow,
        effective_mode: Callable[[str], PermissionMode] | None = None,
    ) -> None:
        self._db = db
        self._agents = agents
        self._audit = audit
        self._enqueue = enqueue
        self._cancel_work_item = cancel_work_item
        self._cancelling: set[asyncio.Future[None]] = set()
        self._now = now
        self._effective_mode = effective_mode
        self._post_listeners: list[Callable[[Channel, list[str], str, str], None]] = []

    # --- direct messages -----------------------------------------------------------------

    def send(self, from_agent: str, to_agent: str, body: str) -> Message:
        for agent_id in (from_agent, to_agent):
            if self._agents.find(agent_id) is None:
                raise MessagingError(f"agente não existe: {agent_id}")
        if from_agent == to_agent:
            raise MessagingError("um agente não pode mandar mensagem para si mesmo")
        body = redact(_text(body, "mensagem"))
        wake = self._authorize_wake(from_agent, to_agent, "message.blocked")
        prompt = (
            f"[Mensagem do agente {from_agent}]\n{body}\n\n"
            f"(Sua resposta final desta turn será entregue a {from_agent}.)"
        )
        with self._db.transaction():
            task = self._enqueue(to_agent, prompt, source=f"agent:{from_agent}")
            message = self._insert_message(
                from_agent, to_agent, body, wake["depth"], task_id=task.id
            )
            # Inside the transaction: the limits and may_run() are computed from this event.
            self._audit.record(
                "message.sent",
                agent_id=from_agent,
                task_id=task.id,
                payload={"message_id": message.id, "to": to_agent, "body": body, **wake},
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
            body = f"[sem resposta: pedido {task.status}]"
        elif task.result and task.result.strip():
            body = redact(task.result)[:_MAX_BODY]
        else:
            body = "[pedido concluído sem texto]"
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

    def turn_origin(self, agent_id: str) -> dict[str, Any] | None:
        """What something scheduled now must carry from the running turn; None without one.

        The sender and whoever started the chain keep the wake rule on it, depth, root and
        follow-up count keep the limits, and the work item keeps it from outliving the agent's
        ownership.
        """
        row = self._db.query_opt(
            "SELECT id, source, work_item_id FROM tasks WHERE agent_id = ? AND status = 'running'",
            (agent_id,),
        )
        if row is None:
            return None
        wake = self._wake_event(row["id"]) or {}
        origin: dict[str, Any] = {key: wake[key] for key in ("depth", "followup") if key in wake}
        origin["root"] = wake.get("root", row["id"])
        # Carried, not looked up: the root turn goes with its agent when that one is deleted.
        origin["root_by"] = wake.get("root_by", agent_id)
        kind, _, name = row["source"].partition(":")
        sender = name if kind == "agent" else wake.get("by")
        if sender and sender != _HUMAN:
            origin["by"] = sender
        if row["work_item_id"] is not None:
            origin["work_item_id"] = row["work_item_id"]
        return origin

    def may_run(self, task: Task) -> str | None:
        """Why a queued turn must not start any more, or None. Checked when it is claimed."""
        blocked = "message.blocked"
        sender: str | None = None
        starter: str | None = None  # of the chain a follow-up came from
        reason: str | None = None
        if task.work_item_id is not None:
            blocked = "work_item.blocked"
            reason = self._stale_item_reason(task.work_item_id, task.agent_id)
        if reason is None:
            if task.source.startswith("agent:"):
                sender = task.source.removeprefix("agent:")
            elif task.source.startswith("routine:"):  # fired by the clock, or by someone
                blocked = "routine.blocked"  # tells the scheduler that this was no failure
                wake = self._wake_event(task.id)
                if wake is None:
                    reason = _UNCONFIRMED
                elif wake.get("origin") == "followup" and self._proactivity_off(task.agent_id):
                    reason = _PROACTIVITY_OFF
                else:
                    sender = wake.get("by")
                    if wake.get("origin") == "followup":
                        starter = wake.get("root_by")
            elif task.source.startswith("channel:"):
                wake = self._wake_event(task.id)
                if wake is None:
                    reason = _UNCONFIRMED
                elif wake["by"] != _HUMAN:
                    sender = wake["by"]
        if sender is not None:
            reason = self._escalation(sender, task.agent_id)
        # Up to a month may have passed: who is further back than the sender is checked too.
        if reason is None and starter and (reason := self._escalation(starter, task.agent_id)):
            sender = starter
        if reason is not None:
            self._audit.record(
                blocked,
                agent_id=sender or task.agent_id,
                task_id=task.id,
                payload={"to": task.agent_id, "reason": reason},
            )
        return reason

    def _proactivity_off(self, agent_id: str) -> bool:
        agent = self._agents.find(agent_id)
        return agent is not None and not agent.proactive

    # --- channels ------------------------------------------------------------------------

    def on_post(self, listener: Callable[[Channel, list[str], str, str], None]) -> None:
        """Called with the channel, its members, the author and the body of every message."""
        self._post_listeners.append(listener)

    def refuse_routine_wake(self, sender: str, target: str) -> str | None:
        """Why a chain that ``sender`` started may not go on in ``target``, or None.

        The permission rule alone: the sender's turn that posted is usually over by now.
        """
        if reason := self._escalation(sender, target):
            self._audit.record(
                "routine.blocked", agent_id=sender, payload={"to": target, "reason": reason}
            )
        return reason

    def authorize_routine_wake(self, author: str, agent_id: str) -> dict[str, Any]:
        """May ``author`` fire a routine of ``agent_id``? The rule and limits of a message."""
        return self._authorize_wake(author, agent_id, "routine.blocked")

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
        """A shared board: posting wakes nobody, but routines may be listening."""
        channel = self._channel(channel_id)
        self._check_member(channel_id, author)
        body = redact(_text(body, "mensagem"))
        created_at = self._timestamp()
        row_id = self._insert(
            "INSERT INTO channel_messages(channel_id, author, body, created_at) "
            "VALUES (?, ?, ?, ?)",
            (channel_id, author, body, created_at),
        )
        members = self.members(channel_id)
        for listener in self._post_listeners:
            try:
                listener(channel, members, author, body)
            except Exception:  # the message is posted whatever becomes of who listens
                _log.exception("a channel listener failed")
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
        title = redact(_text(title, "título", _MAX_TITLE))
        if body:
            body = redact(_text(body, "descrição"))
        wake = self._authorize_item_wake(created_by, owner)
        with self._db.transaction():
            item_id = self._insert(
                "INSERT INTO work_items(channel_id, title, body, owner_agent_id, created_by, "
                "created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (channel_id, title, body, owner, created_by, self._timestamp()),
            )
            item = self._item(item_id)
            task = self._wake_owner(item, channel, f"Criada {_by(created_by)}.")
            self._record_item("work_item.created", item, created_by, task, wake)
        return item

    def delegate(self, work_item_id: int, *, to_agent: str, by: str, note: str = "") -> WorkItem:
        """The only way ownership moves."""
        item = self._open_item_of(work_item_id, by)
        self._check_member(item.channel_id, to_agent, human=False)
        if to_agent == item.owner_agent_id:
            raise MessagingError(f"{to_agent} já é o dono da tarefa")
        if note:
            note = redact(_text(note, "nota"))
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
            old_owner, item = item.owner_agent_id, self._item(item.id)
            how = f"Delegada a você {_by(by)}."
            task = self._wake_owner(
                item, self._channel(item.channel_id), f"{how} Nota: {note}" if note else how
            )
            self._record_item("work_item.delegated", item, by, task, wake)
        self._drop_turns(item.id, old_owner, by=by)
        return item

    def complete(self, work_item_id: int, *, by: str) -> WorkItem:
        self._open_item_of(work_item_id, by)
        self._db.execute(
            "UPDATE work_items SET status = 'done', closed_at = ? WHERE id = ?",
            (self._timestamp(), work_item_id),
        )
        item = self._item(work_item_id)
        self._record_item("work_item.completed", item, by)
        self._drop_turns(item.id, item.owner_agent_id, by=by)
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

    def _authorize_wake(self, actor: str, target: str, blocked: str) -> dict[str, Any]:
        """May the agent wake ``target`` now? Returns what its wake event must record."""

        def refuse(reason: str) -> MessagingError:
            self._audit.record(blocked, agent_id=actor, payload={"to": target, "reason": reason})
            return MessagingError(reason)

        running = self._db.query_opt(
            "SELECT id FROM tasks WHERE agent_id = ? AND status = 'running'", (actor,)
        )
        if running is None:  # e.g. a background process still holding the bridge token
            raise refuse("só é possível acionar outro agente de dentro de uma turn em execução")
        turn = int(running["id"])
        if reason := self._escalation(actor, target):
            raise refuse(reason)
        # Every accepted wake is tagged with the turn that made it, whichever the operation.
        if self._wakes("trigger_task", turn) >= MAX_TRIGGERS_PER_TURN:
            raise refuse(_TOO_MANY)
        # A turn no agent asked for is the root of its own chain.
        origin = self._wake_event(turn) or {}
        depth = origin.get("depth", -1) + 1
        root = origin.get("root", turn)
        if depth > MAX_DEPTH:
            raise refuse(_TOO_DEEP)
        if self._wakes("root", root) >= MAX_TURNS_PER_ROOT:
            raise refuse(_TOO_MANY_PER_ROOT)
        carried = {"followup": origin["followup"]} if "followup" in origin else {}
        root_by = origin.get("root_by", actor)
        return {"trigger_task": turn, "depth": depth, "root": root, "root_by": root_by, **carried}

    def _escalation(self, sender_id: str, target_id: str) -> str | None:
        """Why waking ``target`` would give ``sender`` more power than it has, or None."""
        sender, target = self._agents.find(sender_id), self._agents.find(target_id)
        if sender is None or target is None:
            return f"o agente {sender_id if sender is None else target_id} não existe mais"
        if sender_id == target_id:
            return None
        mine, theirs = self._mode(sender), self._mode(target)
        if _MODE_RANK[theirs] > _MODE_RANK[mine]:
            if theirs in ("full", "full_sandbox"):
                return (
                    f"{target_id} está em modo total e só aceita pedidos de agentes em modo total "
                    "ou do usuário"
                )
            return f"{target_id} está em um modo de permissão mais amplo que o de {sender_id}"
        same_workspace = sender.workspace.resolve() == target.workspace.resolve()
        restrictions = self._restrictions(sender_id)
        held = self._restrictions(target_id)
        for effect, rule in restrictions:
            covered = ("deny", rule) in held or (effect == "ask" and ("ask", rule) in held)
            parsed = _parsed(rule)
            # A leading "**/" also holds outside the workspace, so it means the same in any.
            anywhere = parsed is not None and parsed.pattern.startswith("**/")
            if not covered or (_relative(parsed) and not anywhere and not same_workspace):
                return f"{target_id} não tem todas as regras deny/ask de {sender_id}"
        if mine == "full" and not restrictions:  # it already does anything without asking
            return None
        if not same_workspace and self._holds_workspace(target, theirs):
            return (
                f"{target_id} tem acesso a uma pasta de trabalho que {sender_id} não pode acessar"
            )
        if mine == "full":
            return None
        if mine == "full_sandbox" and theirs != "full_sandbox":
            return f"{sender_id} está em sandbox e só pode acionar agentes também em sandbox"
        if self._grants(target_id) - self._grants(sender_id):
            return f"{target_id} tem permissões que {sender_id} não tem (categorias ou regras)"
        return None

    def _mode(self, agent: Agent) -> str:
        """The mode in force, which policy may have lowered below the stored one."""
        if self._effective_mode is None:
            return agent.permission_mode
        return self._effective_mode(agent.id)

    def _restrictions(self, agent_id: str) -> set[tuple[str, str]]:
        """The agent's deny and ask rules, canonical so that spelling does not matter."""
        found = set()
        for stored in self._agents.rules(agent_id):
            if stored.effect != "allow":
                parsed = _parsed(stored.rule)
                found.add((stored.effect, stored.rule if parsed is None else parsed.text))
        return found

    def _holds_workspace(self, agent: Agent, mode: str) -> bool:
        """Whether the agent may use its workspace in ways that someone outside it may not."""
        allowed = (r.rule for r in self._agents.rules(agent.id) if r.effect == "allow")
        if any(_relative(_parsed(rule)) for rule in allowed):
            return True
        # The scratch folder SantoBot made for it holds only its own work, not the user's.
        # The expected path is not resolved: a link planted there does not count.
        if agent.workspace.resolve() == self._agents.home / "agents" / agent.id / "workspace":
            return False
        return _MODE_RANK[mode] >= _MODE_RANK["accept_edits"] or bool(
            self._agents.categories(agent.id) & _WORKSPACE_CATEGORIES
        )

    def _grants(self, agent_id: str) -> set[tuple[str, str]]:
        """What the agent has pre-approved: its categories and allow rules."""
        allowed = (r.rule for r in self._agents.rules(agent_id) if r.effect == "allow")
        return {("category", c) for c in self._agents.categories(agent_id)} | {
            ("rule", rule) for rule in allowed
        }

    def _wakes(self, field: str, task_id: int) -> int:
        """How many accepted wakes carry this turn as their ``trigger_task`` or ``root``."""
        row = self._db.query_one(
            # Only the fixed list of kinds is interpolated; values are bound.
            f"SELECT COUNT(*) AS n FROM events WHERE kind IN {_WAKE_KINDS} "  # noqa: S608
            "AND json_extract(payload, ?) = ?",
            (f"$.{field}", task_id),
        )
        return int(row["n"])

    def _wake_event(self, task_id: int) -> JsonDict | None:
        """Payload of the event recording the message or work item that created this turn."""
        row = self._db.query_opt(
            f"SELECT payload FROM events WHERE task_id = ? AND kind IN {_WAKE_KINDS}",  # noqa: S608
            (task_id,),
        )
        if row is None:
            return None
        payload: JsonDict = json.loads(row["payload"])
        return payload

    def _stale_item_reason(self, work_item_id: int, agent_id: str) -> str | None:
        try:
            item = self._item(work_item_id)
        except LookupError as exc:
            return str(exc)
        if item.status != "open":
            return f"a tarefa #{item.id} já foi concluída"
        if item.owner_agent_id != agent_id:
            return f"a tarefa #{item.id} passou para outro dono"
        return None

    def _drop_turns(self, work_item_id: int, agent_id: str, *, by: str) -> None:
        """Cancel the turns that ``agent_id`` still has for an item that is no longer its."""
        if self._cancel_work_item is None:
            return
        rows = self._db.query(
            "SELECT status FROM tasks WHERE work_item_id = ? AND agent_id = ? "
            "AND status IN ('queued', 'running')",
            (work_item_id, agent_id),
        )
        # The owner acting from its own turn must not have it killed under its feet; anything
        # it left in the queue is refused by may_run() when claimed.
        if not rows or (by == agent_id and any(row["status"] == "running" for row in rows)):
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:  # no loop, no running turn; may_run() covers the queue
            return
        pending = asyncio.ensure_future(self._cancel_work_item(work_item_id, agent_id))
        self._cancelling.add(pending)
        pending.add_done_callback(self._cancel_done)

    def _cancel_done(self, pending: asyncio.Future[None]) -> None:
        self._cancelling.discard(pending)
        if not pending.cancelled() and (error := pending.exception()) is not None:
            _log.error("could not cancel the turns of a work item", exc_info=error)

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

    def _authorize_item_wake(self, actor: str, target: str) -> dict[str, Any] | None:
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
        wake: dict[str, Any] | None = None,
    ) -> None:
        payload: dict[str, Any] = {
            "work_item_id": item.id,
            "title": item.title,
            "owner": item.owner_agent_id,
            "by": by,
        }
        if wake is not None:
            payload.update(wake)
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
        "Post a message on a shared channel you belong to. It queues no turn by itself, but it "
        "may fire a routine of another member that listens to the channel.",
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
