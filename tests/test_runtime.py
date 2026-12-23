from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider, say_ok
from santobot import runtime as runtime_module
from santobot.agents import AgentStore
from santobot.approvals import Approval, ApprovalBroker
from santobot.audit import Audit
from santobot.bus import EventBus
from santobot.db import Database
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy, PolicyError
from santobot.permissions.rules import parse_rule
from santobot.providers.base import (
    FsDenied,
    McpServerSpec,
    PermissionDecision,
    ProviderCrashed,
    ProviderEvent,
    TurnResult,
)
from santobot.runtime import AgentRuntime, RuntimeDeps
from santobot.taskqueue import Task, TaskQueue

ALLOW, REJECT = PermissionDecision.ALLOW, PermissionDecision.REJECT
GH = "ghp_" + "a1B2c3D4" * 5
REMEMBER = "mcp__santobot__santo_memory_remember"
BRIDGE = McpServerSpec("santobot", "python", ("-m", "santobot.mcp_bridge"))


def org(allows_full: bool = True, **rules: str) -> OrgPolicy:
    return OrgPolicy(
        allows_full=allows_full, **{effect: (parse_rule(text),) for effect, text in rules.items()}
    )


class World:
    def __init__(self, db: Database, tmp_path: Path) -> None:
        self.db = db
        self.ws = tmp_path / "ws"
        self.ws.mkdir()
        self.outside = tmp_path / "outside"
        self.outside.mkdir()
        self.agents = AgentStore(db, tmp_path / "home")
        self.agents.create("ana", workspace=self.ws)
        self.bus = EventBus()
        self.audit = Audit(db, tmp_path / "logs", self.bus)
        self.approvals = ApprovalBroker(db, self.audit)
        self.queue = TaskQueue(db)
        self.devin = FakeDevin()
        self.org = OrgPolicy()
        self.deps = RuntimeDeps(
            db=db,
            agents=self.agents,
            audit=self.audit,
            approvals=self.approvals,
            org_policy=lambda: self.org,
            provider_factory=self.devin.factory,
            mcp_servers=lambda agent_id: [BRIDGE],
            platform="darwin",
        )
        self.runtime = AgentRuntime("ana", self.deps)

    def task(self, prompt: str = "faça") -> Task:
        return self.queue.enqueue("ana", prompt)

    async def turn(self, prompt: str = "faça") -> TurnResult:
        return await asyncio.wait_for(self.runtime.run_turn(self.task(prompt)), 5)

    async def during(self, action: Callable[[FakeProvider], Awaitable[Any]]) -> Any:
        """Run ``action`` inside a turn and return what it returned or raised."""
        task = self.begin(action)
        return await asyncio.wait_for(task, 5)

    def begin(self, action: Callable[[FakeProvider], Awaitable[Any]]) -> asyncio.Task[Any]:
        outcome: list[Any] = []

        async def script(provider: FakeProvider, prompt: str) -> None:
            try:
                outcome.append(await action(provider))
            except FsDenied as exc:
                outcome.append(exc)

        async def run() -> Any:
            self.devin.script = script
            await self.runtime.run_turn(self.task())
            return outcome[0] if outcome else None

        return asyncio.create_task(run())

    async def pending(self, count: int = 1) -> list[Approval]:
        for _ in range(200):
            rows = self.approvals.pending()
            if len(rows) >= count:
                return rows
            await asyncio.sleep(0)
        raise AssertionError("nothing became pending")

    def kinds(self) -> list[str]:
        return [event.kind for event in self.audit.list()]

    def payloads(self, kind: str) -> list[dict[str, Any]]:
        return [event.payload for event in self.audit.list(kind=kind)]

    def sessions(self) -> list[tuple[str, str]]:
        rows = self.db.query("SELECT provider_session_id, status FROM sessions ORDER BY id")
        return [tuple(row) for row in rows]


@pytest.fixture
def world(db: Database, tmp_path: Path) -> World:
    return World(db, tmp_path.resolve())


# --- start-up and sessions ---------------------------------------------------------------


async def test_a_turn(world: World) -> None:
    assert world.runtime.effective_mode is None
    result = await world.turn("oi")
    assert (result.stop_reason, result.text) == ("end_turn", "ok")
    provider = world.devin.last
    assert provider.prompts == ["oi"]
    assert provider.cwd == world.ws
    assert provider.mcp_servers == (BRIDGE,)
    assert (provider.sandbox, provider.model, provider.resume_asked) == (False, None, None)
    assert world.runtime.effective_mode is PermissionMode.ASK
    assert world.sessions() == [("s1", "active")]
    assert world.kinds() == [
        "turn.started",
        "session.started",
        "mode.applied",
        "agent.message",
        "turn.finished",
    ]
    assert world.payloads("turn.started")[0]["prompt"] == "oi"
    assert world.payloads("agent.message") == [{"text": "ok"}]
    assert world.payloads("turn.finished")[0]["stop_reason"] == "end_turn"


async def test_the_provider_is_reused(world: World) -> None:
    await world.turn()
    await world.turn()
    assert len(world.devin.spawned) == 1


async def test_devin_config(world: World) -> None:
    world.agents.add_rule("ana", "deny", "Exec(rm)")
    world.agents.add_rule("ana", "deny", "App(Safari)")
    world.agents.add_rule("ana", "allow", "Exec(ls)")
    world.agents.add_rule("ana", "deny", "lixo")
    world.agents.add_rule("ana", "ask", "Exec(touch)")
    world.agents.add_rule("ana", "ask", "App(Mail)")
    world.org = OrgPolicy(
        allow=(parse_rule("Exec(cat)"),),
        ask=tuple(parse_rule(r) for r in ("Write(/data)", "Browser(domain:b.com)")),
        deny=tuple(parse_rule(r) for r in ("Read(**/.env)", "mcp__x__*", "Browser(domain:a.com)")),
    )
    path = world.agents.agent_dir("ana") / "devin-config.json"
    path.write_text("old")
    path.chmod(0o644)
    await world.turn()
    await world.during(lambda p: p.permission("Exec(ls)", "ls"))
    assert world.devin.last.config_path == path
    assert json.loads(path.read_text()) == {
        "version": 1,
        "permissions": {
            "allow": [],
            "ask": ["Write(/data)", "Exec(touch)", "web_search"],
            "deny": ["Read(**/.env)", "mcp__x__*", "Exec(rm)"],
        },
    }
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert world.payloads("policy.invalid_rule") == [{"rule": "lixo"}]


