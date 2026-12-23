from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from santobot.agents import AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.db import Database
from santobot.gate import PolicyGate, ToolGrants, build_agent_policy
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy, PolicyError
from santobot.permissions.rules import Action, RuleKind, parse_rule
from santobot.tools import ToolError

EXAMPLE = Action(RuleKind.BROWSER, "https://www.example.com/a?b=c")


class World:
    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.agents = AgentStore(db, tmp_path / "home")
        self.agents.create("ana")
        self.audit = Audit(db, tmp_path / "logs")
        self.approvals = ApprovalBroker(db, self.audit)
        self.org = OrgPolicy()
        self.mode = PermissionMode.ASK
        self.grants = ToolGrants()
        self.gate = PolicyGate(
            agents=self.agents,
            approvals=self.approvals,
            audit=self.audit,
            org_policy=lambda: self.org,
            mode_of=lambda agent_id: self.mode,
            grants=self.grants,
        )

    def kinds(self) -> list[str]:
        return [event.kind for event in self.audit.list()]


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path)


async def start(world: World, action: Action = EXAMPLE) -> asyncio.Task[None]:
    task = asyncio.create_task(
        world.gate.require("ana", action, title="Abrir página", detail={"tab": 1, "target": "x"})
    )
    await asyncio.sleep(0)
    return task


