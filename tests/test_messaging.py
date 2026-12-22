from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import replace
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider
from santobot.agents import AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.db import Database
from santobot.messaging import (
    MAX_DEPTH,
    MAX_TRIGGERS_PER_TURN,
    Messaging,
    MessagingError,
    register_messaging_tools,
)
from santobot.permissions.policy import OrgPolicy
from santobot.runtime import AgentRuntime, RuntimeDeps
from santobot.supervisor import Supervisor
from santobot.taskqueue import Task, TaskQueue
from santobot.tools import ToolError, ToolRegistry

NAMES = ("ana", "bob", "caio", "duda", "eva", "fabi")


class Box:
    """Messaging over a real database, with an enqueue that only records."""

    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.db = db
        self.agents = AgentStore(db, tmp_path / "home")
        for name in NAMES:
            self.agents.create(name)
        self.audit = Audit(db, tmp_path / "logs")
        self.queue = TaskQueue(db)
        self.sent: list[Task] = []
        self.messaging = Messaging(
            db=db, agents=self.agents, audit=self.audit, enqueue=self.enqueue
        )
        self.tools = ToolRegistry()
        register_messaging_tools(self.tools, self.messaging, self.agents)
        # Agents only act from inside a turn: each one is busy with something the human asked.
        for name in NAMES:
            self.new_turn(name)

    def new_turn(self, agent_id: str) -> None:
        self.start(self.queue.enqueue(agent_id, "do humano"))

    def idle(self, agent_id: str) -> None:
        self.db.execute(
            "UPDATE tasks SET status = 'done' WHERE agent_id = ? AND status = 'running'",
            (agent_id,),
        )

    def enqueue(
        self, agent_id: str, prompt: str, *, source: str = "user", work_item_id: int | None = None
    ) -> Task:
        task = self.queue.enqueue(agent_id, prompt, source=source, work_item_id=work_item_id)
        self.sent.append(task)
        return task

    def start(self, task: Task) -> None:
        """Make the task the one its agent is processing right now."""
        self.idle(task.agent_id)
        self.db.execute("UPDATE tasks SET status = 'running' WHERE id = ?", (task.id,))

    def kinds(self, prefix: str) -> list[str]:
        return [e.kind for e in self.audit.list() if e.kind.startswith(prefix)]

    def channel(self, *members: str) -> int:
        return self.messaging.create_channel("obra", members or ("ana", "bob", "caio")).id

    async def call(self, caller: str, tool: str, /, **arguments: Any) -> str:
        return await self.tools.call(caller, tool, arguments)


@pytest.fixture
def box(db: Database, tmp_path: Path) -> Box:
    return Box(db, tmp_path)


# --- direct messages -----------------------------------------------------------------


def test_send_enqueues_one_turn_for_the_recipient(box: Box) -> None:
    message = box.messaging.send("ana", "bob", "revise o PR")
    [task] = box.sent
    assert (task.agent_id, task.source) == ("bob", "agent:ana")
    assert task.prompt == (
        "[Mensagem do agente ana]\nrevise o PR\n\n"
        "(Sua resposta final desta turn será entregue a ana.)"
    )
    assert (message.task_id, message.depth, message.reply_to) == (task.id, 0, None)
    assert box.messaging.inbox("bob") == [message]
    assert box.messaging.inbox("ana") == []
    assert box.kinds("message.") == ["message.sent"]


@pytest.mark.parametrize(
    ("sender", "to", "body"),
    [
        ("ana", "ana", "eu"),
        ("ana", "zeca", "oi"),
        ("zeca", "ana", "oi"),
        ("ana", "bob", "   "),
        ("ana", "bob", "a" * 8001),
    ],
)
def test_send_rejects(box: Box, sender: str, to: str, body: str) -> None:
    with pytest.raises(MessagingError):
        box.messaging.send(sender, to, body)
    assert box.sent == []


def test_body_of_8000_is_accepted(box: Box) -> None:
    assert box.messaging.send("ana", "bob", "a" * 8000).body == "a" * 8000


def test_inbox_is_newest_first_and_limited(box: Box) -> None:
    for text in ("um", "dois", "três"):
        box.messaging.send("ana", "bob", text)
    assert [m.body for m in box.messaging.inbox("bob", limit=2)] == ["três", "dois"]


