from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider
from santobot.core import Core, build_core
from santobot.messaging import Messaging
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import PolicyError
from santobot.tools import ToolError

BRIDGE_URL = "http://127.0.0.1:45678"


@pytest.fixture
def devin() -> FakeDevin:
    return FakeDevin()


@pytest.fixture
async def core(tmp_path: Path, devin: FakeDevin) -> AsyncIterator[Core]:
    built = build_core(
        tmp_path / "home", bridge_url=BRIDGE_URL, provider_factory=devin.factory, env={}
    )
    await built.start()
    yield built
    await built.stop()


async def test_created_agent_answers_a_message(core: Core) -> None:
    agent = core.create_agent("Ana")
    task = core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)

    done = core.queue.get(task.id)
    assert (done.status, done.result) == ("done", "ok")
    kinds = [event.kind for event in core.audit.list(agent_id=agent.id)]
    assert "agent.created" in kinds and "agent.message" in kinds


async def test_data_lives_under_home_in_private_dirs(core: Core, tmp_path: Path) -> None:
    home = tmp_path / "home"
    assert (home / "santobot.db").exists()
    assert (home / "audit").is_dir()
    if sys.platform != "win32":
        assert (home.stat().st_mode & 0o777) == 0o700


async def test_agent_session_gets_the_bridge_with_its_own_token(
    core: Core, devin: FakeDevin
) -> None:
    ana = core.create_agent("Ana")
    bia = core.create_agent("Bia")
    core.send(ana.id, "oi")
    core.send(bia.id, "oi")
    await core.supervisor.wait_idle(ana.id)
    await core.supervisor.wait_idle(bia.id)

    by_agent = {}
    for provider in devin.spawned:
        (server,) = provider.mcp_servers
        assert server.name == "santobot"
        assert server.command == sys.executable
        # -P: the workspace is the bridge's cwd, and its files must not shadow our modules.
        assert tuple(server.args) == ("-P", "-m", "santobot.mcp_bridge")
        assert server.env["SANTOBOT_BRIDGE_URL"] == BRIDGE_URL
        by_agent[core.bridge_tokens.agent_for(server.env["SANTOBOT_BRIDGE_TOKEN"])] = server
    assert set(by_agent) == {"ana", "bia"}


async def test_every_santo_read_tool_of_the_category_is_registered(core: Core) -> None:
    from santobot.permissions.categories import _SANTO_READ_TOOLS, category_allows
    from santobot.permissions.rules import Action, RuleKind

    names = {tool.name for tool in core.tools.list()}
    assert {f"mcp__santobot__{name}" for name in names} >= _SANTO_READ_TOOLS
    assert {
        "santo_memory_search",
        "santo_memory_remember",
        "santo_memory_forget",
        "santo_send_message",
        "santo_task_delegate",
        "santo_browser_open",
        "santo_browser_batch",
        "santo_screen_capture",
    } <= names
    read_only = {tool.name for tool in core.tools.list() if tool.read_only}
    pre_approved = {
        name
        for name in names
        if category_allows(
            "santo_read", Action(RuleKind.MCP, f"mcp__santobot__{name}"), Path("/tmp")
        )
    }
    # Nothing that changes state may ride on the read-only pre-approval.
    assert pre_approved <= read_only


async def test_rule_text_is_validated_before_it_is_stored(core: Core) -> None:
    agent = core.create_agent("Ana")
    with pytest.raises(ValueError):
        core.add_rule(agent.id, "deny", "Exec(rm")
    assert core.agents.rules(agent.id) == []

    core.add_rule(agent.id, "deny", "Exec(rm)")
    assert [rule.rule for rule in core.agents.rules(agent.id)] == ["Exec(rm)"]


async def test_unknown_mode_and_category_are_rejected(core: Core) -> None:
    agent = core.create_agent("Ana")
    with pytest.raises(ValueError):
        core.set_mode(agent.id, "yolo")
    with pytest.raises(ValueError):
        core.set_categories(agent.id, ["workspace_read", "nope"])
    core.set_mode(agent.id, "accept_edits")
    core.set_categories(agent.id, ["shell_read"])
    assert core.agents.get(agent.id).permission_mode == "accept_edits"
    assert core.agents.categories(agent.id) == frozenset({"shell_read"})


