"""Composition root: builds every service once and owns the app's lifecycle.

The web layer and the CLI talk to ``Core``; nothing else constructs services.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from santobot.agents import Agent, AgentRule, AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.browser.tools import BrowserManager, register_browser_tools
from santobot.bus import EventBus
from santobot.computer.tools import ComputerController, register_computer_tools
from santobot.db import Database
from santobot.followups import register_followup_tools
from santobot.gate import PolicyGate, ToolGrants
from santobot.memory import MemoryStore
from santobot.memory_tools import register_memory_tools
from santobot.messaging import Messaging, register_messaging_tools
from santobot.notices import Notices
from santobot.paths import ensure_private_dir
from santobot.permissions.categories import CATEGORIES
from santobot.permissions.modes import (
    PermissionMode,
    acp_mode_id,
    resolve_mode,
    sandbox_available,
)
from santobot.permissions.policy import OrgPolicy, PolicyError, load_org_policy, policy_paths
from santobot.permissions.rules import parse_rule
from santobot.providers.acp import AcpProvider
from santobot.providers.base import McpServerSpec
from santobot.routines import RoutineStore, Scheduler, make_print_runner
from santobot.runtime import AgentRuntime, ProviderFactory, RuntimeDeps
from santobot.screen import ScreenAsks, delete_crops
from santobot.supervisor import Supervisor
from santobot.taskqueue import Task, TaskQueue
from santobot.timeutil import local_tz
from santobot.tools import BridgeTokens, JsonDict, ToolError, ToolRegistry

BRIDGE_SERVER_NAME = "santobot"


@dataclass
class Core:
    home: Path
    db: Database
    bus: EventBus
    audit: Audit
    agents: AgentStore
    memory: MemoryStore
    queue: TaskQueue
    approvals: ApprovalBroker
    tools: ToolRegistry
    bridge_tokens: BridgeTokens
    supervisor: Supervisor
    messaging: Messaging
    routines: RoutineStore
    scheduler: Scheduler
    browser: BrowserManager
    computer: ComputerController
    notices: Notices
    screen: ScreenAsks
    # Read on every call, so an admin's change applies without a restart. Raises
    # ``PolicyError`` for a broken file: callers must fail closed.
    org_policy: Callable[[], OrgPolicy]
    # The chosen mode as far as the org allows it, whether or not the agent is running.
    effective_mode_of: Callable[[str], PermissionMode]
    _scheduler_task: asyncio.Task[None] | None = None

    def set_notices(self, kinds: Collection[str]) -> None:
        self.notices.keep(kinds)
        self.audit.record("notices.changed", payload={"on": sorted(self.notices.enabled())})

    async def start(self) -> None:
        await self.supervisor.start()
        self.scheduler.start_up()
        self._scheduler_task = asyncio.create_task(self.scheduler.run_forever())

    async def stop(self) -> None:
        """Every step runs even if another fails; then the first error is raised."""
        errors: list[BaseException] = []
        for step in (
            self._stop_ticking,
            self.scheduler.stop,
            self.supervisor.stop,
            self.browser.close_all,
            self._close_db,
        ):
            try:
                await step()
            except BaseException as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    async def _stop_ticking(self) -> None:
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler_task
            self._scheduler_task = None

    async def _close_db(self) -> None:
        self.db.close()

    # --- agents -------------------------------------------------------------------------

    def create_agent(
        self,
        name: str,
        *,
        workspace: Path | None = None,
        model: str | None = None,
        permission_mode: str = PermissionMode.ASK,
    ) -> Agent:
        agent = self.agents.create(
            name,
            workspace=workspace,
            model=model,
            permission_mode=PermissionMode(permission_mode),
        )
        self.supervisor.add_agent(agent.id)
        self.audit.record(
            "agent.created",
            agent_id=agent.id,
            payload={"name": agent.name, "workspace": str(agent.workspace)},
        )
        return agent

    async def delete_agent(self, agent_id: str) -> None:
        self.agents.get(agent_id)
        if self.messaging.open_work_items_owned_by(agent_id):
            # Its work would vanish with it; ownership only moves by explicit delegation.
            raise ValueError(
                "o agente ainda é dono de tarefas abertas; delegue-as antes de excluir"
            )
        await self.browser.end_takeover(agent_id, "deleted")
        await self.supervisor.remove_agent(agent_id)
        await self.browser.close_agent(agent_id)
        self.computer.forget_agent(agent_id)
        self.screen.forget_agent(agent_id)
        self.bridge_tokens.revoke(agent_id)
        # Last, with no other await before the row goes: a due routine could start a new run.
        await self.scheduler.cancel_agent(agent_id)
        self.agents.delete(agent_id)
        delete_crops(self.agents.agent_dir(agent_id))  # pictures of the person's screen
        self.audit.record("agent.deleted", agent_id=agent_id)

    def send(
        self, agent_id: str, prompt: str, *, source: str = "user", image: str | None = None
    ) -> Task:
        """A request of the person's own; ``source`` says by which door it came."""
        return self.supervisor.enqueue(agent_id, prompt, source=source, image=image)

    # --- permissions: every change is validated here and audited ------------------------

    def set_mode(self, agent_id: str, mode: str) -> None:
        self.agents.set_permission_mode(agent_id, PermissionMode(mode))
        self.supervisor.mode_requested(agent_id, PermissionMode(mode))
        self._permissions_changed(agent_id, {"mode": mode})

    def set_proactive(self, agent_id: str, proactive: bool) -> None:
        self.agents.set_proactive(agent_id, proactive)
        self.audit.record(
            "agent.proactivity_changed", agent_id=agent_id, payload={"proactive": proactive}
        )

    async def set_browser_hidden(self, agent_id: str, hidden: bool) -> None:
        if not self.browser.control(agent_id).free:
            raise ValueError("devolva o navegador ao agente antes de mudar a opção")
        self.agents.set_browser_hidden(agent_id, hidden)
        self.audit.record("agent.browser_changed", agent_id=agent_id, payload={"hidden": hidden})
        await self.browser.restart(agent_id)

    def set_categories(self, agent_id: str, categories: Iterable[str]) -> None:
        chosen = sorted(set(categories))
        unknown = [key for key in chosen if key not in CATEGORIES]
        if unknown:
            raise ValueError(f"categoria desconhecida: {', '.join(unknown)}")
        lost = self.agents.categories(agent_id) - set(chosen)
        self.agents.set_categories(agent_id, chosen)
        if lost:
            self.supervisor.permissions_tightened(agent_id)
        self._permissions_changed(agent_id, {"categories": chosen})

    def add_rule(self, agent_id: str, effect: str, rule: str) -> AgentRule:
        return self._add_rule(agent_id, effect, rule)

    def _add_rule(
        self, agent_id: str, effect: str, rule: str, *, interrupts: bool = True
    ) -> AgentRule:
        # Stored canonical: a rule the engine cannot parse would be skipped, i.e. silently lost.
        canonical = parse_rule(rule).text
        before = self.agents.rules(agent_id)
        added = self.agents.add_rule(agent_id, effect, canonical)
        if effect != "allow" and added not in before:
            self.supervisor.permissions_tightened(agent_id)
        self._permissions_changed(
            agent_id, {"rule_added": canonical, "effect": effect}, interrupts=interrupts
        )
        return added

    def approve_always(self, approval_id: int, rule: str) -> AgentRule:
        """Approve a pending request and keep ``rule`` so that the like of it is not asked again.

        Raises ``ValueError`` when the rule would not have spared this very request: then nothing
        is approved and nothing is stored.
        """
        wanted = parse_rule(rule)
        approval = next((a for a in self.approvals.pending() if a.id == approval_id), None)
        if approval is None or not self.approvals.covers(approval_id, wanted):
            raise ValueError("rule does not cover the request")
        # An answer to what waits, so what waits goes on.
        added = self._add_rule(approval.agent_id, "allow", wanted.text, interrupts=False)
        self.audit.record(
            "approval.rule_created",
            agent_id=approval.agent_id,
            payload={"approval_id": approval_id, "rule_id": added.id, "rule": added.rule},
        )
        self.approvals.decide([approval_id], approve=True)
        return added

    def remove_rule(self, agent_id: str, rule_id: int) -> bool:
        allowing = [r.id for r in self.agents.rules(agent_id) if r.effect == "allow"]
        removed = self.agents.remove_rule(agent_id, rule_id)
        if removed and rule_id in allowing:
            self.supervisor.permissions_tightened(agent_id)
        if removed:
            self._permissions_changed(agent_id, {"rule_removed": rule_id})
        return removed

    def _permissions_changed(
        self, agent_id: str, payload: dict[str, object], *, interrupts: bool = True
    ) -> None:
        # Session-scoped approvals of sites and screen apps were granted under the old rules.
        self.browser.forget_agent(agent_id, interrupts=interrupts)
        self.computer.forget_agent(agent_id)
        self.audit.record("permissions.changed", agent_id=agent_id, payload=payload)