@pytest.mark.parametrize(
    ("mode", "org_allows_full", "asks"),
    [
        ("ask", True, True),
        ("accept_edits", True, True),
        ("smart", True, True),
        ("full_sandbox", True, True),  # what is searched for leaves the sandbox
        ("full", True, False),
        ("full", False, True),
    ],
)
async def test_devin_has_to_ask_before_searching_the_web(
    world: World, mode: str, org_allows_full: bool, asks: bool
) -> None:
    """Left alone, Devin searches without asking in every mode: seen with the real one."""
    world.agents.set_permission_mode("ana", mode)
    world.org = OrgPolicy(allows_full=org_allows_full)
    await world.turn()
    config = json.loads((world.agents.agent_dir("ana") / "devin-config.json").read_text())
    assert ("web_search" in config["permissions"]["ask"]) is asks


async def test_a_web_search_waits_for_the_human(world: World) -> None:
    # As the real Devin asks: no rule, no command, no address.
    task = world.begin(lambda p: p.permission(""))
    await world.pending()
    [approval] = world.approvals.pending()
    assert world.approvals.standing_rule(approval.id) is None
    world.approvals.decide([approval.id], approve=False)
    assert await asyncio.wait_for(task, 5) is PermissionDecision.REJECT


@pytest.mark.parametrize(
    ("wanted", "used", "swapped"),
    [
        ("claude-sonnet-5-6-medium", "swe-2-flash-medium", True),
        ("swe-1-6-slow", "swe-1-6-slow", False),
        ("SWE 1.6 slow", "swe-1-6-slow", False),
        ("sonnet", "claude-sonnet-5-6-medium", False),  # a family stands for its models
        (None, "swe-2-flash-medium", False),
    ],
)
async def test_a_swapped_model_is_noticed(
    world: World, wanted: str | None, used: str, swapped: bool
) -> None:
    """The real Devin opens the session with its default model and says nothing."""
    world.agents.set_model("ana", wanted)
    world.devin.model_in_use = (used, False)
    await world.turn()
    assert world.payloads("model.applied") == [
        {"requested": wanted, "used": used, "sees_images": False, "swapped": swapped}
    ]


async def test_an_unknown_model_is_not_reported(world: World) -> None:
    await world.turn()
    assert world.payloads("model.applied") == []


async def test_session_survives_a_new_runtime(world: World) -> None:
    await world.turn()
    await world.runtime.stop()
    await world.runtime.stop()
    assert world.runtime.effective_mode is None
    world.runtime = AgentRuntime("ana", world.deps)
    await world.turn()
    assert world.devin.last.resume_asked == "s1"
    assert world.sessions() == [("s1", "active")]
    assert "session.resumed" in world.kinds()
    messages = world.payloads("agent.message")
    assert messages == [{"text": "ok"}, {"text": "ok"}]  # the replay is not recorded
    assert "tool.call" not in world.kinds()


@pytest.mark.parametrize("unsupported", [True, False])
async def test_resume_impossible_starts_over(world: World, unsupported: bool) -> None:
    await world.turn()
    await world.runtime.stop()
    if unsupported:
        world.devin.can_load = False
    else:
        world.devin.sessions = ["lost"]
    await world.turn()
    assert world.sessions() == [("s1", "closed"), ("s2", "active")]
    first, second = world.payloads("session.started")
    assert first["resume_attempted"] is False
    assert second["resume_attempted"] is True


async def test_a_session_that_crashes_on_load_is_not_tried_again(world: World) -> None:
    await world.turn()
    await world.runtime.stop()
    world.devin.crash_on_load = True
    with pytest.raises(ProviderCrashed):
        await world.turn()
    assert world.sessions() == [("s1", "closed")]
    await world.turn()
    assert world.sessions() == [("s1", "closed"), ("s2", "active")]


async def test_crash_restarts_and_resumes(world: World) -> None:
    with pytest.raises(ProviderCrashed):
        await world.during(lambda p: p.crash())
    assert world.kinds()[-1] == "provider.crashed"
    assert world.runtime.effective_mode is None
    assert await world.during(lambda p: p.permission("mcp__santobot__santo_list_agents")) is ALLOW
    assert len(world.devin.spawned) == 2
    assert world.devin.last.resume_asked == "s1"


async def test_failed_start_is_not_reused(world: World) -> None:
    world.devin.modes = ("plan",)  # accept-edits cannot be set
    with pytest.raises(Exception, match="unknown mode"):
        await world.turn()
    assert world.kinds()[-1] == "turn.failed"
    assert world.devin.last.closed
    assert world.runtime.effective_mode is None
    world.devin.modes = ("accept-edits",)
    await world.turn()
    assert len(world.devin.spawned) == 2


# --- modes -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("mode", "sandbox", "acp_mode"),
    [
        ("accept_edits", False, "accept-edits"),
        ("smart", False, "smart"),
        ("full", False, "bypass"),
        ("full_sandbox", True, "autonomous"),
    ],
)
async def test_mode_is_applied(world: World, mode: str, sandbox: bool, acp_mode: str) -> None:
    world.agents.set_permission_mode("ana", mode)
    await world.turn()
    assert [p.sandbox for p in world.devin.spawned] == [sandbox]
    assert world.devin.last.mode == acp_mode
    assert world.runtime.effective_mode == PermissionMode(mode)
    [applied] = world.payloads("mode.applied")
    assert (applied["requested"], applied["effective"], applied["reason"]) == (mode, mode, None)


@pytest.mark.parametrize("mode", ["full", "full_sandbox"])
async def test_org_without_full_is_an_audited_downgrade(world: World, mode: str) -> None:
    world.agents.set_permission_mode("ana", mode)
    world.org = org(allows_full=False)
    await world.turn()
    assert [p.sandbox for p in world.devin.spawned] == [False]
    assert world.devin.last.mode == "accept-edits"
    assert world.runtime.effective_mode is PermissionMode.ASK
    [applied] = world.payloads("mode.applied")
    assert (applied["requested"], applied["effective"]) == (mode, "ask")
    assert "organização" in applied["reason"]