async def test_deleted_agent_stops_working_and_loses_its_token(
    core: Core, devin: FakeDevin
) -> None:
    agent = core.create_agent("Ana")
    core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)
    token = devin.last.mcp_servers[0].env["SANTOBOT_BRIDGE_TOKEN"]

    await core.delete_agent(agent.id)

    assert core.agents.find(agent.id) is None
    assert core.bridge_tokens.agent_for(token) is None
    with pytest.raises(LookupError):
        core.send(agent.id, "oi")


async def test_broken_org_policy_fails_closed(tmp_path: Path, devin: FakeDevin) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text("{not json")
    core = build_core(
        tmp_path / "home",
        bridge_url=BRIDGE_URL,
        provider_factory=devin.factory,
        env={"SANTOBOT_ORG_POLICY": str(policy)},
    )
    await core.start()
    try:
        with pytest.raises(PolicyError):
            core.org_policy()
        agent = core.create_agent("Ana")
        task = core.send(agent.id, "oi")
        await core.supervisor.wait_idle(agent.id)
        assert core.queue.get(task.id).status == "failed"
    finally:
        await core.stop()


async def test_org_policy_is_read_from_the_configured_file(
    tmp_path: Path, devin: FakeDevin
) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"permissions": {"deny": ["Exec(rm)"]}, "modes": {"full": False}}))
    core = build_core(
        tmp_path / "home",
        bridge_url=BRIDGE_URL,
        provider_factory=devin.factory,
        env={"SANTOBOT_ORG_POLICY": str(policy)},
    )
    try:
        org = core.org_policy()
        assert [rule.text for rule in org.deny] == ["Exec(rm)"]
        assert org.allows_full is False
    finally:
        await core.stop()


async def test_restart_keeps_agents_and_history(tmp_path: Path, devin: FakeDevin) -> None:
    first = build_core(
        tmp_path / "home", bridge_url=BRIDGE_URL, provider_factory=devin.factory, env={}
    )
    await first.start()
    agent = first.create_agent("Ana")
    first.send(agent.id, "oi")
    await first.supervisor.wait_idle(agent.id)
    await first.stop()

    second = build_core(
        tmp_path / "home", bridge_url=BRIDGE_URL, provider_factory=devin.factory, env={}
    )
    await second.start()
    try:
        assert [a.id for a in second.agents.list()] == ["ana"]
        second.send("ana", "de novo")
        await second.supervisor.wait_idle("ana")
        # Same Devin session resumed after the restart (#23).
        assert len(devin.sessions) == 1
    finally:
        await second.stop()


async def test_agent_owning_open_work_cannot_be_deleted(core: Core) -> None:
    ana = core.create_agent("Ana")
    bia = core.create_agent("Bia")
    channel = core.messaging.create_channel("obra", [ana.id, bia.id])
    item = core.messaging.create_work_item(channel.id, title="t", owner=ana.id, created_by="user")

    with pytest.raises(ValueError, match="delegue"):
        await core.delete_agent(ana.id)
    assert core.agents.find(ana.id) is not None

    core.messaging.delegate(item.id, to_agent=bia.id, by="user")
    await core.supervisor.wait_idle(ana.id)
    await core.delete_agent(ana.id)
    assert core.agents.find(ana.id) is None


async def test_bridge_tools_only_work_during_a_turn(core: Core, devin: FakeDevin) -> None:
    ana, bia = core.create_agent("Ana"), core.create_agent("Bia")

    async def script(provider: FakeProvider, prompt: str) -> None:
        await provider.say(await core.tools.call(ana.id, "santo_memory_search", {"query": "x"}))
        with pytest.raises(ToolError, match="Nenhum pedido em execução"):
            await core.tools.call(bia.id, "santo_memory_search", {"query": "x"})

    devin.script = script
    task = core.send(ana.id, "oi")
    await core.supervisor.wait_idle(ana.id)
    assert core.queue.get(task.id).status == "done"
    with pytest.raises(ToolError, match="Nenhum pedido em execução"):
        await core.tools.call(ana.id, "santo_memory_search", {"query": "x"})