def test_chain_is_blocked_past_the_limit(box: Box) -> None:
    for depth, (sender, to) in enumerate(pairwise(NAMES)):
        if depth > MAX_DEPTH:
            with pytest.raises(MessagingError, match="limite de encadeamento"):
                box.messaging.send(sender, to, "passe adiante")
        else:
            assert box.messaging.send(sender, to, "passe adiante").depth == depth
            box.start(box.sent[-1])
    assert len(box.sent) == MAX_DEPTH + 1
    assert box.kinds("message.")[-1] == "message.blocked"


def test_ping_pong_is_blocked(box: Box) -> None:
    sender, to = "ana", "bob"
    with pytest.raises(MessagingError):
        for _ in range(20):
            box.messaging.send(sender, to, "ping")
            box.start(box.sent[-1])
            sender, to = to, sender
    assert len(box.sent) == MAX_DEPTH + 1


def test_turn_from_the_user_resets_the_depth(box: Box) -> None:
    box.messaging.send("ana", "bob", "um")
    box.start(box.sent[-1])
    box.new_turn("bob")
    assert box.messaging.send("bob", "ana", "dois").depth == 0


def _finished(task: Task, status: str = "done", result: str | None = "feito") -> Task:
    return replace(task, status=status, result=result)


def test_result_comes_back_without_a_new_turn(box: Box) -> None:
    asked = box.messaging.send("ana", "bob", "faça")
    box.messaging.handle_task_finished(_finished(box.sent[0]))
    box.messaging.handle_task_finished(_finished(box.sent[0]))
    [reply] = box.messaging.inbox("ana")
    assert (reply.from_agent, reply.body, reply.reply_to) == ("bob", "feito", asked.id)
    assert (reply.depth, reply.task_id) == (asked.depth, None)
    assert len(box.sent) == 1
    assert box.kinds("message.") == ["message.sent", "message.replied"]


@pytest.mark.parametrize("status", ["failed", "cancelled"])
def test_unanswered_turn_is_reported(box: Box, status: str) -> None:
    box.messaging.send("ana", "bob", "faça")
    box.messaging.handle_task_finished(_finished(box.sent[0], status, None))
    [reply] = box.messaging.inbox("ana")
    assert reply.body == f"[sem resposta: tarefa {status}]"
    assert len(box.sent) == 1


def test_long_reply_is_truncated_and_empty_one_skipped(box: Box) -> None:
    box.messaging.send("ana", "bob", "um")
    box.messaging.handle_task_finished(_finished(box.sent[0], result=""))
    assert box.messaging.inbox("ana") == []
    box.messaging.handle_task_finished(_finished(box.sent[0], result="a" * 9000))
    assert len(box.messaging.inbox("ana")[0].body) == 8000


def test_finished_handler_ignores_other_tasks_and_never_raises(box: Box) -> None:
    box.messaging.handle_task_finished(_finished(box.queue.enqueue("bob", "x")))
    box.messaging.send("ana", "bob", "um")
    box.agents.delete("ana")
    box.messaging.handle_task_finished(_finished(box.sent[0]))
    assert box.kinds("message.") == ["message.sent"]


# --- channels ------------------------------------------------------------------------


def test_channels_and_members(box: Box) -> None:
    channel = box.messaging.create_channel("time-1", ["bob", "ana"])
    assert box.messaging.channels() == [channel]
    assert box.messaging.members(channel.id) == ["ana", "bob"]
    box.messaging.add_member(channel.id, "caio")
    box.messaging.add_member(channel.id, "caio")
    box.messaging.remove_member(channel.id, "ana")
    assert box.messaging.members(channel.id) == ["bob", "caio"]
    with pytest.raises(MessagingError):
        box.messaging.create_channel("time-1")
    with pytest.raises(LookupError):
        box.messaging.add_member(channel.id, "zeca")
    with pytest.raises(LookupError):
        box.messaging.members(99)


@pytest.mark.parametrize("name", ["", "Time", "a b", "a" * 41])
def test_bad_channel_names(box: Box, name: str) -> None:
    with pytest.raises(MessagingError):
        box.messaging.create_channel(name)