async def test_no_sandbox_on_windows(world: World) -> None:
    world.deps.platform = "win32"
    world.agents.set_permission_mode("ana", "full_sandbox")
    world.devin.modes = (*world.devin.modes, "autonomous")
    await world.turn()
    assert [p.sandbox for p in world.devin.spawned] == [False]
    assert world.runtime.effective_mode is PermissionMode.ASK
    assert world.payloads("mode.applied")[0]["reason"]


async def test_sandbox_without_autonomous_respawns_unsandboxed_in_ask(world: World) -> None:
    world.agents.set_permission_mode("ana", "full_sandbox")
    world.devin.sandbox_modes = ("plan",)
    await world.turn()
    assert [p.sandbox for p in world.devin.spawned] == [True, False]
    assert world.devin.spawned[0].closed
    assert world.devin.spawned[0].prompts == []
    assert world.devin.last.mode == "accept-edits"
    assert world.runtime.effective_mode is PermissionMode.ASK
    [applied] = world.payloads("mode.applied")
    assert (applied["effective"], bool(applied["reason"])) == ("ask", True)


async def test_setting_changes_restart_the_provider(world: World) -> None:
    await world.turn()
    world.agents.set_permission_mode("ana", "full_sandbox")
    await world.turn()
    world.agents.set_model("ana", "opus")
    await world.turn()
    world.org = org(deny="Exec(rm)")  # a new denial must reach Devin's own config
    await world.turn()
    world.org = org(allows_full=False, deny="Exec(rm)")
    await world.turn()
    assert [(p.sandbox, p.model) for p in world.devin.spawned] == [
        (False, None),
        (True, None),
        (True, "opus"),
        (True, "opus"),
        (False, "opus"),
    ]
    assert [p.closed for p in world.devin.spawned] == [True, True, True, True, False]
    assert world.runtime.effective_mode is PermissionMode.ASK


async def test_new_ask_rules_restart_the_provider(world: World) -> None:
    await world.turn()
    world.agents.add_rule("ana", "ask", "Exec(touch)")
    await world.turn()
    world.org = org(ask="Exec(npm publish)")
    await world.turn()
    await world.turn()
    assert [p.config["permissions"]["ask"] for p in world.devin.spawned] == [
        ["web_search"],
        ["Exec(touch)", "web_search"],
        ["Exec(npm publish)", "Exec(touch)", "web_search"],
    ]


@pytest.mark.parametrize(
    ("before", "after", "stopped"),
    [
        ("full", "ask", True),
        ("full", "full_sandbox", True),
        ("accept_edits", "ask", True),
        ("ask", "full", False),
        ("smart", "smart", False),
    ],
)
async def test_lowering_the_mode_stops_the_turn(
    world: World, before: str, after: str, stopped: bool
) -> None:
    world.agents.set_permission_mode("ana", before)
    entered, go = asyncio.Event(), asyncio.Event()

    async def action(provider: FakeProvider) -> None:
        entered.set()
        await go.wait()

    turn = world.begin(action)
    await asyncio.wait_for(entered.wait(), 5)
    world.agents.set_permission_mode("ana", after)
    world.runtime.mode_requested(PermissionMode(after))
    # At once: nothing Devin still asks is granted by the old mode.
    assert world.runtime.effective_mode == PermissionMode("ask" if stopped else before)
    if not stopped:
        go.set()
    await asyncio.wait_for(turn, 5)
    [finished] = world.payloads("turn.finished")
    assert finished["stop_reason"] == ("cancelled" if stopped else "end_turn")
    assert world.payloads("mode.lowered") == (
        [{"from": before, "to": after, "turn_cancelled": True}] if stopped else []
    )
    await world.during(lambda p: p.say("x"))
    assert world.runtime.effective_mode == PermissionMode(after)


async def test_lowering_the_mode_between_turns(world: World) -> None:
    world.runtime.mode_requested(PermissionMode.ASK)  # nothing is open yet
    world.agents.set_permission_mode("ana", "full")
    await world.turn()
    world.runtime.mode_requested(PermissionMode.ASK)
    assert world.runtime.effective_mode is PermissionMode.ASK
    # The Devin process is still in bypass, so it must not be used again as it is.
    await world.turn()
    assert len(world.devin.spawned) == 2
    assert world.runtime.effective_mode is PermissionMode.FULL
    assert world.payloads("mode.lowered")[0]["turn_cancelled"] is False


async def test_mode_changed_while_starting_is_applied_before_the_prompt(world: World) -> None:
    world.agents.set_permission_mode("ana", "full")

    async def on_open() -> None:
        world.devin.on_open = None
        world.agents.set_permission_mode("ana", "ask")
        world.runtime.mode_requested(PermissionMode.ASK)

    world.devin.on_open = on_open
    await world.turn()
    assert world.runtime.effective_mode is PermissionMode.ASK
    assert [p.prompts for p in world.devin.spawned] == [[], ["faça"]]
    assert world.devin.last.mode == "accept-edits"


@pytest.mark.parametrize(
    ("mode", "stopped"),
    [
        ("ask", False),
        ("accept_edits", False),
        ("smart", True),
        ("full", True),
        ("full_sandbox", True),
    ],
)
async def test_tighter_permissions_stop_a_turn_devin_judges_by_itself(
    world: World, mode: str, stopped: bool
) -> None:
    world.agents.set_permission_mode("ana", mode)
    entered, go = asyncio.Event(), asyncio.Event()

    async def action(provider: FakeProvider) -> None:
        entered.set()
        await go.wait()

    turn = world.begin(action)
    await asyncio.wait_for(entered.wait(), 5)
    world.runtime.permissions_tightened()
    assert world.runtime.effective_mode == PermissionMode("ask" if stopped else mode)
    if not stopped:
        go.set()
    await asyncio.wait_for(turn, 5)
    [finished] = world.payloads("turn.finished")
    assert finished["stop_reason"] == ("cancelled" if stopped else "end_turn")
    assert world.payloads("permissions.tightened") == (
        [{"mode": mode, "turn_cancelled": True}] if stopped else []
    )
    await world.during(lambda p: p.say("x"))
    assert len(world.devin.spawned) == (2 if stopped else 1)
    assert world.runtime.effective_mode == PermissionMode(mode)


