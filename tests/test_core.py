from __future__ import annotations

import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from fakes.fake_provider import FakeDevin
from santobot.core import Core, build_core
from santobot.permissions.policy import PolicyError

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
        assert tuple(server.args) == ("-m", "santobot.mcp_bridge")
        assert server.env["SANTOBOT_BRIDGE_URL"] == BRIDGE_URL
        by_agent[core.bridge_tokens.agent_for(server.env["SANTOBOT_BRIDGE_TOKEN"])] = server
    assert set(by_agent) == {"ana", "bia"}


async def test_every_santo_read_tool_of_the_category_is_registered(core: Core) -> None:
    from santobot.permissions.categories import category_allows
    from santobot.permissions.rules import Action, RuleKind

    names = {tool.name for tool in core.tools.list()}
    assert {
        "santo_memory_search",
        "santo_memory_remember",
        "santo_memory_forget",
        "santo_send_message",
        "santo_task_delegate",
        "santo_browser_open",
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
