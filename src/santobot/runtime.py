"""One agent's live connection to its provider, and everything the provider asks back.

The provider is started lazily by ``run_turn`` and restarted when it died or when the settings it
was started with changed. Whatever goes wrong while judging an action is a refusal.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import logging
import os
import re
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from itertools import takewhile
from pathlib import Path
from typing import Any

from santobot.agents import Agent, AgentStore
from santobot.approvals import ApprovalBroker
from santobot.audit import Audit
from santobot.db import Database
from santobot.gate import ToolGrants, asks_by_itself, build_agent_policy
from santobot.permissions.engine import AgentPolicy, Decision, Effect, decide
from santobot.permissions.modes import (
    PermissionMode,
    acp_mode_id,
    needs_sandbox,
    resolve_mode,
    sandbox_available,
)
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import (
    Action,
    Rule,
    RuleKind,
    RuleSyntaxError,
    parse_rule,
    rule_blocks,
)
from santobot.providers.base import (
    AgentProvider,
    FsDenied,
    McpServerSpec,
    PermissionDecision,
    PermissionRequest,
    ProviderCrashed,
    ProviderError,
    ProviderEvent,
    SessionInfo,
    TurnResult,
)
from santobot.redact import redact
from santobot.screen import ScreenError, read_crop
from santobot.taskqueue import Task
from santobot.timeutil import now_iso

CANCEL_GRACE_S = 10.0  # for the agent to obey a cancel before its process is killed

_DEVIN_KINDS = (RuleKind.READ, RuleKind.WRITE, RuleKind.EXEC, RuleKind.FETCH, RuleKind.MCP)
_SEVERITY = {Effect.ALLOW: 0, Effect.ASK: 1, Effect.DENY: 2}
# What each mode lets an agent do without asking, from the least to the most.
_POWER = (
    PermissionMode.ASK,
    PermissionMode.ACCEPT_EDITS,
    PermissionMode.SMART,
    PermissionMode.FULL_SANDBOX,
    PermissionMode.FULL,
)
# In these modes Devin runs things by itself: it only brings us what its config says to ask.
_UNATTENDED = (PermissionMode.SMART, PermissionMode.FULL_SANDBOX, PermissionMode.FULL)
_EVERY_COMMAND = Rule(RuleKind.EXEC, "*")
_LIVE_WINDOW = 4000  # characters of a streamed text that are looked at again for secrets
_FS_TITLES = {RuleKind.READ: "Ler arquivo", RuleKind.WRITE: "Gravar arquivo"}

# Called as factory(handlers, config_path=Path, sandbox=bool, model=str | None).
ProviderFactory = Callable[..., AgentProvider]

_log = logging.getLogger(__name__)

NO_IMAGES = (
    "O modelo em uso, ou o agente, não recebe imagens: o recorte da tela não foi enviado. "
    "Troque o modelo do agente para perguntar sobre a tela."
)


@dataclass
class RuntimeDeps:
    db: Database
    agents: AgentStore
    audit: Audit
    approvals: ApprovalBroker
    org_policy: Callable[[], OrgPolicy]
    provider_factory: ProviderFactory
    mcp_servers: Callable[[str], Sequence[McpServerSpec]]
    revoke_bridge: Callable[[str], None] = lambda agent_id: None  # undoes ``mcp_servers``
    platform: str = sys.platform
    grants: ToolGrants = field(default_factory=ToolGrants)  # shared with the gate


def _strings(*values: object) -> list[str]:
    """The distinct non-empty strings among ``values``."""
    return list(dict.fromkeys(v for v in values if isinstance(v, str) and v))


def _devin_config(agent: AgentPolicy, org: OrgPolicy, requested: PermissionMode) -> str:
    def texts(*rules: Rule) -> list[str]:
        return _strings(*(rule.text for rule in rules if rule.kind in _DEVIN_KINDS))

    # Nothing is allowed here, so that Devin brings every action that is not read-only to us.
    # In the full and smart modes it only does so for its own "ask" rules: without them ours
    # would never be consulted. The denials are defence in depth. Devin does not see through
    # wrappers, globs and the like as our engine does, so there it must bring us every command.
    every_command = [_EVERY_COMMAND] if requested in _UNATTENDED else []
    # To Devin a web search is read-only, so it would not ask in any mode, yet the words searched
    # for leave the machine. Not one of our rules: the tool can only be named as a whole.
    released = requested is PermissionMode.FULL and org.allows_full
    web_search = [] if released else ["web_search"]
    permissions = {
        "allow": [],
        "ask": [*texts(*org.ask, *agent.ask, *every_command), *web_search],
        "deny": texts(*org.deny, *agent.deny),
    }
    return json.dumps({"version": 1, "permissions": permissions}, indent=2)


def _asked_because_of_us(reported: Rule, commands: Sequence[str]) -> bool:
    """Whether ``_EVERY_COMMAND`` explains why Devin asks, in a mode where it need not.

    Devin reports the program, sometimes with its first argument (``Exec(touch)``,
    ``Exec(echo hi)``), not the rule of the config that made it ask. A rule about something
    else has another origin, such as the organisation.
    """
    return (
        reported.kind is RuleKind.EXEC
        and bool(commands)
        and all(rule_blocks(reported, Action(RuleKind.EXEC, command)) for command in commands)
    )


def _is_swapped(requested: str | None, used: str) -> bool:
    """Whether Devin, which says nothing about it, took another model than the one asked for.

    A family or an alias may stand for one of its models: "sonnet" is no swap.
    """
    wanted = re.sub(r"[^a-z0-9]+", "-", (requested or "").lower()).strip("-")
    return wanted not in used.lower()


def _write_private(path: Path, text: str) -> None:
    path.unlink(missing_ok=True)  # a new file: neither old permissions nor a link survive
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as file:
        file.write(text)


class _LiveText:
    """Redacts a text that arrives in pieces, any of which may cut a secret in two."""

    def __init__(self) -> None:
        self._text = ""  # as received, without what can no longer change
        self._shown = ""  # what was released of it
        self._limit = _LIVE_WINDOW

    def add(self, text: str) -> str:
        """What can be shown now: only whole words, the last one may be half a secret."""
        self._text += text
        if not any(char.isspace() for char in text):
            return ""
        clean = redact(self._text)
        end = len(clean)
        while end and not clean[end - 1].isspace():
            end -= 1
        released = self._release(clean[:end])
        self._forget(clean)
        return released

    def flush(self) -> str:
        """The rest, once nothing directly follows."""
        return self._release(redact(self._text))

    def _release(self, clean: str) -> str:
        if self._shown.startswith(clean):
            return ""
        # They only differ when what came later turned something harmless into a secret.
        same = takewhile(lambda pair: pair[0] == pair[1], zip(self._shown, clean, strict=False))
        common = sum(1 for _ in same)
        self._shown = clean
        return clean[common:]

    def _forget(self, clean: str) -> None:
        """Drop the oldest text, so that a long message is not redacted all over every time."""
        if len(self._text) <= self._limit:
            return
        middle = len(self._text) // 2
        cut = max(self._text.rfind("\n", 0, middle), self._text.rfind(" ", 0, middle)) + 1
        head = redact(self._text[:cut])
        # Not in the middle of a secret, such as a private key.
        if head + redact(self._text[cut:]) == clean and self._shown.startswith(head):
            self._text, self._shown = self._text[cut:], self._shown[len(head) :]
            self._limit = _LIVE_WINDOW
        else:
            self._limit = 2 * len(self._text)


class AgentRuntime:
    """Implements ``providers.base.ClientHandlers`` for its own provider."""

    def __init__(self, agent_id: str, deps: RuntimeDeps) -> None:
        self._id = agent_id
        self._deps = deps
        self._provider: AgentProvider | None = None
        self._setup: tuple[object, ...] | None = None  # what the provider was started with
        self._session_id: str | None = None
        self._sees_images: bool | None = None  # of the open session, when known
        self._effective: PermissionMode | None = None
        self._acp_mode: str | None = None  # the one we left Devin in
        self._invalid_rules: set[str] = set()
        # The turn in flight.
        self._task: Task | None = None
        self._calls: dict[str, dict[str, Any]] = {}  # tool_call events by id
        self._live = {"message": _LiveText(), "thought": _LiveText()}
        self._turn_over = asyncio.Event()
        self._cancelling = False
        self._turns = 0  # a requeued task keeps its id: each attempt at it is a turn of its own
        self._policy_error: Exception | None = None
        self._interrupting: asyncio.Task[None] | None = None

    @property
    def effective_mode(self) -> PermissionMode | None:
        """``None`` while no session is open."""
        return self._effective

    @property
    def turn(self) -> int | None:
        """The number of the turn under way, unless it is being cancelled."""
        return None if self._task is None or self._cancelling else self._turns

    @property
    def sees_no_images(self) -> bool:
        """Whether the open session, of the model the agent has now, says it takes no picture."""
        return (
            self._sees_images is False
            and self._provider is not None
            and self._provider.alive
            and self._setup is not None
            and self._setup[1] == self._deps.agents.get(self._id).model
        )

    # --- turns ---------------------------------------------------------------------------

    async def run_turn(self, task: Task) -> TurnResult:
        self._task = task
        self._turns += 1
        self._turn_over = asyncio.Event()
        self._cancelling, self._policy_error = False, None
        self._live = {kind: _LiveText() for kind in self._live}
        try:
            try:
                result = await self._attempt(task)
            finally:
                self._flush_live()
            if self._cancelling:
                result = replace(result, stop_reason="cancelled")
            if result.text:
                self._record("agent.message", {"text": result.text})
            self._record(
                "turn.finished", {"stop_reason": result.stop_reason, "usage": result.usage}
            )
            return result
        finally:
            self._task = None
            self._calls.clear()
            self._turn_over.set()
            # Whatever still waits belongs to this turn: approving it later must do nothing.
            self._deps.approvals.expire_for_agent(self._id)
            self._deps.grants.forget(self._id)

    async def _attempt(self, task: Task) -> TurnResult:
        cancelled = TurnResult("cancelled", "", {})
        try:
            started: dict[str, Any] = {"source": task.source, "prompt": task.prompt}
            if task.image is not None:
                started["image"] = task.image
            self._record("turn.started", started)
            provider = await self._ensure_started()
            if self._cancelling:
                return cancelled
            if self._policy_error is None:
                result = await provider.prompt(task.prompt, self._pictures(task.image))
            if self._policy_error is not None:
                raise self._policy_error
            return result
        except Exception as exc:
            if isinstance(exc, ProviderCrashed):
                self._record("provider.crashed", {"error": str(exc)})
                await self.stop()
                if self._cancelling:  # possibly killed by us
                    return cancelled
                if self._policy_error is None:
                    raise
            elif self._cancelling:
                return cancelled
            error = self._policy_error or exc
            self._record("turn.failed", {"error": str(error) or type(error).__name__})
            if error is exc:
                raise
            raise error from exc

    def _pictures(self, image: str | None) -> list[bytes]:
        if image is None:
            return []
        if self._sees_images is False:
            raise ScreenError(NO_IMAGES)
        return [read_crop(self._deps.agents.agent_dir(self._id), image)]

    async def cancel(self) -> None:
        """Stop the turn in flight and return once it is over. No-op when idle."""
        if self._task is None:
            return
        self._cancelling = True
        await self._interrupt(self._turn_over)

    def mode_requested(self, mode: PermissionMode) -> None:
        """The user chose ``mode``: a session that may do more than that loses it at once."""
        before = self._effective
        if before is None or _POWER.index(mode) >= _POWER.index(before):
            return
        turn_cancelled = self._task is not None
        self._record("mode.lowered", {"from": before, "to": mode, "turn_cancelled": turn_cancelled})
        self._distrust_session()

    def permissions_tightened(self) -> None:
        """A rule or category changed for less: Devin may not ask about what it affects."""
        mode = self._effective
        if mode not in _UNATTENDED:
            return
        turn_cancelled = self._task is not None
        self._record("permissions.tightened", {"mode": mode, "turn_cancelled": turn_cancelled})
        self._distrust_session()

    def _distrust_session(self) -> None:
        """Devin may do more than it should: stop the turn and use a new process next."""
        self._effective = PermissionMode.ASK
        self._setup = self._acp_mode = None
        if self._task is not None:
            self._cancelling = True
            self._interrupt_soon()

    def _interrupt_soon(self) -> None:
        if self._interrupting is None:
            self._interrupting = asyncio.create_task(self._interrupt(self._turn_over))
            self._interrupting.add_done_callback(self._interrupted)

    async def _interrupt(self, turn_over: asyncio.Event) -> None:
        if turn_over.is_set():  # by now another turn may be running
            return
        self._deps.approvals.expire_for_agent(self._id)
        self._deps.grants.forget(self._id)
        try:
            async with asyncio.timeout(CANCEL_GRACE_S):
                if self._provider is not None:
                    await self._provider.cancel()
                await turn_over.wait()
        except (TimeoutError, ProviderError):
            if self._provider is not None:
                await self._provider.close()  # fails the prompt
            await turn_over.wait()

    async def stop(self) -> None:
        provider, self._provider = self._provider, None
        self._setup = self._session_id = self._effective = self._acp_mode = None
        self._deps.revoke_bridge(self._id)
        if provider is not None:
            await provider.close()

    # --- start-up ------------------------------------------------------------------------

    def _wanted(self) -> tuple[Agent, OrgPolicy, str, tuple[object, ...]]:
        agent = self._deps.agents.get(self._id)
        org = self._org_policy()
        config = _devin_config(self._agent_policy(), org, PermissionMode(agent.permission_mode))
        # All of it only applies at spawn or when the mode is resolved.
        return agent, org, config, (agent.permission_mode, agent.model, org.allows_full, config)

    async def _ensure_started(self) -> AgentProvider:
        agent, org, config, setup = self._wanted()
        if self._provider is not None and self._provider.alive and setup == self._setup:
            return self._provider
        await self.stop()
        sandbox = (
            needs_sandbox(PermissionMode(agent.permission_mode))
            and org.allows_full
            and sandbox_available(self._deps.platform)
        )
        try:
            provider = await self._start(agent, org, config, sandbox)
        except BaseException:
            await self.stop()
            raise
        self._setup = setup
        if self._wanted()[-1] != setup:  # changed while Devin started
            return await self._ensure_started()
        return provider

    async def _start(
        self, agent: Agent, org: OrgPolicy, config: str, sandbox: bool
    ) -> AgentProvider:
        config_path = self._deps.agents.agent_dir(self._id) / "devin-config.json"
        _write_private(config_path, config)
        provider = self._deps.provider_factory(
            self, config_path=config_path, sandbox=sandbox, model=agent.model
        )
        self._provider = provider
        await provider.start()
        session = await self._open_session(provider, agent)
        self._sees_images = session.sees_images
        if session.model is not None:
            self._record(
                "model.applied",
                {
                    "requested": agent.model,
                    "used": session.model,
                    "sees_images": session.sees_images,
                    "swapped": _is_swapped(agent.model, session.model),
                },
            )
        resolution = resolve_mode(
            PermissionMode(agent.permission_mode),
            available_acp_modes=session.available_modes,
            org_allows_full=org.allows_full,
            sandbox_available=sandbox,
        )
        if sandbox and not needs_sandbox(resolution.effective):
            # A sandboxed Devin writes files by itself, so asking first would be a fiction.
            await self.stop()
            return await self._start(agent, org, config, sandbox=False)
        mode_id = acp_mode_id(resolution.effective)
        if mode_id != session.current_mode:
            await provider.set_mode(mode_id)
        self._acp_mode = mode_id
        self._effective = resolution.effective
        self._record(
            "mode.applied",
            {
                "requested": resolution.requested,
                "effective": resolution.effective,
                "reason": resolution.reason,
            },
        )
        return provider

    async def _open_session(self, provider: AgentProvider, agent: Agent) -> SessionInfo:
        db = self._deps.db
        row = db.query_opt(
            "SELECT id, provider_session_id FROM sessions "
            "WHERE agent_id = ? AND status = 'active' ORDER BY id DESC LIMIT 1",
            (self._id,),
        )
        previous = None if row is None else row["provider_session_id"]
        try:
            session = await provider.open_session(
                cwd=agent.workspace,
                mcp_servers=self._deps.mcp_servers(self._id),
                resume_session_id=previous,
            )
        except ProviderCrashed:
            # If loading it is what kills the agent, trying again would never end.
            if row is not None and not self._cancelling:
                db.execute("UPDATE sessions SET status = 'closed' WHERE id = ?", (row["id"],))
            raise
        self._session_id = session.session_id
        now = now_iso()
        if session.resumed and row is not None:
            db.execute("UPDATE sessions SET last_used_at = ? WHERE id = ?", (now, row["id"]))
            self._record("session.resumed", {})
            return session
        with db.transaction():
            db.execute(
                "UPDATE sessions SET status = 'closed' WHERE agent_id = ? AND status = 'active'",
                (self._id,),
            )
            db.execute(
                "INSERT INTO sessions"
                "(agent_id, provider, provider_session_id, created_at, last_used_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (self._id, provider.name, session.session_id, now, now),
            )
        self._record(
            "session.started",
            {"resume_attempted": previous is not None, "previous_session": previous},
        )
        return session

    # --- policy --------------------------------------------------------------------------

    def _org_policy(self) -> OrgPolicy:
        try:
            return self._deps.org_policy()
        except Exception as exc:
            self._policy_error = exc
            self._record("policy.error", {"error": str(exc)})
            raise

    def _agent_policy(self) -> AgentPolicy:
        return build_agent_policy(
            self._deps.agents,
            self._id,
            self._effective or PermissionMode.ASK,
            on_invalid_rule=self._invalid_rule,
        )

    def _invalid_rule(self, rule: str) -> None:
        if rule not in self._invalid_rules:
            self._invalid_rules.add(rule)
            self._record("policy.invalid_rule", {"rule": rule})

    def _judge(
        self,
        actions: Sequence[Action],
        *,
        recognised: bool,
        asked_by_provider: bool,
        supposing: tuple[Rule, OrgPolicy] | None = None,
    ) -> Decision:
        """The strictest decision over all of ``actions``.

        ``supposing`` asks what it would be with one more allow rule, under the given policy of
        the organisation: a question from the UI, which must not disturb the running turn.
        """
        agent = self._agent_policy()
        if supposing is None:
            org = self._org_policy()
        else:
            org = supposing[1]
            agent = replace(agent, allow=(*agent.allow, supposing[0]))
        decisions = [decide(a, agent, org, asked_by_provider=asked_by_provider) for a in actions]
        worst = max(decisions, key=lambda d: (_SEVERITY[d.effect], d.org), default=None)
        if worst is not None and (recognised or worst.effect is Effect.DENY):
            return worst
        return Decision(Effect.ASK, "Pedido não reconhecido.")

    async def _permit(
        self,
        actions: Sequence[Action],
        *,
        rule: str,
        title: str,
        detail: Mapping[str, Any],
        recognised: bool = True,
        asked_by_provider: bool = False,
        tool: str = "",
    ) -> Decision:
        """ALLOW or DENY, asking the human when needed."""

        def judge(supposing: tuple[Rule, OrgPolicy] | None = None) -> Decision:
            decision = self._judge(
                actions,
                recognised=recognised,
                asked_by_provider=asked_by_provider,
                supposing=supposing,
            )
            if asks_by_itself(tool, decision):
                return Decision(Effect.ALLOW, "A própria ferramenta pede aprovação.")
            return decision

        def covered_by(rule: Rule) -> bool:
            try:
                org = self._deps.org_policy()
            except Exception:  # unreadable policy: nothing is released
                return False
            return judge((rule, org)).effect is Effect.ALLOW

        task = self._task
        try:
            decision = judge()
            if self._cancelling:
                return Decision(Effect.DENY, "O pedido foi cancelado.")
            if decision.effect is not Effect.ASK:
                return decision
            if task is None:
                return Decision(Effect.DENY, "Nenhum pedido em execução para aprovar isto.")
            approved = await self._deps.approvals.request(
                self._id,
                origin="acp",
                rule=rule,
                title=title,
                detail={**detail, "org": decision.org, "policy_rule": decision.rule},
                reason=decision.reason,
                task_id=task.id,
                actions=actions,
                covered_by=covered_by,
            )
            if not approved or self._cancelling or self._task is not task:
                return Decision(Effect.DENY, "Não aprovado pelo usuário.")
            # The answer may have taken hours: a denial added meanwhile still wins.
            decision = judge()
            if decision.effect is Effect.DENY:
                return decision
            return Decision(Effect.ALLOW, "Aprovado pelo usuário.")
        except Exception as exc:
            _log.warning("could not judge an action of %s: %s", self._id, type(exc).__name__)
            if self._policy_error is not None and task is not None:
                self._interrupt_soon()
            return Decision(Effect.DENY, "Falha ao avaliar as permissões: ação bloqueada.")

    def _interrupted(self, task: asyncio.Task[None]) -> None:
        self._interrupting = None
        if not task.cancelled() and task.exception() is not None:
            _log.error("could not interrupt %s", self._id, exc_info=task.exception())

    # --- what the provider asks ----------------------------------------------------------

    async def on_event(self, event: ProviderEvent) -> None:
        # Called from the provider's read loop: never await a provider request here.
        if event.replay:
            return
        data = event.data
        if event.kind in self._live:
            self._flush_live(but=event.kind)
            self._publish_live(event.kind, self._live[event.kind].add(data["text"]))
        elif event.kind == "tool_call":
            self._flush_live()
            self._calls[data["tool_call_id"]] = data
            self._record("tool.call", data)
        elif event.kind == "tool_update":
            if data["status"] in ("completed", "failed"):
                self._record("tool.result", data)
            else:
                self._publish("stream.tool", data)
        elif event.kind == "mode":
            self._record("mode.changed", data)
            if self._acp_mode is not None and data["mode_id"] != self._acp_mode:
                self._record("mode.unexpected", {"expected": self._acp_mode, **data})
                self._distrust_session()

    async def on_permission(self, request: PermissionRequest) -> PermissionDecision:
        # The real request carries little more than an id: the tool call has the rest.
        call = self._calls.get(request.tool_call_id, {})
        inputs = (request.raw_input, call.get("raw_input") or {})
        commands = _strings(
            request.command, call.get("command"), *(i.get("command") for i in inputs)
        )
        paths = _strings(
            *(i.get("file_path") for i in inputs), *request.paths, *call.get("paths", ())
        )
        urls = _strings(*(i.get("url") for i in inputs))
        targets = {
            RuleKind.EXEC: commands,
            RuleKind.READ: paths,
            RuleKind.WRITE: paths,
            RuleKind.FETCH: urls,
        }
        kind: RuleKind | None = None
        tool = ""
        ours = False
        with contextlib.suppress(RuleSyntaxError):
            rule = parse_rule(request.rule)
            kind = rule.kind
            ours = _asked_because_of_us(rule, commands)
            # A wildcard is not the name of a tool: it would slip past a denial of one of them.
            if kind is RuleKind.MCP and rule.pattern.startswith("mcp__"):
                tool = "" if set(rule.pattern) & set("*?[") else rule.pattern
                targets[kind] = _strings(tool)
        recognised = kind is not None and bool(targets.get(kind))
        # A command always counts, whatever the rule says; when in doubt everything does.
        judged = {kind, RuleKind.EXEC} if recognised else set(targets)
        actions = [Action(k, t) for k, found in targets.items() if k in judged for t in found]

        title = request.title or call.get("title") or (commands or [request.rule])[0]
        detail = {
            "tool": call.get("title"),
            "tool_kind": request.tool_kind or call.get("tool_kind"),
            "command": commands[0] if commands else None,
            "path": paths[0] if paths else None,
            "paths": paths,
            "url": urls[0] if urls else None,
            "actions": [f"{a.kind}({a.target})" for a in actions],
        }
        decision = await self._permit(
            actions,
            rule=request.rule or "desconhecida",
            title=title or "Pedido do Devin",
            detail=detail,
            recognised=recognised,
            asked_by_provider=not ours,
            tool=tool if len(actions) == 1 else "",
        )
        allowed = decision.effect is Effect.ALLOW
        if allowed and tool and self._task is not None:
            self._deps.grants.add(self._id, tool)
        self._record(
            "permission.allowed" if allowed else "permission.denied",
            {
                **detail,
                "rule": request.rule,
                "reason": decision.reason,
                "policy_rule": decision.rule,
            },
        )
        return PermissionDecision.ALLOW if allowed else PermissionDecision.REJECT

    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str:
        real = await self._permitted_path(RuleKind.READ, path)
        try:
            if not real.is_file():  # reading a FIFO or a device could block for ever
                raise FsDenied("file not found")
            text = real.read_bytes().decode("utf-8", "replace")
        except OSError as exc:
            raise FsDenied(f"cannot read the file: {exc.strerror}") from exc
        if line is None and limit is None:
            return text
        lines = io.StringIO(text, newline="\n").readlines()
        start = max((line or 1) - 1, 0)
        return "".join(lines[start:] if limit is None else lines[start : start + max(limit, 0)])

    async def write_text_file(self, path: str, content: str) -> None:
        data = content.encode("utf-8")
        real = await self._permitted_path(
            RuleKind.WRITE, path, shown={"content": content}, logged={"bytes": len(data)}
        )
        try:
            if real.exists() and not real.is_file():
                raise FsDenied("not a regular file")
            real.parent.mkdir(parents=True, exist_ok=True)
            real.write_bytes(data)
        except OSError as exc:
            raise FsDenied(f"cannot write the file: {exc.strerror}") from exc

    async def _permitted_path(
        self,
        kind: RuleKind,
        path: str,
        *,
        shown: Mapping[str, Any] | None = None,
        logged: Mapping[str, Any] | None = None,
    ) -> Path:
        """The real location of ``path``, once it may be used; raises ``FsDenied`` otherwise."""
        real = self._resolve(path)
        # The name as given can hit a denial that the real one does not; the real one is
        # what gets opened.
        targets = _strings(path, str(real))
        decision = await self._permit(
            [Action(kind, target) for target in targets],
            rule=Rule(kind, str(real)).text,
            title=f"{_FS_TITLES[kind]}: {real}",
            detail={"path": str(real), "requested": path, **(shown or {})},
        )
        # A folder may have been swapped for a link while the human was thinking.
        moved = self._resolve(str(real)) != real
        allowed = decision.effect is Effect.ALLOW and not moved
        self._record(
            f"fs.{kind.lower()}", {"path": str(real), "allowed": allowed, **(logged or {})}
        )
        if not allowed:
            raise FsDenied("the path changed while waiting" if moved else decision.reason)
        return real

    def _resolve(self, path: str) -> Path:
        # Absolute paths ignore the workspace they are joined to.
        workspace = self._deps.agents.get(self._id).workspace
        if "\x00" in path:  # Windows resolves it without complaint
            raise FsDenied("invalid path")
        try:
            return (workspace / os.path.expanduser(path)).resolve()
        except (OSError, RuntimeError, ValueError) as exc:
            raise FsDenied("invalid path") from exc

    # --- audit ---------------------------------------------------------------------------

    def _record(self, kind: str, payload: Mapping[str, Any]) -> None:
        self._deps.audit.record(
            kind,
            agent_id=self._id,
            session_id=self._session_id,
            task_id=self._task.id if self._task else None,
            payload=payload,
        )

    def _flush_live(self, *, but: str | None = None) -> None:
        """Show what was held back, before something else is shown after it."""
        for kind, text in self._live.items():
            if kind != but:
                self._publish_live(kind, text.flush())

    def _publish_live(self, kind: str, text: str) -> None:
        if text:
            self._publish(f"stream.{kind}", {"text": text})

    def _publish(self, kind: str, payload: Mapping[str, Any]) -> None:
        self._deps.audit.publish_transient(
            kind,
            agent_id=self._id,
            task_id=self._task.id if self._task else None,
            payload=payload,
        )
