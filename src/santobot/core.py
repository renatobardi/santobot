"""Composition root: builds every service once and owns the app's lifecycle.

The web layer and the CLI talk to ``Core``; nothing else constructs services.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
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
from santobot.gate import PolicyGate
from santobot.memory import MemoryStore
from santobot.memory_tools import register_memory_tools
from santobot.messaging import Messaging, register_messaging_tools
from santobot.paths import ensure_private_dir
from santobot.permissions.categories import CATEGORIES
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy, load_org_policy, policy_paths
from santobot.permissions.rules import Action, RuleKind, parse_rule
from santobot.providers.acp import AcpProvider
from santobot.providers.base import McpServerSpec
from santobot.routines import RoutineStore, Scheduler, make_print_runner
from santobot.runtime import AgentRuntime, ProviderFactory, RuntimeDeps
from santobot.supervisor import Supervisor
from santobot.taskqueue import Task, TaskQueue
from santobot.timeutil import local_tz
from santobot.tools import BridgeTokens, ToolError, ToolRegistry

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
    # Read on every call, so an admin's change applies without a restart. Raises
    # ``PolicyError`` for a broken file: callers must fail closed.
    org_policy: Callable[[], OrgPolicy]
    _scheduler_task: asyncio.Task[None] | None = None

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
        await self.supervisor.remove_agent(agent_id)
        await self.browser.close_agent(agent_id)
        self.computer.forget_agent(agent_id)
        self.bridge_tokens.revoke(agent_id)
        # Last, with no other await before the row goes: a due routine could start a new run.
        await self.scheduler.cancel_agent(agent_id)
        self.agents.delete(agent_id)
        self.audit.record("agent.deleted", agent_id=agent_id)

    def send(self, agent_id: str, prompt: str) -> Task:
        return self.supervisor.enqueue(agent_id, prompt, source="user")

    # --- permissions: every change is validated here and audited ------------------------

    def set_mode(self, agent_id: str, mode: str) -> None:
        self.agents.set_permission_mode(agent_id, PermissionMode(mode))
        self.supervisor.mode_requested(agent_id, PermissionMode(mode))
        self._permissions_changed(agent_id, {"mode": mode})

    def set_categories(self, agent_id: str, categories: Iterable[str]) -> None:
        chosen = sorted(set(categories))
        unknown = [key for key in chosen if key not in CATEGORIES]
        if unknown:
            raise ValueError(f"categoria desconhecida: {', '.join(unknown)}")
        self.agents.set_categories(agent_id, chosen)
        self._permissions_changed(agent_id, {"categories": chosen})

    def add_rule(self, agent_id: str, effect: str, rule: str) -> AgentRule:
        # Stored canonical: a rule the engine cannot parse would be skipped, i.e. silently lost.
        canonical = parse_rule(rule).text
        added = self.agents.add_rule(agent_id, effect, canonical)
        self._permissions_changed(agent_id, {"rule_added": canonical, "effect": effect})
        return added

    def remove_rule(self, agent_id: str, rule_id: int) -> bool:
        removed = self.agents.remove_rule(agent_id, rule_id)
        if removed:
            self._permissions_changed(agent_id, {"rule_removed": rule_id})
        return removed

    def _permissions_changed(self, agent_id: str, payload: dict[str, object]) -> None:
        # Session-scoped approvals of sites and screen apps were granted under the old rules.
        self.browser.forget_agent(agent_id)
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

    def org_policy() -> OrgPolicy:
        return load_org_policy(policy_paths(platform=platform, env=env))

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
    )

    def guard_tool(agent_id: str, name: str) -> None:
        # A process the agent left behind still holds its token between turns.
        if not queue.list(agent_id, statuses=("running",), limit=1):
            raise ToolError("Nenhuma tarefa em execução para este agente.")
        # Devin may not have asked us: in full mode it runs tools by itself.
        action = Action(RuleKind.MCP, f"mcp__{BRIDGE_SERVER_NAME}__{name}")
        gate.refuse_denied(agent_id, action, title=name)

    tools = ToolRegistry(guard=guard_tool)

    memory = MemoryStore(db)
    register_memory_tools(tools, memory)

    messaging = Messaging(
        db=db,
        agents=agents,
        audit=audit,
        enqueue=supervisor.enqueue,
        cancel_work_item=supervisor.cancel_work_item,
    )
    supervisor.on_task_claimed(messaging.may_run)
    supervisor.on_task_finished(messaging.handle_task_finished)
    register_messaging_tools(tools, messaging, agents)

    # The panel is where the human approves things: no agent may ever open it.
    panel_port = urlsplit(bridge_url).port
    assert panel_port is not None
    browser = BrowserManager(agents=agents, gate=gate, forbidden_ports=(panel_port,))
    register_browser_tools(tools, browser)
    computer = ComputerController(gate=gate, shots_dir=ensure_private_dir(home / "screenshots"))
    register_computer_tools(tools, computer)

    routines = RoutineStore(db, tz=local_tz(env))
    scheduler = Scheduler(
        store=routines,
        agents=agents,
        audit=audit,
        enqueue=supervisor.enqueue,
        print_runner=make_print_runner(agents=agents, org_policy=org_policy, command=command),
    )
    supervisor.on_task_finished(scheduler.handle_task_finished)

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
        org_policy=org_policy,
    )