@pytest.mark.parametrize("by_org", [True, False])
async def test_denied_bridge_tool_is_refused_by_the_core(
    tmp_path: Path, devin: FakeDevin, by_org: bool
) -> None:
    rule = "mcp__santobot__santo_memory_*"
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"permissions": {"deny": [rule] if by_org else []}}))
    core = build_core(
        tmp_path / "home",
        bridge_url=BRIDGE_URL,
        provider_factory=devin.factory,
        env={"SANTOBOT_ORG_POLICY": str(policy)},
    )
    await core.start()
    ana = core.create_agent("Ana", permission_mode="full")
    if not by_org:
        core.add_rule(ana.id, "deny", rule)
    refused: list[str] = []

    async def script(provider: FakeProvider, prompt: str) -> None:
        await core.tools.call(ana.id, "santo_list_agents", {})
        with pytest.raises(ToolError) as info:
            await core.tools.call(ana.id, "santo_memory_search", {"query": "x"})
        refused.append(str(info.value))

    devin.script = script
    task = core.send(ana.id, "oi")
    await core.supervisor.wait_idle(ana.id)
    assert core.queue.get(task.id).status == "done"
    assert refused == [
        "Bloqueado pela organização." if by_org else "Bloqueado por regra do agente."
    ]
    [denied] = core.audit.list(kind="gate.denied")
    assert denied.payload["target"] == "mcp__santobot__santo_memory_search"
    await core.stop()


async def test_token_dies_with_the_provider(core: Core, devin: FakeDevin) -> None:
    agent = core.create_agent("Ana")

    def token() -> str:
        return devin.last.mcp_servers[0].env["SANTOBOT_BRIDGE_TOKEN"]

    core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)
    first = token()
    assert core.bridge_tokens.agent_for(first) == agent.id
    core.set_mode(agent.id, "accept_edits")  # restarts the provider
    core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)
    assert core.bridge_tokens.agent_for(first) is None
    assert core.bridge_tokens.agent_for(token()) == agent.id
    await core.supervisor.stop()
    assert core.bridge_tokens.agent_for(token()) is None


async def test_lowering_the_mode_cancels_the_running_turn(core: Core, devin: FakeDevin) -> None:
    agent = core.create_agent("Ana", permission_mode="full")
    prompted = asyncio.Event()

    async def script(provider: FakeProvider, prompt: str) -> None:
        prompted.set()
        await asyncio.Event().wait()

    devin.script = script
    task = core.send(agent.id, "oi")
    await asyncio.wait_for(prompted.wait(), 1)
    core.set_mode(agent.id, "ask")
    assert core.supervisor.effective_mode(agent.id) is PermissionMode.ASK
    await core.supervisor.wait_idle(agent.id)
    assert core.queue.get(task.id).status == "cancelled"
    assert len(core.audit.list(kind="mode.lowered")) == 1


async def test_stop_runs_every_step_and_reports_the_first_error(
    core: Core, devin: FakeDevin, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = core.create_agent("Ana")
    core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)

    def failing(message: str) -> Callable[[], Awaitable[None]]:
        async def fail() -> None:
            raise RuntimeError(message)

        return fail

    with monkeypatch.context() as patch:
        patch.setattr(core.scheduler, "stop", failing("primeiro"))
        patch.setattr(core.browser, "close_all", failing("segundo"))
        with pytest.raises(RuntimeError, match="primeiro"):
            await core.stop()
    assert devin.last.closed
    with pytest.raises(sqlite3.ProgrammingError):  # closed
        core.db.query("SELECT 1")