async def test_rule_added_while_starting_reaches_devin_before_the_prompt(world: World) -> None:
    world.agents.set_permission_mode("ana", "full")

    async def on_open() -> None:
        world.devin.on_open = None
        world.agents.add_rule("ana", "deny", "Exec(rm)")
        world.runtime.permissions_tightened()

    world.devin.on_open = on_open
    await world.turn()
    assert [p.prompts for p in world.devin.spawned] == [[], ["faça"]]
    assert world.devin.last.config["permissions"]["deny"] == ["Exec(rm)"]


async def test_devin_dying_right_after_it_starts_is_not_retried_for_ever(world: World) -> None:
    real = world.devin.factory

    def dying(*args: Any, **options: Any) -> FakeProvider:
        provider = real(*args, **options)

        async def set_mode(mode_id: str) -> None:
            assert len(world.devin.spawned) < 5
            provider.closed = True

        provider.set_mode = set_mode  # type: ignore[method-assign]
        return provider

    world.deps.provider_factory = dying
    world.agents.set_permission_mode("ana", "full")
    with pytest.raises(ProviderCrashed):
        await world.turn()
    assert len(world.devin.spawned) == 1


async def test_mode_changed_by_devin_itself_stops_the_turn(world: World) -> None:
    async def action(provider: FakeProvider) -> None:
        await provider.handlers.on_event(ProviderEvent("mode", {"mode_id": "bypass"}))
        await asyncio.Event().wait()

    await world.during(action)
    assert world.payloads("turn.finished")[0]["stop_reason"] == "cancelled"
    assert world.payloads("mode.unexpected") == [{"expected": "accept-edits", "mode_id": "bypass"}]
    await world.turn()  # in a new process, back in the mode SantoBot wants
    assert len(world.devin.spawned) == 2
    assert world.devin.last.mode == "accept-edits"


# --- permission requests -----------------------------------------------------------------


async def test_allowed_by_category(world: World) -> None:
    world.agents.set_categories("ana", ["build_test"])
    assert await world.during(lambda p: p.permission("Exec(pytest)", "pytest -q")) is ALLOW
    assert world.approvals.recent() == []
    [allowed] = world.payloads("permission.allowed")
    assert allowed["command"] == "pytest -q"


@pytest.mark.parametrize("approve", [True, False])
async def test_asks_the_human(world: World, approve: bool) -> None:
    async def action(provider: FakeProvider) -> PermissionDecision:
        await provider.tool_call("t1", "Criar z.txt", command="touch z.txt")
        return await provider.permission("Exec(touch)", "touch z.txt", "t1")

    turn = world.begin(action)
    [row] = await world.pending()
    assert (row.origin, row.rule, row.title) == ("acp", "Exec(touch)", "Criar z.txt")
    assert row.detail["command"] == "touch z.txt"
    assert row.task_id == world.queue.list()[0].id
    world.approvals.decide([row.id], approve=approve)
    assert await turn is (ALLOW if approve else REJECT)
    assert ("permission.allowed" in world.kinds()) is approve


