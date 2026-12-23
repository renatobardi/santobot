"""The single door every SantoBot-side tool action goes through before it has an effect."""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Any, Protocol
from urllib.parse import urlsplit

from santobot.agents import AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.permissions.engine import AgentPolicy, Decision, Effect, decide
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import Action, Rule, RuleKind, RuleSyntaxError, parse_rule
from santobot.tools import ToolError

# These tools ask through the gate, about the very site or app, before doing anything.
_SELF_GATED = tuple(f"mcp__santobot__santo_{kind}_" for kind in ("browser", "screen", "app"))
# What the "Proatividade" switch of an agent turns off.
_PROACTIVE_TOOLS = frozenset({"mcp__santobot__santo_followup_create"})


@dataclass(frozen=True)
class BatchStep:
    """The step of a batch this task is running: what a person is asked says so."""

    label: str
    tool: str
    arguments: Mapping[str, Any]


batch_step: ContextVar[BatchStep | None] = ContextVar("santobot_batch_step", default=None)


def asks_by_itself(tool: str, decision: Decision) -> bool:
    """Whether to skip an ASK that no rule demands, as ``tool`` is about to ask something better."""
    by_rule = decision.rule is not None or decision.org
    return decision.effect is Effect.ASK and not by_rule and tool.startswith(_SELF_GATED)


class ToolGrants:
    """Tool calls already allowed when Devin asked, each good for one call in the same turn."""

    def __init__(self) -> None:
        self._grants: dict[str, Counter[str]] = {}

    def add(self, agent_id: str, tool: str) -> None:
        self._grants.setdefault(agent_id, Counter())[tool] += 1

    def take(self, agent_id: str, tool: str) -> bool:
        grants = self._grants.get(agent_id, Counter())
        if not grants[tool]:
            return False
        grants[tool] -= 1
        return True

    def forget(self, agent_id: str) -> None:
        self._grants.pop(agent_id, None)


class Gate(Protocol):
    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
        ask_always: bool = False,
    ) -> None:
        """Return once the action is allowed (by policy or by a human).

        Raises ``santobot.tools.ToolError`` when policy denies it or the human rejects it.
        Outside the pre-approved scope this blocks until a human answers in the approvals panel.
        With ``ask_always`` no mode or allow rule releases the action, only a human.
        """
        ...

    def denies(self, agent_id: str, action: Action) -> bool:
        """Whether policy refuses the action right now. Never asks anybody."""
        ...

    def allows(self, agent_id: str, action: Action) -> bool:
        """Whether policy lets the action through without asking. Never asks anybody."""
        ...

    def unattended(self, agent_id: str) -> bool:
        """Whether the agent is in full mode: what always asks a person then does not."""
        ...

    def asks_by_rule(self, agent_id: str, action: Action) -> bool:
        """Whether a rule of the agent or of the organisation says to ask about the action."""
        ...


def build_agent_policy(
    agents: AgentStore,
    agent_id: str,
    mode: PermissionMode,
    *,
    on_invalid_rule: Callable[[str], None] | None = None,
) -> AgentPolicy:
    """The agent's stored settings as the engine wants them, under its effective ``mode``."""
    rules: dict[str, list[Rule]] = {"allow": [], "ask": [], "deny": []}
    for stored in agents.rules(agent_id):
        try:
            rules[stored.effect].append(parse_rule(stored.rule))
        except RuleSyntaxError:
            if on_invalid_rule is not None:
                on_invalid_rule(stored.rule)
    agent = agents.get(agent_id)
    return AgentPolicy(
        mode=mode,
        workspace=agent.workspace,
        off=frozenset() if agent.proactive else _PROACTIVE_TOOLS,
        categories=_categories(agents.categories(agent_id), mode),
        allow=tuple(rules["allow"]),
        ask=tuple(rules["ask"]),
        deny=tuple(rules["deny"]),
        santobot_home=agents.home,
    )


def _categories(chosen: Iterable[str], mode: PermissionMode) -> frozenset[str]:
    # Smart: Devin has to ask us about every command (the engine guards the deny rules), so
    # what makes the mode smart is decided here: reading and building never need a human.
    smart = {"shell_read", "build_test"} if mode is PermissionMode.SMART else set()
    return frozenset(chosen) | smart


def _rule_text(action: Action) -> str:
    """The rule a human would write for this action. Only shown, never matched."""
    pattern = action.target
    if action.kind is RuleKind.BROWSER:
        with contextlib.suppress(ValueError):
            host = urlsplit(pattern if "://" in pattern else f"//{pattern}").hostname
            pattern = f"domain:{host}" if host else pattern
    return Rule(action.kind, pattern).text


