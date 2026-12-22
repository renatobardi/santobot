from __future__ import annotations

import asyncio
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
    MAX_TURNS_PER_ROOT,
    Messaging,
    MessagingError,
    register_messaging_tools,
)
from santobot.permissions.modes import PermissionMode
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
        self.cancelled: list[tuple[int, str]] = []
        self.messaging = Messaging(
            db=db,
            agents=self.agents,
            audit=self.audit,
            enqueue=self.enqueue,
            cancel_work_item=self.cancel_work_item,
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

    async def cancel_work_item(self, work_item_id: int, agent_id: str) -> None:
        self.cancelled.append((work_item_id, agent_id))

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
    assert reply.body == f"[sem resposta: pedido {status}]"
    assert len(box.sent) == 1


def test_long_reply_is_truncated(box: Box) -> None:
    box.messaging.send("ana", "bob", "um")
    box.messaging.handle_task_finished(_finished(box.sent[0], result="a" * 9000))
    assert len(box.messaging.inbox("ana")[0].body) == 8000


@pytest.mark.parametrize("result", [None, "", " \n "])
def test_empty_reply_is_still_reported(box: Box, result: str | None) -> None:
    box.messaging.send("ana", "bob", "um")
    box.messaging.handle_task_finished(_finished(box.sent[0], result=result))
    assert [m.body for m in box.messaging.inbox("ana")] == ["[pedido concluído sem texto]"]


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


def test_the_prompt_never_shows_the_human_by_its_identifier(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="user")
    box.messaging.delegate(item.id, to_agent="caio", by="bob")
    created, by_human, by_agent = (task.prompt for task in box.sent)
    assert "Criada pelo usuário." in created
    assert "Delegada a você pelo usuário." in by_human
    assert "Delegada a você por bob." in by_agent
    assert "user" not in created + by_human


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
        with pytest.raises(MessagingError, match="bob está em modo total"):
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
        with pytest.raises(MessagingError, match="bob está em modo total"):
            blocked()
    assert len(box.sent) == 1


@pytest.mark.parametrize(
    ("sender", "recipient"),
    [
        ("full", "ask"),
        ("full", "full"),
        ("full", "full_sandbox"),
        ("full_sandbox", "full_sandbox"),
        ("smart", "accept_edits"),
        ("accept_edits", "ask"),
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


def _assert_cannot_wake(box: Box, match: str) -> None:
    """ana, inside a turn, is refused by the three waking operations; nothing is stored."""
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    for blocked in (
        lambda: box.messaging.send("ana", "bob", "rode isto"),
        lambda: box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana"),
        lambda: box.messaging.delegate(item.id, to_agent="bob", by="ana"),
    ):
        with pytest.raises(MessagingError, match=match):
            blocked()
    assert len(box.sent) == 1
    assert box.messaging.inbox("bob") == []
    assert box.messaging.delegations(item.id) == []
    assert box.kinds("message.") == ["message.blocked"]
    assert box.kinds("work_item.")[-2:] == ["work_item.blocked", "work_item.blocked"]


@pytest.mark.parametrize("target", ["ask", "accept_edits", "smart"])
def test_a_sandboxed_agent_wakes_only_sandboxed_ones(box: Box, target: str) -> None:
    box.agents.set_permission_mode("ana", "full_sandbox")
    box.agents.set_permission_mode("bob", target)
    _assert_cannot_wake(box, "sandbox")
    box.messaging.post(box.messaging.channels()[0].id, "ana", "posso postar")


@pytest.mark.parametrize(
    ("sender", "target"),
    [("ask", "accept_edits"), ("ask", "smart"), ("accept_edits", "smart")],
)
def test_an_agent_cannot_wake_a_more_permissive_one(box: Box, sender: str, target: str) -> None:
    box.agents.set_permission_mode("ana", sender)
    box.agents.set_permission_mode("bob", target)
    _assert_cannot_wake(box, "modo de permissão mais amplo")


@pytest.mark.parametrize("sender", ["ask", "full_sandbox"])
@pytest.mark.parametrize("extra", ["category", "rule"])
def test_an_agent_cannot_borrow_categories_or_allow_rules(
    box: Box, sender: str, extra: str
) -> None:
    box.agents.set_permission_mode("ana", sender)
    box.agents.set_permission_mode("bob", sender)
    if extra == "category":
        box.agents.set_categories("bob", ["workspace_read", "santo_read", "build_test"])
    else:
        box.agents.add_rule("bob", "allow", "Exec(deploy)")
    _assert_cannot_wake(box, "permissões que ana não tem")


def test_shared_rules_and_extra_restrictions_do_not_block(box: Box) -> None:
    for name in ("ana", "bob"):
        box.agents.add_rule(name, "allow", "Exec(pytest)")
    box.agents.add_rule("bob", "deny", "Exec(rm)")
    box.agents.set_categories("bob", ["santo_read"])
    box.messaging.send("ana", "bob", "vai")


def test_a_full_agent_needs_no_matching_rules(box: Box) -> None:
    box.agents.set_permission_mode("ana", "full")
    box.agents.add_rule("bob", "allow", "Exec(deploy)")
    box.messaging.send("ana", "bob", "vai")


# --- restrictions, effective mode and workspaces -------------------------------------


@pytest.mark.parametrize("mode", ["ask", "full", "full_sandbox"])
@pytest.mark.parametrize("effect", ["deny", "ask"])
def test_a_wake_cannot_shed_the_senders_restrictions(box: Box, mode: str, effect: str) -> None:
    box.agents.set_permission_mode("ana", mode)
    box.agents.set_permission_mode("bob", mode)
    box.agents.add_rule("ana", effect, "Exec(deploy)")
    _assert_cannot_wake(box, "regras deny/ask")


def test_a_deny_is_not_covered_by_an_ask(box: Box) -> None:
    box.agents.add_rule("ana", "deny", "Exec(deploy)")
    box.agents.add_rule("bob", "ask", "Exec(deploy)")
    _assert_cannot_wake(box, "regras deny/ask")


@pytest.mark.parametrize(
    ("mine", "effect", "theirs"),
    [
        ("Exec(deploy)", "deny", "Exec( deploy )"),
        ("Mcp(mcp__x__y)", "deny", "mcp__x__y"),
        ("Exec(deploy)", "ask", "Exec(deploy)"),
    ],
)
def test_a_target_with_the_same_restrictions_may_be_woken(
    box: Box, mine: str, effect: str, theirs: str
) -> None:
    box.agents.add_rule("ana", effect, mine)
    box.agents.add_rule("bob", "deny", theirs)
    box.messaging.send("ana", "bob", "vai")


def _move(box: Box, agent_id: str, directory: Path) -> None:
    directory.mkdir(exist_ok=True)
    box.db.execute(
        "UPDATE agents SET workspace = ? WHERE id = ?", (str(directory.resolve()), agent_id)
    )


def test_a_relative_restriction_means_another_thing_elsewhere(box: Box) -> None:
    for name in ("ana", "bob"):
        box.agents.add_rule(name, "deny", "Read(secrets/**)")
    _assert_cannot_wake(box, "regras deny/ask")


def test_a_relative_restriction_counts_in_a_shared_workspace(box: Box, tmp_path: Path) -> None:
    for name in ("ana", "bob"):
        _move(box, name, tmp_path / "projeto")
        box.agents.add_rule(name, "deny", "Read(secrets/**)")
    box.messaging.send("ana", "bob", "vai")


def test_an_anywhere_restriction_counts_across_workspaces(box: Box) -> None:
    for name in ("ana", "bob"):
        box.agents.add_rule(name, "deny", "Read(**/.env)")
    box.messaging.send("ana", "bob", "vai")


def _effective(box: Box, **modes: str) -> None:
    """Rebuild the service with modes in force that differ from the stored ones."""
    box.messaging = Messaging(
        db=box.db,
        agents=box.agents,
        audit=box.audit,
        enqueue=box.enqueue,
        effective_mode=lambda agent_id: PermissionMode(
            modes.get(agent_id, box.agents.get(agent_id).permission_mode)
        ),
    )


def test_a_downgraded_sender_is_judged_by_the_mode_in_force(box: Box) -> None:
    box.agents.set_permission_mode("ana", "full")
    box.agents.set_permission_mode("bob", "full")
    _effective(box, ana="ask")
    _assert_cannot_wake(box, "modo total")


def test_a_downgraded_target_is_judged_by_the_mode_in_force(box: Box) -> None:
    box.agents.set_permission_mode("bob", "full")
    _effective(box, bob="ask")
    box.messaging.send("ana", "bob", "vai")
    assert box.messaging.may_run(box.sent[-1]) is None


def test_may_run_uses_the_mode_in_force(box: Box) -> None:
    box.agents.set_permission_mode("ana", "full")
    box.agents.set_permission_mode("bob", "full")
    box.messaging.send("ana", "bob", "vai")
    _effective(box, ana="ask")
    reason = box.messaging.may_run(box.sent[-1])
    assert reason is not None and "modo total" in reason


@pytest.mark.parametrize("sender", ["ask", "full_sandbox"])
def test_a_target_over_an_unreadable_workspace_is_more_privileged(
    box: Box, tmp_path: Path, sender: str
) -> None:
    box.agents.set_permission_mode("ana", sender)
    box.agents.set_permission_mode("bob", sender)
    _move(box, "bob", tmp_path / "projeto")
    _assert_cannot_wake(box, "pasta de trabalho")


def test_editing_another_workspace_is_more_privileged(box: Box, tmp_path: Path) -> None:
    for name in ("ana", "bob"):
        box.agents.set_permission_mode(name, "accept_edits")
        box.agents.set_categories(name, [])
    _move(box, "bob", tmp_path / "projeto")
    _assert_cannot_wake(box, "pasta de trabalho")


def test_a_relative_allow_rule_is_not_the_same_elsewhere(box: Box) -> None:
    for name in ("ana", "bob"):
        box.agents.add_rule(name, "allow", "Read(docs/**)")
    _assert_cannot_wake(box, "pasta de trabalho")


def test_a_scratch_folder_replaced_by_a_link_is_not_scratch(box: Box, tmp_path: Path) -> None:
    scratch = box.agents.get("bob").workspace
    (tmp_path / "projeto").mkdir()
    scratch.rmdir()
    scratch.symlink_to(tmp_path / "projeto")
    _assert_cannot_wake(box, "pasta de trabalho")


def test_a_shared_workspace_grants_are_the_same(box: Box, tmp_path: Path) -> None:
    for name in ("ana", "bob"):
        _move(box, name, tmp_path / "projeto")
    box.messaging.send("ana", "bob", "vai")


def test_a_target_holding_nothing_of_its_workspace_may_be_woken(box: Box, tmp_path: Path) -> None:
    box.agents.set_categories("bob", ["santo_read"])
    _move(box, "bob", tmp_path / "projeto")
    box.messaging.send("ana", "bob", "vai")


def test_an_unrestricted_full_sender_reaches_any_workspace(box: Box, tmp_path: Path) -> None:
    box.agents.set_permission_mode("ana", "full")
    _move(box, "bob", tmp_path / "projeto")
    box.messaging.send("ana", "bob", "vai")


def test_a_restricted_full_sender_does_not_reach_other_workspaces(box: Box, tmp_path: Path) -> None:
    box.agents.set_permission_mode("ana", "full")
    for name in ("ana", "bob"):
        box.agents.add_rule(name, "deny", "Exec(deploy)")
    _move(box, "bob", tmp_path / "projeto")
    _assert_cannot_wake(box, "pasta de trabalho")


# --- re-check at claim time ----------------------------------------------------------


def test_may_run_ignores_turns_no_agent_asked_for(box: Box) -> None:
    box.agents.set_permission_mode("bob", "full")
    assert box.messaging.may_run(box.queue.enqueue("bob", "x")) is None


def test_a_routine_turn_without_its_firing_on_record_does_not_run(box: Box) -> None:
    task = box.queue.enqueue("bob", "x", source="routine:1")
    assert box.messaging.may_run(task) == "não foi possível confirmar quem fez este pedido"
    [event] = box.audit.list(kind="routine.blocked")
    assert event.task_id == task.id


@pytest.mark.parametrize(("operation", "kind"), [("message", "message"), ("item", "work_item")])
def test_may_run_uses_the_current_modes(box: Box, operation: str, kind: str) -> None:
    channel = box.channel()
    if operation == "message":
        box.messaging.send("ana", "bob", "vai")
    else:
        box.messaging.create_work_item(channel, title="t", owner="bob", created_by="ana")
    [task] = box.sent
    assert box.messaging.may_run(task) is None
    box.agents.set_permission_mode("bob", "full")
    reason = box.messaging.may_run(task)
    assert reason is not None and "modo total" in reason
    assert box.kinds(f"{kind}.")[-1] == f"{kind}.blocked"
    box.agents.set_permission_mode("ana", "full")
    assert box.messaging.may_run(task) is None


def test_may_run_refuses_when_the_sender_is_gone(box: Box) -> None:
    box.messaging.send("ana", "bob", "vai")
    box.agents.delete("ana")
    reason = box.messaging.may_run(box.sent[0])
    assert reason is not None and "não existe mais" in reason


def test_may_run_does_not_limit_the_human(box: Box) -> None:
    channel = box.channel()
    box.agents.set_permission_mode("bob", "full")
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="user")
    assert box.messaging.may_run(box.sent[-1]) is None


def test_may_run_refuses_a_channel_turn_of_unknown_origin(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    forged = box.queue.enqueue("ana", "x", source="channel:obra", work_item_id=item.id)
    assert box.messaging.may_run(forged) is not None


def test_may_run_refuses_leftover_turns_of_a_work_item(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="user")
    old, new = box.sent
    reason = box.messaging.may_run(old)
    assert reason is not None and "outro dono" in reason
    assert box.messaging.may_run(new) is None
    box.messaging.complete(item.id, by="user")
    reason = box.messaging.may_run(new)
    assert reason is not None and "concluída" in reason


# --- old turns of a work item --------------------------------------------------------


async def test_delegate_cancels_the_old_owners_turns(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.delegate(item.id, to_agent="bob", by="user")
    await asyncio.sleep(0)
    assert box.cancelled == [(item.id, "ana")]


async def test_complete_cancels_the_leftovers(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.messaging.complete(item.id, by="user")
    await asyncio.sleep(0)
    assert box.cancelled == [(item.id, "ana")]


@pytest.mark.parametrize("operation", ["delegate", "complete"])
async def test_the_owners_own_turn_is_not_cancelled_under_its_feet(
    box: Box, operation: str
) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.start(box.sent[0])
    if operation == "delegate":
        box.messaging.delegate(item.id, to_agent="bob", by="ana")
    else:
        box.messaging.complete(item.id, by="ana")
    await asyncio.sleep(0)
    assert box.cancelled == []


async def test_nothing_to_cancel_means_no_call(box: Box) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    box.db.execute("UPDATE tasks SET status = 'done' WHERE work_item_id = ?", (item.id,))
    box.messaging.complete(item.id, by="user")
    await asyncio.sleep(0)
    assert box.cancelled == []


# --- atomicity and redaction ---------------------------------------------------------


@pytest.mark.parametrize("operation", ["create", "delegate"])
def test_a_failed_enqueue_leaves_no_trace(box: Box, operation: str) -> None:
    channel = box.channel()
    item = box.messaging.create_work_item(channel, title="t", owner="ana", created_by="user")
    before = box.kinds("work_item.")

    def broken(*args: Any, **kwargs: Any) -> Task:
        raise RuntimeError("disco cheio")

    failing = Messaging(db=box.db, agents=box.agents, audit=box.audit, enqueue=broken)
    with pytest.raises(RuntimeError):
        if operation == "create":
            failing.create_work_item(channel, title="novo", owner="bob", created_by="user")
        else:
            failing.delegate(item.id, to_agent="bob", by="user")
    assert box.messaging.work_items(channel) == [item]
    assert box.messaging.delegations(item.id) == []
    assert box.kinds("work_item.") == before


SECRET = "ghp_" + "a1B2" * 9


def test_secrets_are_not_stored(box: Box) -> None:
    channel = box.channel()
    text = f"use {SECRET} no deploy"
    box.messaging.send("ana", "bob", text)
    box.messaging.handle_task_finished(_finished(box.sent[0], result=text))
    box.messaging.post(channel, "ana", text)
    item = box.messaging.create_work_item(
        channel, title=text, body=text, owner="ana", created_by="user"
    )
    box.messaging.delegate(item.id, to_agent="bob", by="user", note=text)
    for table in ("messages", "channel_messages", "work_items", "delegations", "tasks"):
        stored = str([tuple(row) for row in box.db.query(f"SELECT * FROM {table}")])  # noqa: S608
        assert SECRET not in stored, table
    assert box.messaging.inbox("bob")[0].body == "use [REDACTED] no deploy"


# --- total budget per root -----------------------------------------------------------


def test_fan_out_is_capped_per_root_across_depths(box: Box) -> None:
    pending: list[Task] = []
    accepted = 0
    with pytest.raises(MessagingError, match="limite total"):
        sender = "ana"
        while True:
            for to in [name for name in NAMES if name != sender][:MAX_TRIGGERS_PER_TURN]:
                box.messaging.send(sender, to, "vai")
                accepted += 1
                pending.append(box.sent[-1])
            task = pending.pop(0)
            box.start(task)
            sender = task.agent_id
    assert accepted == MAX_TURNS_PER_ROOT == 20
    assert box.kinds("message.")[-1] == "message.blocked"
    # A new request from the human has its own budget.
    box.new_turn("ana")
    box.messaging.send("ana", "bob", "de novo")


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


def test_channel_post_does_not_promise_that_nothing_will_run(box: Box) -> None:
    """A person may rely on the description when approving the call."""
    [post] = [tool for tool in box.tools.list() if tool.name == "santo_channel_post"]
    assert "wakes no one" not in post.description
    assert "may fire a routine" in post.description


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