async def test_permission_changes_forget_approved_sites_and_apps(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = core.create_agent("Ana")
    forgotten: list[tuple[str, str]] = []
    for name in ("browser", "computer"):
        monkeypatch.setattr(
            getattr(core, name),
            "forget_agent",
            lambda a, name=name, **kwargs: forgotten.append((name, a)),
        )
    core.add_rule(agent.id, "deny", "Browser(domain:a.com)")
    assert sorted(forgotten) == [("browser", agent.id), ("computer", agent.id)]


async def test_a_blocked_popup_reaches_the_audit_trail(core: Core) -> None:
    agent = core.create_agent("Ana")
    core.browser._channel = "chrome"  # nothing is launched
    core.browser._session(agent.id).on_popup_blocked("https://b.example/x")
    assert [event.agent_id for event in core.audit.list(kind="browser.popup_blocked")] == [agent.id]


async def test_agents_cannot_browse_the_panel(core: Core, devin: FakeDevin) -> None:
    agent = core.create_agent("Ana", permission_mode="full")
    refused: list[str] = []

    async def script(provider: FakeProvider, prompt: str) -> None:
        try:
            await core.tools.call(agent.id, "santo_browser_open", {"url": f"{BRIDGE_URL}/"})
        except ToolError as exc:
            refused.append(str(exc))

    devin.script = script
    core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)
    assert len(refused) == 1
    assert core.approvals.pending() == []
    assert core.audit.list(kind="gate.allowed") == []