class PolicyGate:
    """The gate used by SantoBot-side tools: policy first, then a human when it says "ask"."""

    def __init__(
        self,
        *,
        agents: AgentStore,
        approvals: ApprovalBroker,
        audit: Audit,
        org_policy: Callable[[], OrgPolicy],
        mode_of: Callable[[str], PermissionMode],
        grants: ToolGrants | None = None,
    ) -> None:
        self._agents = agents
        self._approvals = approvals
        self._audit = audit
        self._org_policy = org_policy
        self._mode_of = mode_of
        self._grants = grants or ToolGrants()

    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
        ask_always: bool = False,
    ) -> None:
        if step := batch_step.get():
            title = f"{step.label}: {title}"
            does = {"tool": step.tool, "arguments": step.arguments}
            detail = {**(detail or {}), "passo": does}
        decision = self._decide(agent_id, action)
        if ask_always and decision.effect is Effect.ALLOW:
            decision = Decision(Effect.ASK, "Este pedido sempre precisa da sua aprovação.")
        if decision.effect is Effect.ASK:
            approved = await self._approvals.request(
                agent_id,
                origin="tool",
                rule=_rule_text(action),
                title=title,
                # Last, so that the caller's detail cannot disguise the real target.
                detail={**(detail or {}), "target": action.target},
                reason=decision.reason,
                actions=[action],
                # No standing rule to offer for what rules do not release.
                covered_by=(
                    None if ask_always else lambda rule: self._allowed_with(agent_id, action, rule)
                ),
            )
            if not approved:
                raise ToolError("Ação não aprovada pelo usuário.")
            # The answer may have taken hours: a denial added meanwhile still wins.
            decision = self._decide(agent_id, action)
        self._settle(agent_id, action, title, decision)

    def denies(self, agent_id: str, action: Action) -> bool:
        try:
            return self._decide(agent_id, action).effect is Effect.DENY
        except ToolError:  # unreadable policy
            return True

    def allows(self, agent_id: str, action: Action) -> bool:
        try:
            return self._decide(agent_id, action).effect is Effect.ALLOW
        except ToolError:  # unreadable policy
            return False

    def asks_by_rule(self, agent_id: str, action: Action) -> bool:
        try:
            decision = self._decide(agent_id, action)
        except ToolError:  # unreadable policy: ask, which refuses
            return True
        return decision.effect is Effect.ASK and (decision.rule is not None or decision.org)

    def unattended(self, agent_id: str) -> bool:
        try:
            allows = self._org_policy().allows_full
        except Exception:  # unreadable policy
            return False
        return allows and self._mode_of(agent_id) is PermissionMode.FULL

    async def require_tool(
        self, agent_id: str, tool: str, *, title: str, detail: Mapping[str, Any]
    ) -> None:
        """``require`` for a call to an MCP ``tool``, unless Devin has already asked about it."""
        action = Action(RuleKind.MCP, tool)
        # A grant is for the one call Devin asked about: a step of a batch is not it.
        granted = batch_step.get() is None and self._grants.take(agent_id, tool)
        decision = self._decide(agent_id, action)
        if decision.effect is Effect.DENY:
            self._settle(agent_id, action, title, decision)
        elif decision.effect is Effect.ASK and not (granted or asks_by_itself(tool, decision)):
            await self.require(agent_id, action, title=title, detail=detail)

    def _settle(self, agent_id: str, action: Action, title: str, decision: Decision) -> None:
        effect = "denied" if decision.effect is Effect.DENY else "allowed"
        self._audit.record(
            f"gate.{effect}",
            agent_id=agent_id,
            payload={
                "kind": action.kind,
                "target": action.target,
                "title": title,
                "reason": decision.reason,
                "rule": decision.rule,
            },
        )
        if decision.effect is Effect.DENY:
            raise ToolError(decision.reason)

    def _allowed_with(self, agent_id: str, action: Action, rule: Rule) -> bool:
        try:
            return self._decide(agent_id, action, rule).effect is Effect.ALLOW
        except ToolError:  # unreadable policy
            return False

    def _decide(self, agent_id: str, action: Action, also_allowed: Rule | None = None) -> Decision:
        """The decision as things are, or as they would be with one more allow rule."""
        try:
            org = self._org_policy()
        except Exception as exc:
            self._audit.record("policy.error", agent_id=agent_id, payload={"error": str(exc)})
            raise ToolError("Política da organização ilegível: ação bloqueada.") from exc
        policy = build_agent_policy(self._agents, agent_id, self._mode_of(agent_id))
        if also_allowed is not None:
            policy = replace(policy, allow=(*policy.allow, also_allowed))
        return decide(action, policy, org)