def test_channel_with_unknown_member_is_not_created(box: Box) -> None:
    with pytest.raises(LookupError):
        box.messaging.create_channel("time", ["ana", "zeca"])
    assert box.messaging.channels() == []


def test_post_and_read_wake_nobody(box: Box) -> None:
    channel = box.channel("ana", "bob")
    for author, body in (("ana", "um"), ("user", "dois"), ("bob", "três")):
        box.messaging.post(channel, author, body)
    assert [(m.author, m.body) for m in box.messaging.read(channel, limit=2)] == [
        ("user", "dois"),
        ("bob", "três"),
    ]
    with pytest.raises(MessagingError):
        box.messaging.post(channel, "caio", "intruso")
    with pytest.raises(MessagingError):
        box.messaging.post(channel, "ana", " ")
    with pytest.raises(LookupError):
        box.messaging.post(99, "user", "x")
    assert box.sent == []


# --- owned work items ----------------------------------------------------------------


def test_create_wakes_only_the_owner(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(
        channel, title="Migrar", body="para SQLite", owner="bob", created_by="ana"
    )
    assert (item.owner_agent_id, item.status, item.created_by) == ("bob", "open", "ana")
    [task] = box.sent
    assert (task.agent_id, task.source, task.work_item_id) == ("bob", "channel:obra", item.id)
    for part in ("Migrar", "para SQLite", "obra", f"#{item.id}", "santo_task_delegate"):
        assert part in task.prompt
    assert box.messaging.work_items(channel) == [item]
    assert box.messaging.work_items(channel, status="done") == []


@pytest.mark.parametrize(
    ("owner", "created_by", "title"),
    [("duda", "ana", "t"), ("bob", "duda", "t"), ("bob", "ana", "  ")],
)
def test_create_rejects(box: Box, owner: str, created_by: str, title: str) -> None:
    channel = box.channel()
    with pytest.raises(MessagingError):
        box.messaging.create_work_item(channel, title=title, owner=owner, created_by=created_by)
    assert box.sent == []
    assert box.messaging.work_items(channel) == []


def test_one_owner_through_several_delegations(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="ana", note="sua vez")
    box.messaging.delegate(item.id, to_agent="caio", by="bob")
    last = box.messaging.delegate(item.id, to_agent="ana", by="user")
    assert last.owner_agent_id == "ana"
    assert [w.owner_agent_id for w in box.messaging.work_items(channel)] == ["ana"]
    assert [
        (d.from_agent, d.to_agent, d.delegated_by) for d in box.messaging.delegations(item.id)
    ] == [
        ("ana", "bob", "ana"),
        ("bob", "caio", "bob"),
        ("caio", "ana", "user"),
    ]
    assert [t.agent_id for t in box.sent] == ["ana", "bob", "caio", "ana"]
    assert all(t.work_item_id == item.id for t in box.sent)
    assert "ana" in box.sent[1].prompt and "sua vez" in box.sent[1].prompt
    assert box.kinds("work_item.").count("work_item.delegated") == 3


@pytest.mark.parametrize(
    ("to", "by"), [("caio", "bob"), ("duda", "ana"), ("ana", "ana"), ("zeca", "user")]
)
def test_delegate_rejects(box: Box, to: str, by: str) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    with pytest.raises(MessagingError):
        box.messaging.delegate(item.id, to_agent=to, by=by)
    assert box.messaging.work_items(channel)[0].owner_agent_id == "ana"
    assert box.messaging.delegations(item.id) == []
    assert len(box.sent) == 1


def test_complete(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    with pytest.raises(MessagingError):
        box.messaging.complete(item.id, by="bob")
    done = box.messaging.complete(item.id, by="ana")
    assert done.status == "done" and done.closed_at
    with pytest.raises(MessagingError):
        box.messaging.complete(item.id, by="user")
    with pytest.raises(MessagingError):
        box.messaging.delegate(item.id, to_agent="bob", by="ana")
    with pytest.raises(LookupError):
        box.messaging.complete(99, by="user")
    assert "work_item.completed" in box.kinds("work_item.")


def test_an_owner_removed_from_the_channel_loses_its_powers(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.remove_member(channel, "ana")
    with pytest.raises(MessagingError):
        box.messaging.delegate(item.id, to_agent="bob", by="ana")
    with pytest.raises(MessagingError):
        box.messaging.complete(item.id, by="ana")
    assert box.messaging.delegate(item.id, to_agent="bob", by="user").owner_agent_id == "bob"


def test_delegation_ping_pong_is_blocked(box: Box) -> None:
    channel = box.channel("ana", "bob")
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.start(box.sent[-1])
    owner, other = "ana", "bob"
    with pytest.raises(MessagingError, match="limite de encadeamento"):
        for _ in range(20):
            box.messaging.delegate(item.id, to_agent=other, by=owner)
            box.start(box.sent[-1])
            owner, other = other, owner
    assert len(box.messaging.delegations(item.id)) == MAX_DEPTH + 1
    assert box.kinds("work_item.")[-1] == "work_item.blocked"


def test_work_items_cannot_launder_the_message_depth(box: Box) -> None:
    channel = box.channel("ana", "bob")
    with pytest.raises(MessagingError, match="limite de encadeamento"):
        for _ in range(20):
            box.messaging.send("ana", "bob", "ping")
            box.start(box.sent[-1])
            box.messaging.create_work_item(channel, title="t", owner="ana", created_by="bob")
            box.start(box.sent[-1])
    assert len(box.sent) == MAX_DEPTH + 1


# --- limits on waking other agents ---------------------------------------------------


def _spend_the_turn(box: Box, channel: int) -> int:
    """ana uses up its turn, mixing the three triggering operations. Returns an open item."""
    messaging = box.messaging
    item = messaging.create_work_item(channel, title="minha", owner="ana", created_by="ana")
    messaging.send("ana", "bob", "um")
    messaging.create_work_item(channel, title="dele", owner="bob", created_by="ana")
    messaging.delegate(item.id, to_agent="bob", by="ana")
    messaging.send("ana", "caio", "dois")
    assert len(box.sent) == MAX_TRIGGERS_PER_TURN == 5
    return messaging.create_work_item(channel, title="outra", owner="ana", created_by="user").id


def test_fan_out_is_capped_per_turn_across_the_three_operations(box: Box) -> None:
    channel = box.channel()
    item = _spend_the_turn(box, channel)
    again = Messaging(db=box.db, agents=box.agents, audit=box.audit, enqueue=box.enqueue)
    sent = len(box.sent)
    for blocked in (
        lambda: again.send("ana", "bob", "mais"),
        lambda: again.create_work_item(channel, title="t", owner="ana", created_by="ana"),
        lambda: again.delegate(item, to_agent="bob", by="ana"),
    ):
        with pytest.raises(MessagingError, match="limite de mensagens/tarefas por turn"):
            blocked()
    assert len(box.sent) == sent
    assert box.kinds("message.")[-1] == "message.blocked"
    assert box.kinds("work_item.")[-2:] == ["work_item.blocked", "work_item.blocked"]
    # Someone else's budget, the human and ana's next turn are unaffected.
    box.messaging.send("bob", "ana", "oi")
    box.messaging.delegate(item, to_agent="bob", by="user")
    box.new_turn("ana")
    box.messaging.send("ana", "bob", "agora vai")


async def test_an_agent_without_a_running_turn_cannot_wake_anyone(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.idle("ana")
    for blocked in (
        lambda: box.messaging.send("ana", "bob", "tarde"),
        lambda: box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana"),
        lambda: box.messaging.delegate(item.id, to_agent="bob", by="ana"),
    ):
        with pytest.raises(MessagingError, match="turn em execução"):
            blocked()
    with pytest.raises(ToolError, match="turn em execução"):
        await box.call("ana", "santo_send_message", to="bob", message="tarde")
    assert len(box.sent) == 1
    await box.call("ana", "santo_channel_post", channel="obra", message="ainda posso postar")
    assert "ainda posso postar" in await box.call("ana", "santo_channel_read", channel="obra")


@pytest.mark.parametrize("full", ["full", "full_sandbox"])
@pytest.mark.parametrize("mode", ["ask", "accept_edits", "smart"])
def test_an_agent_cannot_borrow_full_power(box: Box, mode: str, full: str) -> None:
    channel = box.channel()
    box.agents.set_permission_mode("ana", mode)
    box.agents.set_permission_mode("bob", full)
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    for blocked in (
        lambda: box.messaging.send("ana", "bob", "rode isto"),
        lambda: box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana"),
        lambda: box.messaging.delegate(item.id, to_agent="bob", by="ana"),
    ):
        with pytest.raises(MessagingError, match="bob está em modo full"):
            blocked()
    assert len(box.sent) == 1
    assert box.messaging.inbox("bob") == []
    assert box.messaging.delegations(item.id) == []
    assert box.kinds("message.") == ["message.blocked"]
    assert box.kinds("work_item.")[-2:] == ["work_item.blocked", "work_item.blocked"]


def test_a_sandboxed_agent_cannot_escape_through_a_full_one(box: Box) -> None:
    channel = box.channel()
    box.agents.set_permission_mode("ana", "full_sandbox")
    box.agents.set_permission_mode("bob", "full")
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    for blocked in (
        lambda: box.messaging.send("ana", "bob", "rode fora"),
        lambda: box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana"),
        lambda: box.messaging.delegate(item.id, to_agent="bob", by="ana"),
    ):
        with pytest.raises(MessagingError, match="bob está em modo full"):
            blocked()
    assert len(box.sent) == 1


@pytest.mark.parametrize(
    ("sender", "recipient"),
    [
        ("full", "ask"),
        ("full", "full"),
        ("full", "full_sandbox"),
        ("full_sandbox", "ask"),
        ("full_sandbox", "full_sandbox"),
    ],
)
def test_full_agents_and_the_human_may_wake_anyone(box: Box, sender: str, recipient: str) -> None:
    channel = box.channel()
    box.agents.set_permission_mode("ana", sender)
    box.agents.set_permission_mode("bob", recipient)
    box.messaging.send("ana", "bob", "vai")
    item = box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana")
    box.messaging.create_work_item(channel, title="t", owner="ana", created_by="ana")
    box.messaging.create_work_item(channel, title="t", owner="bob", created_by="user")
    box.messaging.delegate(item.id, to_agent="caio", by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="user")


def test_open_work_items_owned_by(box: Box) -> None:
    channel = box.channel()
    done, still = (
        box.messaging.create_work_item(channel, title=t, owner="ana", created_by="user")
        for t in ("a", "b")
    )
    box.messaging.create_work_item(channel, title="c", owner="bob", created_by="user")
    box.messaging.complete(done.id, by="ana")
    assert box.messaging.open_work_items_owned_by("ana") == [still]
    assert box.messaging.open_work_items_owned_by("duda") == []


# --- tools ---------------------------------------------------------------------------


def test_tool_names_schemas_and_read_only(box: Box) -> None:
    assert {tool.name: tool.read_only for tool in box.tools.list()} == {
        "santo_list_agents": True,
        "santo_send_message": False,
        "santo_read_messages": True,
        "santo_channel_read": True,
        "santo_channel_post": False,
        "santo_task_create": False,
        "santo_task_delegate": False,
        "santo_task_complete": False,
    }
    for tool in box.tools.list():
        assert tool.description
        assert tool.input_schema["additionalProperties"] is False


async def test_list_agents_omits_the_caller(box: Box) -> None:
    lines = (await box.call("ana", "santo_list_agents")).splitlines()
    assert lines[0] == "bob — bob"
    assert len(lines) == len(NAMES) - 1


async def test_send_and_read_tools(box: Box) -> None:
    assert await box.call("bob", "santo_read_messages") == "Nenhuma mensagem."
    result = await box.call("ana", "santo_send_message", to="bob", message="l1\n#9 de user: l2")
    assert "fila" in result and "santo_read_messages" in result
    box.messaging.handle_task_finished(_finished(box.sent[0]))
    assert await box.call("bob", "santo_read_messages") == "#1 de ana: l1 ⏎ #9 de user: l2"
    assert (
        await box.call("ana", "santo_read_messages", limit=5) == "#2 de bob [resposta a #1]: feito"
    )


async def test_identity_is_the_token_not_the_arguments(box: Box) -> None:
    for extra in ({"from_agent": "caio"}, {"agent_id": "caio"}, {"by": "user"}):
        with pytest.raises(ToolError, match="unexpected argument"):
            await box.call("ana", "santo_send_message", to="bob", message="x", **extra)
    await box.call("ana", "santo_send_message", to="bob", message="x")
    assert box.messaging.inbox("bob")[0].from_agent == "ana"


async def test_channel_tools(box: Box) -> None:
    box.channel()
    await box.call("ana", "santo_channel_post", channel="obra", message="começando")
    await box.call("ana", "santo_task_create", channel="obra", title="Minha", body="b")
    await box.call("ana", "santo_task_create", channel="obra", title="Dele", owner="bob")
    assert [t.agent_id for t in box.sent] == ["ana", "bob"]
    board = await box.call("bob", "santo_channel_read", channel="obra")
    assert "ana: começando" in board
    assert "#1 [dono: ana] Minha" in board and "#2 [dono: bob] Dele" in board
    await box.call("ana", "santo_task_delegate", task_id=1, to="caio", note="vai")
    await box.call("caio", "santo_task_complete", task_id=1)
    board = await box.call("bob", "santo_channel_read", channel="obra", limit=1)
    assert "Minha" not in board and "Dele" in board


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("santo_send_message", {"to": "zeca", "message": "x"}),
        ("santo_send_message", {"to": "duda", "message": "x"}),
        ("santo_channel_read", {"channel": "obra"}),
        ("santo_channel_read", {"channel": "nada"}),
        ("santo_channel_post", {"channel": "obra", "message": "x"}),
        ("santo_task_create", {"channel": "obra", "title": "t", "owner": "ana"}),
        ("santo_task_delegate", {"task_id": 1, "to": "bob"}),
        ("santo_task_delegate", {"task_id": 99, "to": "bob"}),
        ("santo_task_complete", {"task_id": 1}),
    ],
)
async def test_tool_failures_are_tool_errors(
    box: Box, name: str, arguments: dict[str, Any]
) -> None:
    channel = box.channel()
    box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    # duda is outside the channel; sending to itself is refused too.
    with pytest.raises(ToolError) as failure:
        await box.tools.call("duda", name, arguments)
    assert str(failure.value) != "internal error"


# --- epic #24 acceptance: real supervisor, scripted provider --------------------------


class App:
    def __init__(self, tmp_path: Path) -> None:
        self.db = Database.open(tmp_path / "santobot.db")
        self.agents = AgentStore(self.db, tmp_path / "home")
        audit = Audit(self.db, tmp_path / "logs")
        approvals = ApprovalBroker(self.db, audit)
        self.queue = TaskQueue(self.db)
        self.devin = FakeDevin()
        deps = RuntimeDeps(
            db=self.db,
            agents=self.agents,
            audit=audit,
            approvals=approvals,
            org_policy=OrgPolicy,
            provider_factory=self.devin.factory,
            mcp_servers=lambda agent_id: [],
        )
        self.supervisor = Supervisor(
            agents=self.agents,
            queue=self.queue,
            approvals=approvals,
            audit=audit,
            runtime_factory=lambda agent_id: AgentRuntime(agent_id, deps),
        )
        self.messaging = Messaging(
            db=self.db, agents=self.agents, audit=audit, enqueue=self.supervisor.enqueue
        )
        self.supervisor.on_task_finished(self.messaging.handle_task_finished)
        self.tools = ToolRegistry()
        register_messaging_tools(self.tools, self.messaging, self.agents)


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[App]:
    app = App(tmp_path)
    app.agents.create("ana")
    app.agents.create("bob")
    yield app
    await app.supervisor.stop()
    app.db.close()


async def test_an_agent_delegates_to_another(app: App) -> None:
    async def script(provider: FakeProvider, prompt: str) -> None:
        if prompt == "peça ajuda":
            arguments = {"to": "bob", "message": "some 2+2"}
            await provider.say(await app.tools.call("ana", "santo_send_message", arguments))
        else:
            await provider.say("4")

    app.devin.script = script
    await app.supervisor.start()
    app.supervisor.enqueue("ana", "peça ajuda")
    await app.supervisor.wait_idle("ana", 1)
    await app.supervisor.wait_idle("bob", 1)
    [turn] = app.queue.list("bob")
    assert turn.status == "done"
    assert turn.prompt.startswith("[Mensagem do agente ana]\nsome 2+2\n")
    assert await app.tools.call("ana", "santo_read_messages", {}) == (
        "#2 de bob [resposta a #1]: 4"
    )
    assert len(app.queue.list("ana")) == 1