def build_core(
    home: Path,
    *,
    bridge_url: str,
    command: Sequence[str] = ("devin",),
    provider_factory: ProviderFactory | None = None,
    platform: str = sys.platform,
    env: Mapping[str, str] = os.environ,
) -> Core:
    """Wire the whole app on top of ``home``. ``bridge_url`` is where the web server listens."""
    ensure_private_dir(home)
    db = Database.open(home / "santobot.db")
    bus = EventBus()
    audit = Audit(db, ensure_private_dir(home / "audit"), bus)
    agents = AgentStore(db, home)
    queue = TaskQueue(db)
    approvals = ApprovalBroker(db, audit)
    bridge_tokens = BridgeTokens()
    grants = ToolGrants()

    def org_policy() -> OrgPolicy:
        return load_org_policy(policy_paths(platform=platform, env=env))

    def effective_mode_of(agent_id: str) -> PermissionMode:
        requested = PermissionMode(agents.get(agent_id).permission_mode)
        try:
            org = org_policy()
        except PolicyError:
            return PermissionMode.ASK
        return resolve_mode(
            requested,
            available_acp_modes=[acp_mode_id(requested)],  # only known once Devin runs
            org_allows_full=org.allows_full,
            sandbox_available=sandbox_available(platform),
        ).effective

    def bridge_for(agent_id: str) -> Sequence[McpServerSpec]:
        # A fresh token per provider start; the previous one stops working.
        return [
            McpServerSpec(
                name=BRIDGE_SERVER_NAME,
                command=sys.executable,
                # -P: the cwd is the workspace, whose files must not shadow our modules.
                args=("-P", "-m", "santobot.mcp_bridge"),
                env={
                    "SANTOBOT_BRIDGE_URL": bridge_url,
                    "SANTOBOT_BRIDGE_TOKEN": bridge_tokens.issue(agent_id),
                },
            )
        ]

    deps = RuntimeDeps(
        db=db,
        agents=agents,
        audit=audit,
        approvals=approvals,
        org_policy=org_policy,
        provider_factory=provider_factory
        or (lambda handlers, **options: AcpProvider(handlers, command=tuple(command), **options)),
        mcp_servers=bridge_for,
        revoke_bridge=bridge_tokens.revoke,
        platform=platform,
        grants=grants,
    )
    supervisor = Supervisor(
        agents=agents,
        queue=queue,
        approvals=approvals,
        audit=audit,
        runtime_factory=lambda agent_id: AgentRuntime(agent_id, deps),
    )
    gate = PolicyGate(
        agents=agents,
        approvals=approvals,
        audit=audit,
        org_policy=org_policy,
        mode_of=supervisor.effective_mode,
        grants=grants,
    )

    async def guard_tool(agent_id: str, name: str, arguments: JsonDict) -> None:
        # A window the person is using could be seen or driven through the screen tools.
        screen = name.startswith(("santo_screen_", "santo_window_", "santo_app_"))
        if screen and not browser.control(agent_id).free:
            raise ToolError("the person has the browser: the screen is not used meanwhile")
        # A process the agent left behind still holds its token between turns.
        if not queue.list(agent_id, statuses=("running",), limit=1):
            raise ToolError("Nenhum pedido em execução para este agente.")
        # Whatever the agent runs can use the token too, so Devin may not have asked us.
        await gate.require_tool(
            agent_id,
            f"mcp__{BRIDGE_SERVER_NAME}__{name}",
            title=name,
            detail={"arguments": arguments},
        )

    tools = ToolRegistry(guard=guard_tool, audit=audit)

    memory = MemoryStore(db)
    register_memory_tools(tools, memory)

    messaging = Messaging(
        db=db,
        agents=agents,
        audit=audit,
        enqueue=supervisor.enqueue,
        cancel_work_item=supervisor.cancel_work_item,
        effective_mode=effective_mode_of,
    )
    supervisor.on_task_claimed(messaging.may_run)
    supervisor.on_task_finished(messaging.handle_task_finished)
    register_messaging_tools(tools, messaging, agents)

    # The panel is where the human approves things: no agent may ever open it.
    panel_port = urlsplit(bridge_url).port
    assert panel_port is not None
    browser = BrowserManager(
        agents=agents,
        gate=gate,
        audit=audit,
        forbidden_ports=(panel_port,),
        turn=supervisor.turn,
    )
    register_browser_tools(tools, browser)
    supervisor.on_paused(browser.paused)
    computer = ComputerController(
        gate=gate,
        audit=audit,
        shots_dir=ensure_private_dir(home / "screenshots"),
        forbidden=lambda: [home, *(agent.workspace for agent in agents.list())],
        held=lambda agent_id: not browser.control(agent_id).free,
    )
    browser.screen_settled = computer.settle
    register_computer_tools(tools, computer)

    routines = RoutineStore(db, tz=local_tz(env))
    register_followup_tools(
        tools, routines=routines, agents=agents, messaging=messaging, audit=audit
    )
    scheduler = Scheduler(
        store=routines,
        agents=agents,
        audit=audit,
        enqueue=supervisor.enqueue,
        print_runner=make_print_runner(agents=agents, org_policy=org_policy, command=command),
        authorize_wake=messaging.authorize_routine_wake,
        check_wake=messaging.refuse_routine_wake,
    )
    supervisor.on_task_finished(scheduler.handle_task_finished)
    messaging.on_post(scheduler.handle_channel_post)

    return Core(
        home=home,
        db=db,
        bus=bus,
        audit=audit,
        agents=agents,
        memory=memory,
        queue=queue,
        approvals=approvals,
        tools=tools,
        bridge_tokens=bridge_tokens,
        supervisor=supervisor,
        messaging=messaging,
        routines=routines,
        scheduler=scheduler,
        browser=browser,
        computer=computer,
        notices=Notices(db, agents, queue),
        screen=ScreenAsks(),
        org_policy=org_policy,
        effective_mode_of=effective_mode_of,
    )