async def test_the_whole_command_line_counts(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Exec(touch)")
    turn = world.begin(lambda p: p.permission("Exec(touch)", "touch a; rm -rf b"))
    [row] = await world.pending()
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


async def test_a_different_command_in_the_tool_call_also_counts(world: World) -> None:
    world.org = org(deny="Exec(rm)")
    world.agents.add_rule("ana", "allow", "Exec(touch)")

    async def action(provider: FakeProvider) -> PermissionDecision:
        await provider.tool_call("t1", "x", command="rm b")
        return await provider.permission("Exec(touch)", "touch a", "t1")

    assert await world.during(action) is REJECT


async def test_org_ask_beats_the_agent_allow(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Exec(touch)")
    world.org = org(ask="Exec(touch)")
    turn = world.begin(lambda p: p.permission("Exec(touch)", "touch a"))
    [row] = await world.pending()
    assert "organização" in row.reason
    assert row.detail["org"] is True
    world.approvals.decide([row.id], approve=True)
    assert await turn is ALLOW


async def test_org_deny_is_refused_without_asking(world: World) -> None:
    world.org = org(deny="Exec(touch)")
    assert await world.during(lambda p: p.permission("Exec(touch)", "touch a")) is REJECT
    assert world.approvals.recent() == []
    assert "organização" in world.payloads("permission.denied")[0]["reason"]


@pytest.mark.parametrize(
    ("mode", "ask"),
    [
        ("ask", ["web_search"]),
        ("accept_edits", ["web_search"]),
        ("smart", ["Exec(touch)", "Exec(*)", "web_search"]),
        ("full", ["Exec(touch)", "Exec(*)"]),
        ("full_sandbox", ["Exec(touch)", "Exec(*)", "web_search"]),
    ],
)
async def test_modes_that_run_commands_by_themselves_must_ask_about_each(
    world: World, mode: str, ask: list[str]
) -> None:
    world.agents.set_permission_mode("ana", mode)
    if "Exec(touch)" in ask:
        world.agents.add_rule("ana", "ask", "Exec(touch)")
    await world.turn()
    assert world.devin.last.config["permissions"] == {"allow": [], "ask": ask, "deny": []}


async def run_command(provider: FakeProvider, command: str) -> PermissionDecision | str:
    """Like the real Devin in these modes, which only asks about what its config says to ask."""
    if "Exec(*)" not in provider.config["permissions"]["ask"]:
        return "ran without asking"
    return await provider.permission(f"Exec({command.split()[0]})", command)


@pytest.mark.parametrize("mode", ["full", "full_sandbox"])
@pytest.mark.parametrize("command", ["ls", "touch a && npm test", "echo $(date) > a"])
async def test_ordinary_commands_run_silently_in_full_mode(
    world: World, mode: str, command: str
) -> None:
    world.agents.set_permission_mode("ana", mode)
    world.org = org(deny="Read(**/.env)")
    assert await world.during(lambda p: run_command(p, command)) is ALLOW
    assert await world.during(lambda p: p.permission("Exec(*)", command)) is ALLOW
    assert world.approvals.recent() == []


@pytest.mark.parametrize("mode", ["smart", "full", "full_sandbox"])
async def test_a_denied_file_is_protected_from_commands_in_every_mode(
    world: World, mode: str
) -> None:
    (world.ws / ".env").write_text("x")
    world.agents.set_permission_mode("ana", mode)
    world.org = org(deny="Read(**/.env)")
    assert await world.during(lambda p: run_command(p, "cat .e*")) is REJECT


@pytest.mark.parametrize("mode", ["smart", "full", "full_sandbox"])
@pytest.mark.parametrize("command", ["env curl x", "find . -exec curl x", "cat {home}/santobot.db"])
async def test_getting_around_a_protection_is_never_silent(
    world: World, mode: str, command: str
) -> None:
    world.agents.set_permission_mode("ana", mode)
    world.agents.add_rule("ana", "deny", "Exec(curl)")
    line = command.format(home=world.agents.home)
    turn = world.begin(lambda p: run_command(p, line))
    if command.startswith("env"):
        assert await turn is REJECT
        return
    [row] = await world.pending()
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


async def test_devin_naming_program_and_first_argument_is_still_our_ask(world: World) -> None:
    # Seen live (Devin 3000.17.27): `echo hi > a.txt` arrives as Exec(echo hi).
    world.agents.set_permission_mode("ana", "full")
    turn = world.during(lambda p: p.permission("Exec(echo hi)", "echo hi > a.txt"))
    assert await turn is ALLOW
    assert world.approvals.recent() == []


async def test_smart_mode_asks_about_commands_nothing_allows(world: World) -> None:
    world.agents.set_permission_mode("ana", "smart")
    world.agents.set_categories("ana", [])  # smart reads and builds without them
    assert await world.during(lambda p: run_command(p, "ls")) is ALLOW
    assert await world.during(lambda p: run_command(p, "pytest -q")) is ALLOW
    turn = world.begin(lambda p: run_command(p, "touch a"))
    [row] = await world.pending()
    assert row.detail["org"] is False
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


@pytest.mark.parametrize(
    ("rule", "command", "raw_input"),
    [
        ("Exec(curl)", "ls", {}),  # not about this command
        ("Write(/data)", None, {"file_path": "/data/a"}),
        ("mcp__jira__get", None, {}),
    ],
)
async def test_devin_asking_in_full_mode_for_its_own_reasons_is_the_org(
    world: World, rule: str, command: str | None, raw_input: dict[str, str]
) -> None:
    world.agents.set_permission_mode("ana", "full")
    turn = world.begin(lambda p: p.permission(rule, command, **raw_input))
    [row] = await world.pending()
    assert "organização" in row.reason
    world.approvals.decide([row.id], approve=True)
    assert await turn is ALLOW


async def test_a_real_org_ask_rule_still_needs_a_human_in_full_mode(world: World) -> None:
    world.agents.set_permission_mode("ana", "full")
    world.org = org(ask="Exec(touch)")
    turn = world.begin(lambda p: run_command(p, "touch a"))
    [row] = await world.pending()
    assert (row.detail["org"], row.detail["policy_rule"]) == (True, "Exec(touch)")
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("mode", ["full", "full_sandbox"])
async def test_agent_ask_rule_holds_in_full_mode(world: World, mode: str, approve: bool) -> None:
    world.agents.set_permission_mode("ana", mode)
    world.agents.add_rule("ana", "ask", "Exec(touch)")

    async def action(provider: FakeProvider) -> PermissionDecision | str:
        # In these modes the real Devin only asks about what its own config says to ask.
        if "Exec(touch)" not in provider.config["permissions"]["ask"]:
            return "ran without asking"
        return await provider.permission("Exec(touch)", "touch a")

    turn = world.begin(action)
    [row] = await world.pending()
    await asyncio.sleep(0.01)
    assert not turn.done()
    world.approvals.decide([row.id], approve=approve)
    assert await turn is (ALLOW if approve else REJECT)


@pytest.mark.parametrize(
    ("rule", "command"),
    [
        ("", None),
        ("lixo(", "ls"),
        ("Exec(touch)", None),
        ("Write(/tmp)", None),
        ("Fetch(domain:a.com)", None),
        ("mcp__santobot__*", None),
        ("Browser(domain:a.com)", None),
    ],
)
async def test_unrecognised_requests_ask(world: World, rule: str, command: str | None) -> None:
    world.agents.set_categories("ana", ["shell_read", "workspace_read", "santo_read"])
    for text in ("Exec(*)", "Write(/**)", "Fetch(domain:*)", "mcp__*", "Browser(domain:*)"):
        world.agents.add_rule("ana", "allow", text)
    turn = world.begin(lambda p: p.permission(rule, command))
    [row] = await world.pending()
    assert "não reconhecido" in row.reason
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


async def test_unrecognised_request_still_obeys_a_denial(world: World) -> None:
    world.org = org(deny="Exec(rm)")
    assert await world.during(lambda p: p.permission("???", "rm -rf x")) is REJECT
    assert world.approvals.recent() == []


@pytest.mark.parametrize(
    ("allow", "rule", "raw_input"),
    [
        ("Read(/data)", "Read(/data)", {"file_path": "/data/a"}),
        ("Write(/data)", "Write(/data)", {"file_path": "/data/a"}),
        ("Fetch(domain:a.com)", "Fetch(domain:a.com)", {"url": "https://a.com/x"}),
        ("mcp__jira__*", "mcp__jira__get", {}),
    ],
)
async def test_target_comes_from_the_tool_call(
    world: World, allow: str, rule: str, raw_input: dict[str, str]
) -> None:
    world.agents.add_rule("ana", "allow", allow)

    async def action(provider: FakeProvider) -> PermissionDecision:
        await provider.tool_call("t1", "x", **raw_input)
        return await provider.permission(rule, None, "t1")

    assert await world.during(action) is ALLOW
    assert await world.during(lambda p: p.permission(rule, None, "t1", **raw_input)) is ALLOW


async def test_every_location_of_a_tool_call_counts(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Read(/data)")

    def action(*paths: str) -> Callable[[FakeProvider], Awaitable[PermissionDecision]]:
        async def run(provider: FakeProvider) -> PermissionDecision:
            data = {"tool_call_id": "t1", "title": "x", "raw_input": {}, "paths": list(paths)}
            await provider.handlers.on_event(ProviderEvent("tool_call", data))
            return await provider.permission("Read(/data)", None, "t1")

        return run

    assert await world.during(action("/data/a", "/data/b")) is ALLOW
    turn = world.begin(action("/data/a", "/etc/passwd"))
    [row] = await world.pending()
    assert row.detail["paths"] == ["/data/a", "/etc/passwd"]
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT
    world.agents.add_rule("ana", "deny", "Read(/data/b)")
    assert await world.during(action("/data/a", "/data/b")) is REJECT


@pytest.mark.parametrize("wrapped", [True, False])
@pytest.mark.parametrize("tool", ["santo_browser_open", "santo_screen_click"])
async def test_tools_that_ask_by_themselves_are_not_asked_twice(
    world: World, tool: str, wrapped: bool
) -> None:
    name = f"mcp__santobot__{tool}"
    rule = f"Mcp({name})" if wrapped else name
    assert await world.during(lambda p: p.permission(rule)) is ALLOW
    assert world.approvals.recent() == []


@pytest.mark.parametrize("effect", ["ask", "deny"])
@pytest.mark.parametrize("by_org", [True, False])
async def test_rules_for_a_tool_that_asks_by_itself_still_hold(
    world: World, effect: str, by_org: bool
) -> None:
    if by_org:
        world.org = org(**{effect: "mcp__santobot__santo_browser_*"})
    else:
        world.agents.add_rule("ana", effect, "mcp__santobot__santo_browser_*")
    turn = world.begin(lambda p: p.permission("mcp__santobot__santo_browser_open"))
    if effect == "ask":
        [row] = await world.pending()
        world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


@pytest.mark.parametrize(
    ("rule", "command"),
    [
        ("mcp__santobot__santo_send_message", None),
        ("mcp__other__santo_browser_open", None),
        ("mcp__santobot__santo_browser_*", None),
        ("santo_browser_open", None),
        ("mcp__santobot__santo_browser_open", "rm -rf x"),
    ],
)
async def test_anything_else_is_still_asked(world: World, rule: str, command: str | None) -> None:
    turn = world.begin(lambda p: p.permission(rule, command))
    [row] = await world.pending()
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


@pytest.mark.parametrize("rule", [REMEMBER, f"Mcp({REMEMBER})"])
@pytest.mark.parametrize("approve", [True, False])
async def test_an_allowed_tool_call_is_granted_once_and_only_in_its_turn(
    world: World, approve: bool, rule: str
) -> None:
    grants = world.deps.grants
    taken: list[bool] = []

    async def action(provider: FakeProvider) -> None:
        await provider.permission(rule)
        taken.extend(grants.take("ana", REMEMBER) for _ in range(2))
        await provider.permission(rule)

    turn = world.begin(action)
    for _ in range(2):
        [row] = await world.pending()
        world.approvals.decide([row.id], approve=approve)
        await asyncio.sleep(0.01)
    await turn
    assert taken == [approve, False]
    assert grants.take("ana", REMEMBER) is False  # the second one died with the turn


async def test_cancelling_takes_grants_back_even_if_devin_goes_on(world: World) -> None:
    world.devin.honours_cancel = False
    name = "mcp__santobot__santo_list_agents"
    ready, go = asyncio.Event(), asyncio.Event()

    async def action(provider: FakeProvider) -> bool:
        await provider.permission(name)
        ready.set()
        await go.wait()
        return world.deps.grants.take("ana", name)

    turn = world.begin(action)
    await asyncio.wait_for(ready.wait(), 5)
    cancel = asyncio.create_task(world.runtime.cancel())
    await asyncio.sleep(0)
    go.set()
    assert await turn is False
    await cancel


async def test_no_grant_outside_a_turn(world: World) -> None:
    await world.turn()
    name = "mcp__santobot__santo_list_agents"
    assert await world.devin.last.permission(name) is ALLOW
    assert world.deps.grants.take("ana", name) is False


async def test_tool_calls_are_forgotten_between_turns(world: World) -> None:
    world.agents.add_rule("ana", "allow", "Read(/data)")
    await world.during(lambda p: p.tool_call("t1", "x", file_path="/data/a"))
    turn = world.begin(lambda p: p.permission("Read(/data)", None, "t1"))
    [row] = await world.pending()
    world.approvals.decide([row.id], approve=False)
    assert await turn is REJECT


async def test_a_denial_added_while_waiting_wins(world: World) -> None:
    turn = world.begin(lambda p: p.permission("Exec(touch)", "touch a"))
    [row] = await world.pending()
    world.org = org(deny="Exec(touch)")
    world.approvals.decide([row.id], approve=True)
    assert await turn is REJECT


async def test_nothing_can_be_asked_outside_a_turn(world: World) -> None:
    await world.turn()
    assert await world.devin.last.permission("Exec(touch)", "touch a") is REJECT
    assert world.approvals.recent() == []


# --- files -------------------------------------------------------------------------------


async def test_read_in_the_workspace(world: World) -> None:
    text = "um\r\ndois\x0cx\ntrês\nquatro"
    (world.ws / "a.txt").write_bytes(text.encode() + b"\xff")
    path = str(world.ws / "a.txt")

    async def action(provider: FakeProvider) -> list[str]:
        read = provider.handlers.read_text_file
        return [
            await read(path, None, None),
            await read(path, 2, 2),
            await read(path, None, 1),
            await read(path, 4, None),
            await read(path, 9, 3),
            await read("a.txt", 1, 1),
        ]

    assert await world.during(action) == [
        text + "\ufffd",
        "dois\x0cx\ntrês\n",
        "um\r\n",
        "quatro\ufffd",
        "",
        "um\r\n",
    ]
    events = world.payloads("fs.read")
    assert events[0] == {"path": path, "allowed": True}
    assert "dois" not in str(events)


@pytest.mark.parametrize("name", ["missing", ".", "bad\x00name"])
async def test_unreadable_paths(world: World, name: str) -> None:
    result = await world.during(lambda p: p.handlers.read_text_file(name, None, None))
    assert isinstance(result, FsDenied)


@pytest.mark.skipif(os.name != "posix", reason="POSIX FIFO")
async def test_a_fifo_does_not_block_the_app(world: World) -> None:
    os.mkfifo(world.ws / "fifo")
    result = await world.during(lambda p: p.handlers.read_text_file("fifo", None, None))
    assert isinstance(result, FsDenied)


@pytest.mark.parametrize("approve", [True, False])
@pytest.mark.parametrize("via_link", [True, False])
async def test_read_outside_asks(world: World, approve: bool, via_link: bool) -> None:
    secret = world.outside / "b.txt"
    secret.write_text("fora")
    path = secret
    if via_link:
        path = world.ws / "link.txt"
        path.symlink_to(secret)
    turn = world.begin(lambda p: p.handlers.read_text_file(str(path), None, None))
    [row] = await world.pending()
    assert (row.origin, row.rule) == ("acp", f"Read({secret})")
    world.approvals.decide([row.id], approve=approve)
    result = await turn
    if approve:
        assert result == "fora"
    else:
        assert isinstance(result, FsDenied)
    assert world.payloads("fs.read") == [{"path": str(secret), "allowed": approve}]


async def test_denied_name_is_denied_through_a_link(world: World) -> None:
    (world.ws / "plain.txt").write_text("x")
    (world.ws / "secret.txt").symlink_to(world.ws / "plain.txt")
    (world.ws / "other").symlink_to(world.ws / "real.key")
    (world.ws / "real.key").write_text("x")
    world.agents.add_rule("ana", "deny", "Read(**/secret.txt)")
    world.agents.add_rule("ana", "deny", "Read(**/*.key)")
    for name in ("secret.txt", "other"):
        result = await world.during(
            lambda p, name=name: p.handlers.read_text_file(name, None, None)
        )
        assert isinstance(result, FsDenied)
    assert world.approvals.recent() == []


async def test_path_swapped_while_waiting_is_refused(world: World) -> None:
    folder = world.outside / "d"
    folder.mkdir()
    (folder / "a").write_text("inocente")
    (world.outside / "secret").mkdir()
    (world.outside / "secret" / "a").write_text("segredo")
    turn = world.begin(lambda p: p.handlers.read_text_file(str(folder / "a"), None, None))
    [row] = await world.pending()
    folder.rename(world.outside / "moved")
    folder.symlink_to(world.outside / "secret")
    world.approvals.decide([row.id], approve=True)
    assert isinstance(await turn, FsDenied)


async def test_write_in_ask_mode_waits_for_the_human(world: World) -> None:
    path = world.ws / "sub" / "a.txt"
    turn = world.begin(lambda p: p.handlers.write_text_file(str(path), "olá\r\n"))
    [row] = await world.pending()
    assert row.rule == f"Write({path})"
    assert row.detail["content"] == "olá\r\n"  # the human sees what will be written
    assert not path.parent.exists()
    world.approvals.decide([row.id], approve=True)
    await turn
    assert path.read_bytes() == "olá\r\n".encode()
    [event] = world.payloads("fs.write")
    assert event == {"path": str(path), "bytes": 6, "allowed": True}


async def test_rejected_write(world: World) -> None:
    turn = world.begin(lambda p: p.handlers.write_text_file("a.txt", "x"))
    [row] = await world.pending()
    world.approvals.decide([row.id], approve=False)
    assert isinstance(await turn, FsDenied)
    assert not (world.ws / "a.txt").exists()
    assert world.payloads("fs.write")[0]["allowed"] is False


async def test_accept_edits_writes_directly_only_in_the_workspace(world: World) -> None:
    world.agents.set_permission_mode("ana", "accept_edits")
    await world.during(lambda p: p.handlers.write_text_file("a.txt", "x"))
    assert (world.ws / "a.txt").read_text() == "x"
    (world.ws / "out").symlink_to(world.outside)
    for path in ("out/b.txt", ".git/hooks/pre-commit"):
        turn = world.begin(
            lambda p, path=path: p.handlers.write_text_file(str(world.ws / path), "x")
        )
        [row] = await world.pending()
        world.approvals.decide([row.id], approve=False)
        assert isinstance(await turn, FsDenied)
    assert list(world.outside.iterdir()) == []


async def test_impossible_write_is_reported(world: World) -> None:
    world.agents.set_permission_mode("ana", "accept_edits")
    (world.ws / "dir").mkdir()
    result = await world.during(lambda p: p.handlers.write_text_file("dir", "x"))
    assert isinstance(result, FsDenied)


# --- events ------------------------------------------------------------------------------


async def test_events(world: World) -> None:
    async def action(provider: FakeProvider) -> None:
        await provider.say("um ")
        await provider.handlers.on_event(ProviderEvent("thought", {"text": "hmm"}))
        await provider.tool_call("t1", "ls", command="ls")
        await provider.tool_update("in_progress", "par")
        await provider.tool_update("completed", f"token {GH}")
        await provider.handlers.on_event(ProviderEvent("usage", {"n": 1}))
        await provider.handlers.on_event(ProviderEvent("other", {"n": 1}))
        await provider.handlers.on_event(ProviderEvent("mode", {"mode_id": "accept-edits"}))
        await provider.say("dois")

    async with world.bus.subscribe() as sub:
        await world.during(action)
        live = []
        while not sub._queue.empty():
            live.append(await anext(sub))
    assert [e["kind"] for e in live if e["id"] is None] == [
        "stream.message",
        "stream.thought",
        "stream.tool",
        "stream.message",
    ]
    assert world.payloads("agent.message") == [{"text": "um dois"}]
    assert world.payloads("tool.call")[0]["title"] == "ls"
    [result] = world.payloads("tool.result")
    assert (result["status"], result["tool_call_id"]) == ("completed", "t1")
    assert result["output"].startswith("token ")
    assert world.payloads("mode.changed") == [{"mode_id": "accept-edits"}]
    stored = str([tuple(row) for row in world.db.query("SELECT * FROM events")])
    assert GH not in stored
    assert "hmm" not in stored


async def live_text(world: World, *steps: str | None) -> list[str]:
    """Say the pieces of text in one turn; ``None`` stands for a tool call between them."""

    async def action(provider: FakeProvider) -> None:
        for step in steps:
            await (provider.tool_call() if step is None else provider.say(step))

    async with world.bus.subscribe() as sub:
        await world.during(action)
        live = []
        while not sub._queue.empty():
            event = await anext(sub)
            if event["kind"] == "stream.message":
                live.append(event["payload"]["text"])
            elif event["kind"] == "tool.call":
                live.append("<tool>")
        return live


PEM = "-----BEGIN RSA PRIVATE KEY-----\n" + "MIIEabcd1234\n" * 3 + "-----END RSA PRIVATE KEY-----"


@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (f"o token é {GH} e pronto", GH),
        ("use password=hunter2-hunter2 aqui", "hunter2"),
        ("chave: sk-" + "aB3" * 8, "aB3aB3"),
        (f"veja\n{PEM}\nfim", "MIIE"),
        ("Authorization: Bearer abcDEF123456789 ok", "abcDEF"),
    ],
)
@pytest.mark.parametrize("size", [1, 3, 7])
async def test_a_secret_split_over_chunks_is_never_streamed(
    world: World, text: str, secret: str, size: int
) -> None:
    chunks = [text[i : i + size] for i in range(0, len(text), size)]
    shown = "".join(await live_text(world, *chunks))
    assert "[REDACTED]" in shown
    for start in range(len(secret) - 4):
        assert secret[start : start + 5] not in shown


async def test_plain_text_is_streamed_in_full_and_as_it_comes(world: World) -> None:
    pieces = await live_text(world, "um do", "is três", " quatro")
    assert pieces == ["um ", "dois ", "três ", "quatro"]


async def test_text_held_back_is_shown_before_what_follows(world: World) -> None:
    assert await live_text(world, "Vou listar.", None, "Feito.") == [
        "Vou ",
        "listar.",
        "<tool>",
        "Feito.",
    ]


async def test_long_streams_stay_cheap_and_complete(world: World) -> None:
    lines = [" ".join(f"palavra{n}" for n in range(i, i + 20)) + "\n" for i in range(500)]
    lines[300] = f"{GH}\n"
    redacted: list[int] = []
    real = runtime_module.redact

    def counting(text: str) -> str:
        redacted.append(len(text))
        return real(text)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(runtime_module, "redact", counting)
        shown = "".join(await live_text(world, *lines))
    assert shown == "".join(lines).replace(GH, "[REDACTED]")
    assert max(redacted) < 20_000


# --- cancelling and failing --------------------------------------------------------------


async def test_cancel_expires_what_was_waiting(world: World) -> None:
    turn = world.begin(lambda p: p.permission("Exec(touch)", "touch a"))
    await world.pending()
    tool = asyncio.create_task(  # a SantoBot tool of the same agent, waiting too
        world.approvals.request("ana", origin="tool", rule="App(x)", title="x")
    )
    await world.pending(2)
    await world.runtime.cancel()
    await turn
    assert world.devin.last.cancels == 1
    assert await tool is False
    assert {row.status for row in world.approvals.recent()} == {"expired"}
    assert world.payloads("turn.finished")[0]["stop_reason"] == "cancelled"
    world.devin.script = say_ok
    await world.turn()  # the provider is still usable
    assert len(world.devin.spawned) == 1


async def test_cancel_refuses_a_waiting_write(world: World) -> None:
    turn = world.begin(lambda p: p.handlers.write_text_file("a.txt", "x"))
    await world.pending()
    await world.runtime.cancel()
    await turn
    assert not (world.ws / "a.txt").exists()


async def test_cancel_when_idle(world: World) -> None:
    await world.runtime.cancel()
    await world.turn()
    await world.runtime.cancel()
    assert world.devin.last.cancels == 0
    assert (await world.turn()).stop_reason == "end_turn"


async def test_cancel_while_starting_never_prompts(world: World) -> None:
    opening, go = asyncio.Event(), asyncio.Event()

    async def on_open() -> None:
        opening.set()
        await go.wait()

    world.devin.on_open = on_open
    turn = asyncio.create_task(world.runtime.run_turn(world.task()))
    await asyncio.wait_for(opening.wait(), 5)
    cancel = asyncio.create_task(world.runtime.cancel())
    await asyncio.sleep(0)
    go.set()
    assert (await turn).stop_reason == "cancelled"
    await cancel
    assert world.devin.last.prompts == []


async def test_ignored_cancel_kills_the_provider(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(runtime_module, "CANCEL_GRACE_S", 0.02)
    world.devin.honours_cancel = False
    world.agents.set_permission_mode("ana", "accept_edits")
    seen: list[object] = []
    prompted, cancelling = asyncio.Event(), asyncio.Event()

    async def action(provider: FakeProvider) -> None:
        prompted.set()
        await cancelling.wait()
        for attempt in (
            provider.handlers.write_text_file("late.txt", "x"),
            provider.permission("mcp__santobot__santo_list_agents"),
        ):
            try:
                seen.append(await attempt)
            except FsDenied as exc:
                seen.append(exc)
        await asyncio.Event().wait()

    turn = world.begin(action)
    await asyncio.wait_for(prompted.wait(), 5)
    cancel = asyncio.create_task(world.runtime.cancel())
    await asyncio.sleep(0)
    cancelling.set()
    await asyncio.wait_for(cancel, 5)
    await turn
    assert world.payloads("turn.finished")[0]["stop_reason"] == "cancelled"
    assert world.devin.last.closed
    assert isinstance(seen[0], FsDenied)
    assert seen[1] is REJECT
    assert not (world.ws / "late.txt").exists()


async def test_other_errors_fail_the_turn(world: World) -> None:
    async def action(provider: FakeProvider) -> None:
        raise ValueError("boom")

    with pytest.raises(ValueError, match="boom"):
        await world.during(action)
    assert world.kinds()[-1] == "turn.failed"
    assert (await world.during(lambda p: p.say("de novo"))) is None


async def test_no_turn_without_a_readable_org_policy(world: World) -> None:
    def broken() -> OrgPolicy:
        raise PolicyError("bad file")

    world.deps.org_policy = broken
    with pytest.raises(PolicyError):
        await world.turn()
    assert world.devin.spawned == []
    assert world.kinds() == ["turn.started", "policy.error", "turn.failed"]


async def test_org_policy_breaking_mid_turn_stops_it(world: World) -> None:
    world.agents.set_permission_mode("ana", "accept_edits")

    def broken() -> OrgPolicy:
        raise PolicyError("bad file")

    async def action(provider: FakeProvider) -> None:
        world.deps.org_policy = broken
        with pytest.raises(FsDenied):
            await provider.handlers.write_text_file("a.txt", "x")
        await asyncio.Event().wait()

    with pytest.raises(PolicyError):
        await world.during(action)
    assert not (world.ws / "a.txt").exists()
    assert world.devin.last.cancels == 1
    assert "policy.error" in world.kinds()
    assert world.kinds()[-1] == "turn.failed"