async def test_deleting_an_agent_cancels_its_print_runs_first(
    core: Core, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = core.create_agent("Ana")
    existed: list[bool] = []

    close_browser = core.browser.close_agent

    async def cancel_agent(agent_id: str) -> None:
        existed.append(core.agents.find(agent_id) is not None)

    async def close_agent(agent_id: str) -> None:
        assert existed == []  # a run could start while this is awaited
        await close_browser(agent_id)

    monkeypatch.setattr(core.scheduler, "cancel_agent", cancel_agent)
    monkeypatch.setattr(core.browser, "close_agent", close_agent)
    await core.delete_agent(agent.id)
    assert existed == [True]


async def test_messages_are_judged_again_when_claimed(
    tmp_path: Path, devin: FakeDevin, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Messaging, "may_run", lambda self, task: "mudou de modo")
    core = build_core(
        tmp_path / "home", bridge_url=BRIDGE_URL, provider_factory=devin.factory, env={}
    )
    await core.start()
    agent = core.create_agent("Ana")
    task = core.send(agent.id, "oi")
    await core.supervisor.wait_idle(agent.id)
    assert (core.queue.get(task.id).status, devin.spawned) == ("failed", [])
    await core.stop()


async def test_delegating_cancels_what_the_old_owner_had_queued(core: Core) -> None:
    ana, bia = core.create_agent("Ana"), core.create_agent("Bia")
    core.supervisor.pause(ana.id)
    channel = core.messaging.create_channel("obra", [ana.id, bia.id])
    item = core.messaging.create_work_item(channel.id, title="t", owner=ana.id, created_by="user")
    core.messaging.delegate(item.id, to_agent=bia.id, by="user")
    async with asyncio.timeout(1):
        while core.queue.list(ana.id)[0].status != "cancelled":  # noqa: ASYNC110
            await asyncio.sleep(0)


@pytest.mark.parametrize("asked_first", [True, False])
async def test_a_direct_tool_call_does_not_skip_the_human(
    core: Core, devin: FakeDevin, asked_first: bool
) -> None:
    agent = core.create_agent("Ana")
    name = "santo_memory_remember"
    saved: list[str] = []

    async def script(provider: FakeProvider, prompt: str) -> None:
        if asked_first:
            await provider.permission(f"mcp__santobot__{name}")
        saved.append(await core.tools.call(agent.id, name, {"content": "x"}))

    devin.script = script
    core.send(agent.id, "oi")
    async with asyncio.timeout(1):
        while not core.approvals.pending():  # noqa: ASYNC110
            await asyncio.sleep(0)
    assert saved == []
    [row] = core.approvals.pending()
    assert row.origin == ("acp" if asked_first else "tool")
    core.approvals.decide([row.id], approve=True)
    await core.supervisor.wait_idle(agent.id)
    assert len(saved) == 1
    assert len(core.approvals.recent()) == 1  # asked once either way


@pytest.mark.parametrize(
    ("change", "stopped"),
    [
        (lambda core: core.add_rule("ana", "deny", "Read(**/x)"), True),
        (lambda core: core.add_rule("ana", "ask", "Exec(rm)"), True),
        (lambda core: core.add_rule("ana", "ask", "Exec(old)"), False),  # already there
        (lambda core: core.add_rule("ana", "allow", "Exec(rm)"), False),
        (lambda core: core.remove_rule("ana", core.agents.rules("ana")[0].id), True),
        (lambda core: core.remove_rule("ana", core.agents.rules("ana")[1].id), False),
        (lambda core: core.set_categories("ana", ["workspace_read"]), True),
        (
            lambda core: core.set_categories("ana", ["workspace_read", "santo_read", "shell_read"]),
            False,
        ),
    ],
)
async def test_taking_permissions_away_stops_a_running_full_turn(
    core: Core, devin: FakeDevin, change: Callable[[Core], object], stopped: bool
) -> None:
    core.create_agent("Ana", permission_mode="full")
    core.add_rule("ana", "allow", "Exec(ls)")
    core.add_rule("ana", "ask", "Exec(old)")
    prompted, go = asyncio.Event(), asyncio.Event()

    async def script(provider: FakeProvider, prompt: str) -> None:
        prompted.set()
        await go.wait()

    devin.script = script
    task = core.send("ana", "oi")
    await asyncio.wait_for(prompted.wait(), 1)
    change(core)
    if not stopped:
        go.set()
    await core.supervisor.wait_idle("ana")
    assert core.queue.get(task.id).status == ("cancelled" if stopped else "done")
    assert len(core.audit.list(kind="permissions.tightened")) == int(stopped)


@pytest.mark.parametrize(
    ("mode", "policy", "platform", "effective"),
    [
        ("smart", "{}", "darwin", "smart"),
        ("full", "{}", "darwin", "full"),
        ("full", '{"modes": {"full": false}}', "darwin", "ask"),
        ("full_sandbox", "{}", "darwin", "full_sandbox"),
        ("full_sandbox", "{}", "win32", "ask"),
        ("accept_edits", "{not json", "darwin", "ask"),
    ],
)
async def test_messaging_judges_by_the_mode_policy_leaves(
    tmp_path: Path,
    devin: FakeDevin,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    policy: str,
    platform: str,
    effective: str,
) -> None:
    file = tmp_path / "policy.json"
    file.write_text(policy)
    given: dict[str, object] = {}
    real = Messaging.__init__

    def init(self: Messaging, **options: object) -> None:
        given.update(options)
        real(self, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(Messaging, "__init__", init)
    core = build_core(
        tmp_path / "home",
        bridge_url=BRIDGE_URL,
        provider_factory=devin.factory,
        platform=platform,
        env={"SANTOBOT_ORG_POLICY": str(file)},
    )
    await core.start()
    try:
        core.create_agent("Ana", permission_mode=mode)  # it has never run
        assert core.effective_mode_of("ana") is PermissionMode(effective)
        assert given["effective_mode"] == core.effective_mode_of
    finally:
        await core.stop()


async def test_routines_hear_the_channels_and_each_other(core: Core) -> None:
    """The wiring: a post fires a routine, whose end fires the one after it."""
    ana = core.create_agent("Ana")
    channel = core.messaging.create_channel("obra", [ana.id])
    first = core.routines.create(
        ana.id, name="a", prompt="p", schedule_kind="channel", schedule_expr=str(channel.id)
    )
    second = core.routines.create(
        ana.id,
        name="b",
        prompt="q",
        schedule_kind="after",
        schedule_expr=str(first.id),
        event_filter="done",
    )
    core.messaging.post(channel.id, "user", "oi")
    async with asyncio.timeout(5):
        while [r.status for r in core.routines.runs(second.id)] != ["done"]:  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_a_takeover_waits_for_the_screen_tools(tmp_path: Path) -> None:
    core = build_core(tmp_path / "home", bridge_url="http://127.0.0.1:45678", env={})
    assert core.browser.screen_settled == core.computer.settle
    core.computer.held("nobody")  # asks the browser who has it
    await core.stop()
