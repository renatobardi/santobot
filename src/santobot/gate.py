"""The single door every SantoBot-side tool action goes through before it has an effect."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping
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


class Gate(Protocol):
    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """Return once the action is allowed (by policy or by a human).

        Raises ``santobot.tools.ToolError`` when policy denies it or the human rejects it.
        Outside the pre-approved scope this blocks until a human answers in the approvals panel.
        """
        ...

    def denies(self, agent_id: str, action: Action) -> bool:
        """Whether policy refuses the action right now. Never asks anybody."""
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
    return AgentPolicy(
        mode=mode,
        workspace=agents.get(agent_id).workspace,
        categories=agents.categories(agent_id),
        allow=tuple(rules["allow"]),
        ask=tuple(rules["ask"]),
        deny=tuple(rules["deny"]),
        santobot_home=agents.home,
    )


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
    ) -> None:
        self._agents = agents
        self._approvals = approvals
        self._audit = audit
        self._org_policy = org_policy
        self._mode_of = mode_of

    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        decision = self._decide(agent_id, action)
        if decision.effect is Effect.ASK:
            approved = await self._approvals.request(
                agent_id,
                origin="tool",
                rule=_rule_text(action),
                title=title,
                # Last, so that the caller's detail cannot disguise the real target.
                detail={**(detail or {}), "target": action.target},
                reason=decision.reason,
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

    def refuse_denied(self, agent_id: str, action: Action, *, title: str) -> None:
        """Raise ``ToolError`` when policy denies the action. Never asks anybody."""
        decision = self._decide(agent_id, action)
        if decision.effect is Effect.DENY:
            self._settle(agent_id, action, title, decision)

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

    def _decide(self, agent_id: str, action: Action) -> Decision:
        try:
            org = self._org_policy()
        except Exception as exc:
            self._audit.record("policy.error", agent_id=agent_id, payload={"error": str(exc)})
            raise ToolError("Política da organização ilegível: ação bloqueada.") from exc
        return decide(
            action, build_agent_policy(self._agents, agent_id, self._mode_of(agent_id)), org
        )