def test_policy_comes_from_the_store(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Browser(domain:example.com)")
    world.agents.add_rule("ana", "ask", "Exec(npm publish)")
    world.agents.add_rule("ana", "deny", "Read(**/.env)")
    world.agents.add_rule("ana", "deny", "not a rule")
    invalid: list[str] = []
    policy = build_agent_policy(
        world.agents, "ana", PermissionMode.SMART, on_invalid_rule=invalid.append
    )
    assert policy.mode is PermissionMode.SMART
    assert policy.workspace == world.agents.get("ana").workspace
    assert policy.santobot_home == world.agents.home
    # Smart reads and builds on its own; the other modes keep exactly what is stored.
    assert policy.categories == {"workspace_read", "santo_read", "shell_read", "build_test"}
    stored = build_agent_policy(world.agents, "ana", PermissionMode.ASK)
    assert stored.categories == {"workspace_read", "santo_read"}
    assert policy.allow == (parse_rule("Browser(domain:example.com)"),)
    assert policy.ask == (parse_rule("Exec(npm publish)"),)
    assert policy.deny == (parse_rule("Read(**/.env)"),)
    assert invalid == ["not a rule"]
    assert build_agent_policy(world.agents, "ana", PermissionMode.SMART) == policy


async def test_other_data_of_santobot_is_never_released_by_a_mode(world: World) -> None:
    world.mode = PermissionMode.FULL
    own = Action(RuleKind.WRITE, str(world.agents.get("ana").workspace / "a.txt"))
    await world.gate.require("ana", own, title="Gravar")
    for name in ("santobot.db", "agents/ana/devin-config.json"):
        task = await start(world, Action(RuleKind.WRITE, str(world.agents.home / name)))
        [row] = world.approvals.pending()
        world.approvals.decide([row.id], approve=False)
        with pytest.raises(ToolError):
            await task


def test_denies_never_asks(world: World) -> None:
    assert world.gate.denies("ana", EXAMPLE) is False  # it would ask
    world.agents.add_rule("ana", "deny", "Browser(domain:example.com)")
    assert world.gate.denies("ana", EXAMPLE) is True
    assert world.approvals.recent() == []


def test_denies_everything_without_a_readable_policy(world: World) -> None:
    def broken() -> OrgPolicy:
        raise PolicyError("bad file")

    gate = PolicyGate(
        agents=world.agents,
        approvals=world.approvals,
        audit=world.audit,
        org_policy=broken,
        mode_of=lambda agent_id: PermissionMode.FULL,
    )
    assert gate.denies("ana", EXAMPLE) is True


async def test_allowed_by_rule(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Browser(domain:example.com)")
    await world.gate.require("ana", EXAMPLE, title="Abrir")
    assert world.kinds() == ["gate.allowed"]
    assert world.approvals.recent() == []


async def test_denied_by_the_org(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Browser(domain:example.com)")
    world.org = OrgPolicy(deny=(parse_rule("Browser(domain:example.com)"),))
    with pytest.raises(ToolError, match="organização"):
        await world.gate.require("ana", EXAMPLE, title="Abrir")
    assert world.kinds() == ["gate.denied"]
    assert world.approvals.recent() == []


@pytest.mark.parametrize(
    ("action", "rule"),
    [
        (EXAMPLE, "Browser(domain:www.example.com)"),
        (Action(RuleKind.BROWSER, "example.com"), "Browser(domain:example.com)"),
        (Action(RuleKind.BROWSER, "http://[bad"), "Browser(http://[bad)"),
        (Action(RuleKind.APP, "Safari"), "App(Safari)"),
    ],
)
async def test_asks_and_proceeds_once_approved(world: World, action: Action, rule: str) -> None:
    task = await start(world, action)
    [row] = world.approvals.pending("ana")
    assert (row.origin, row.rule, row.title) == ("tool", rule, "Abrir página")
    assert row.detail["tab"] == 1
    assert row.detail["target"] == action.target  # the caller's detail cannot disguise it
    assert row.reason
    assert not task.done()
    world.approvals.decide([row.id], approve=True)
    await asyncio.wait_for(task, 0.2)


@pytest.mark.parametrize("expire", [False, True])
async def test_rejected_or_expired(world: World, expire: bool) -> None:
    task = await start(world)
    if expire:
        world.approvals.expire_for_agent("ana")
    else:
        world.approvals.decide([world.approvals.pending()[0].id], approve=False)
    with pytest.raises(ToolError):
        await asyncio.wait_for(task, 0.2)


async def test_policy_that_became_a_denial_beats_the_approval(world: World) -> None:
    task = await start(world)
    world.org = OrgPolicy(deny=(parse_rule("Browser(domain:example.com)"),))
    world.approvals.decide([world.approvals.pending()[0].id], approve=True)
    with pytest.raises(ToolError, match="organização"):
        await asyncio.wait_for(task, 0.2)
    assert world.kinds()[-1] == "gate.denied"


async def test_full_mode_uses_the_effective_mode(world: World) -> None:
    world.agents.set_permission_mode("ana", "full")
    task = await start(world)  # effective mode is still ASK
    assert len(world.approvals.pending()) == 1
    task.cancel()
    world.mode = PermissionMode.FULL
    await world.gate.require("ana", EXAMPLE, title="Abrir")


async def test_broken_org_policy_fails_closed(world: World) -> None:
    def broken() -> OrgPolicy:
        raise PolicyError("bad file")

    gate = PolicyGate(
        agents=world.agents,
        approvals=world.approvals,
        audit=world.audit,
        org_policy=broken,
        mode_of=lambda agent_id: PermissionMode.FULL,
    )
    with pytest.raises(ToolError, match="Política"):
        await gate.require("ana", EXAMPLE, title="Abrir")
    assert world.kinds() == ["policy.error"]


# --- calls to our own tools --------------------------------------------------------------

REMEMBER = "mcp__santobot__santo_memory_remember"


async def call(world: World, tool: str = REMEMBER) -> asyncio.Task[None]:
    task = asyncio.create_task(
        world.gate.require_tool("ana", tool, title="t", detail={"arguments": {"content": "x"}})
    )
    await asyncio.sleep(0)
    return task


@pytest.mark.parametrize("approve", [True, False])
async def test_a_tool_nobody_asked_about_waits_for_the_human(world: World, approve: bool) -> None:
    task = await call(world)
    [row] = world.approvals.pending()
    assert (row.rule, row.detail["arguments"]) == (REMEMBER, {"content": "x"})
    world.approvals.decide([row.id], approve=approve)
    if approve:
        await task
    else:
        with pytest.raises(ToolError):
            await task


async def test_a_grant_is_good_for_one_call_of_that_tool_and_agent(world: World) -> None:
    world.grants.add("bob", REMEMBER)
    world.grants.add("ana", "mcp__santobot__santo_send_message")
    world.grants.add("ana", REMEMBER)
    await (await call(world))
    assert world.approvals.recent() == []
    task = await call(world)
    assert len(world.approvals.pending()) == 1
    task.cancel()


async def test_a_grant_is_used_up_even_if_it_was_not_needed(world: World) -> None:
    world.grants.add("ana", REMEMBER)
    world.mode = PermissionMode.FULL
    await (await call(world))
    assert world.grants.take("ana", REMEMBER) is False


async def test_a_denial_beats_a_grant(world: World) -> None:
    world.grants.add("ana", REMEMBER)
    world.agents.add_rule("ana", "deny", REMEMBER)
    with pytest.raises(ToolError, match="regra do agente"):
        await (await call(world))


@pytest.mark.parametrize("by_org", [True, False])
async def test_an_ask_rule_for_a_tool_holds_in_full_mode(world: World, by_org: bool) -> None:
    world.mode = PermissionMode.FULL
    tool = "mcp__santobot__santo_browser_open"  # even one that asks by itself
    if by_org:
        world.org = OrgPolicy(ask=(parse_rule(tool),))
    else:
        world.agents.add_rule("ana", "ask", tool)
    task = await call(world, tool)
    assert len(world.approvals.pending()) == 1
    task.cancel()


async def test_tools_that_ask_by_themselves_are_not_asked_twice(world: World) -> None:
    for tool in ("santo_browser_open", "santo_screen_click", "santo_app_open"):
        await (await call(world, f"mcp__santobot__{tool}"))
    assert world.approvals.recent() == []


async def test_a_request_can_become_a_rule_unless_something_else_asks(world: World) -> None:
    task = await start(world)
    [approval] = world.approvals.pending()
    assert world.approvals.standing_rule(approval.id) == "Browser(domain:www.example.com)"
    # A rule for another site would leave this request waiting.
    assert not world.approvals.covers(approval.id, parse_rule("Browser(domain:other.example)"))
    task.cancel()
    await asyncio.sleep(0)

    world.org = OrgPolicy(ask=(parse_rule("Browser(domain:example.com)"),))
    task = await start(world)
    [approval] = world.approvals.pending()
    assert world.approvals.standing_rule(approval.id) is None
    task.cancel()


def test_allows_is_what_passes_without_asking(world: World) -> None:
    action = Action(RuleKind.APP, "com.apple.Notes")
    assert not world.gate.allows("ana", action)
    world.agents.add_rule("ana", "allow", "App(com.apple.Notes)")
    assert world.gate.allows("ana", action)
    world.org = OrgPolicy(deny=(parse_rule("App(com.apple.Notes)"),))
    assert not world.gate.allows("ana", action)
    assert world.approvals.recent() == []


async def test_a_denial_by_name_holds_for_the_bundle_id_even_in_full_mode(world: World) -> None:
    world.mode = PermissionMode.FULL
    world.agents.add_rule("ana", "deny", "App(TextEdit)")
    action = Action(RuleKind.APP, "com.apple.TextEdit", ("TextEdit",))
    assert world.gate.denies("ana", action)
    with pytest.raises(ToolError):
        await world.gate.require("ana", action, title="t")


async def test_an_allow_by_name_still_does_not_release_the_bundle_id(world: World) -> None:
    world.agents.add_rule("ana", "allow", "App(TextEdit)")
    assert not world.gate.allows("ana", Action(RuleKind.APP, "com.apple.TextEdit", ("TextEdit",)))


async def test_control_and_launch_are_released_apart(world: World) -> None:
    control = Action(RuleKind.APP, "com.apple.Notes")
    launch = Action(RuleKind.OPEN, "com.apple.Notes")
    world.agents.add_rule("ana", "allow", "App(com.apple.Notes)")
    assert world.gate.allows("ana", control) and not world.gate.allows("ana", launch)


async def test_approve_always_on_a_launch_offers_the_open_rule(world: World) -> None:
    task = await start(world, Action(RuleKind.OPEN, "com.apple.Notes"))
    [approval] = world.approvals.pending()
    assert approval.rule == "Open(com.apple.Notes)"
    assert world.approvals.standing_rule(approval.id) == "Open(com.apple.Notes)"
    task.cancel()


@pytest.mark.parametrize("mode", [PermissionMode.ASK, PermissionMode.FULL])
async def test_ask_always_beats_modes_and_allow_rules(world: World, mode: PermissionMode) -> None:
    world.mode = mode
    action = Action(RuleKind.APP, "com.apple.Terminal")
    world.agents.add_rule("ana", "allow", "App(com.apple.Terminal)")
    task = asyncio.create_task(
        world.gate.require("ana", action, title="t", detail={"x": 1}, ask_always=True)
    )
    await asyncio.sleep(0)
    [approval] = world.approvals.pending()
    assert world.approvals.standing_rule(approval.id) is None  # no rule would spare this
    assert not world.approvals.covers(approval.id, parse_rule("App(*)"))
    world.approvals.decide([approval.id], approve=True)
    await task


async def test_ask_always_does_not_revive_a_denied_app(world: World) -> None:
    world.agents.add_rule("ana", "deny", "App(com.apple.Terminal)")
    with pytest.raises(ToolError):
        await world.gate.require(
            "ana", Action(RuleKind.APP, "com.apple.Terminal"), title="t", ask_always=True
        )
    assert world.approvals.recent() == []
