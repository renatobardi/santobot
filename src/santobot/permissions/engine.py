"""The single place that decides whether an agent's action runs, asks or is refused."""

from __future__ import annotations

import glob
import os
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from santobot.permissions.categories import CATEGORIES, category_allows
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import (
    Action,
    Rule,
    RuleKind,
    resolve_in_workspace,
    rule_blocks,
    rule_matches,
)
from santobot.permissions.shell import split_commands

_FULL_MODES = (PermissionMode.FULL, PermissionMode.FULL_SANDBOX)
_EDIT_MODES = (PermissionMode.ACCEPT_EDITS, PermissionMode.SMART)
# Writing here can turn an edit into code execution or more permissions.
_PROTECTED_DIRS = frozenset({".git", ".devin"})
# After one of these, what a later command reaches can no longer be checked in advance.
_PATH_REDIRECTORS = frozenset({"cd", "pushd", "popd", "ln", "cp", "mv", "export"})
_CONTENT_READERS = frozenset({"cat", "head", "tail", "wc", "grep", "rg"})


class Effect(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    DENY = "deny"


@dataclass(frozen=True)
class Decision:
    effect: Effect
    reason: str
    rule: str | None = None
    org: bool = False


@dataclass(frozen=True)
class AgentPolicy:
    mode: PermissionMode
    workspace: Path
    categories: frozenset[str] = frozenset()
    allow: tuple[Rule, ...] = ()
    ask: tuple[Rule, ...] = ()
    deny: tuple[Rule, ...] = ()


@dataclass(frozen=True)
class TableRow:
    label: str
    effect: Effect
    source: str


def _shell_arguments(line: str, workspace: Path) -> set[str]:
    """Words of a command line that could name a file, readable or not."""
    words = set(re.split(r"[\s;&|<>()`]+", re.sub(r"['\"\\]", "", line)))
    for part in split_commands(line) or []:
        words.update(shlex.split(part))
    words |= {piece for word in words for piece in re.split(r"[=:]", word)}
    words |= {os.path.expandvars(word) for word in words}
    for word in [w for w in words if glob.has_magic(w)]:
        words.update(glob.glob(word, root_dir=workspace, include_hidden=True))  # not recursive
    return {word for word in words if word}


def _blocking(
    rules: Iterable[Rule], action: Action, workspace: Path, via_shell: tuple[RuleKind, ...] = ()
) -> Rule | None:
    """First deny/ask rule hitting the action, or a file named on its command line."""
    for rule in rules:
        if rule_blocks(rule, action, workspace=workspace):
            return rule
        if action.kind is RuleKind.EXEC and rule.kind in via_shell:
            for word in _shell_arguments(action.target, workspace):
                if rule_blocks(rule, Action(rule.kind, word), workspace=workspace):
                    return rule
    return None


def _reads_contents(command: str) -> bool:
    tokens = shlex.split(command)
    if tokens[0] == "git":
        return tokens[1:2] != ["status"] and tokens[1:2] != ["branch"]
    return tokens[0] in _CONTENT_READERS


def _covering(
    action: Action, agent: AgentPolicy, org: OrgPolicy, categories: frozenset[str]
) -> tuple[Rule | None, bool] | None:
    """What allows one simple action: (rule, comes from the org), or ``None``."""
    workspace = agent.workspace
    for rule in agent.allow:
        if rule_matches(rule, action, workspace=workspace):
            return rule, False
    # A shell command cannot be proven to stay away from files that have Read rules.
    guarded = any(r.kind is RuleKind.READ for r in (*org.deny, *org.ask, *agent.deny, *agent.ask))
    for key in sorted(categories):
        if key == "shell_read" and guarded and action.kind is RuleKind.EXEC:
            if category_allows(key, action, workspace) and not _reads_contents(action.target):
                return None, False
        elif category_allows(key, action, workspace):
            return None, False
    for rule in org.allow:
        if rule_matches(rule, action, workspace=workspace):
            return rule, True
    return None


def _allowed(action: Action, agent: AgentPolicy, org: OrgPolicy) -> Decision | None:
    categories = agent.categories
    if action.kind is RuleKind.EXEC:
        parts = split_commands(action.target)
        if parts is None:
            return None
        actions = [Action(RuleKind.EXEC, part) for part in parts]
        if len(parts) > 1 and any(shlex.split(p)[0] in _PATH_REDIRECTORS for p in parts):
            categories = frozenset()
    else:
        actions = [action]
    found = [_covering(a, agent, org, categories) for a in actions]
    covered = [f for f in found if f is not None]
    if len(covered) != len(found):
        return None
    org_rules = [rule for rule, from_org in covered if from_org and rule]
    if org_rules:
        return Decision(Effect.ALLOW, "Liberado pela organização.", org_rules[0].text, org=True)
    agent_rules = [rule for rule, _ in covered if rule]
    if agent_rules:
        return Decision(Effect.ALLOW, "Liberado por regra do agente.", agent_rules[0].text)
    return Decision(Effect.ALLOW, "Pré-aprovado por categoria do agente.")


def _is_workspace_edit(action: Action, workspace: Path) -> bool:
    if action.kind is not RuleKind.WRITE:
        return False
    relative = resolve_in_workspace(action.target, workspace)
    if relative is None:
        return False
    names = (*relative.parts, *Path(action.target).parts)
    # Windows drops trailing dots and spaces from names.
    return not _PROTECTED_DIRS.intersection(name.rstrip(". ").casefold() for name in names)


def decide(
    action: Action, agent: AgentPolicy, org: OrgPolicy, *, asked_by_provider: bool = False
) -> Decision:
    """Highest precedence first; whatever nothing allows is asked."""
    workspace = agent.workspace
    read, write = (RuleKind.READ,), (RuleKind.WRITE,)

    if rule := _blocking(org.deny, action, workspace, read):
        return Decision(Effect.DENY, "Bloqueado pela organização.", rule.text, org=True)
    if rule := _blocking(agent.deny, action, workspace, read):
        return Decision(Effect.DENY, "Bloqueado por regra do agente.", rule.text)
    # A Write deny rule named on a command line may be only a read of it: ask, do not refuse.
    rule = _blocking(org.ask, action, workspace, read + write) or _blocking(
        org.deny, action, workspace, write
    )
    if rule:
        return Decision(Effect.ASK, "A organização exige aprovação para isto.", rule.text, org=True)
    # Before the provider check: the agent's ask rules are mirrored into Devin's config, so a
    # request they caused must not be blamed on the organisation.
    rule = _blocking(agent.ask, action, workspace, read + write) or _blocking(
        agent.deny, action, workspace, write
    )
    if rule:
        return Decision(Effect.ASK, "Regra do agente pede aprovação.", rule.text)
    full = agent.mode in _FULL_MODES
    if asked_by_provider and full:
        return Decision(
            Effect.ASK,
            "O Devin pediu aprovação mesmo em modo full: exigência da política da organização.",
            org=True,
        )
    if full and org.allows_full:
        return Decision(Effect.ALLOW, "Modo full.")
    if allowed := _allowed(action, agent, org):
        return allowed
    if agent.mode in _EDIT_MODES and _is_workspace_edit(action, workspace):
        return Decision(Effect.ALLOW, "Edição dentro do workspace liberada pelo modo.")
    return Decision(Effect.ASK, "Precisa da sua aprovação.")


def effective_table(agent: AgentPolicy, org: OrgPolicy) -> list[TableRow]:
    """What is effectively released, for ``santobot doctor --probe-policy``."""
    full = agent.mode in _FULL_MODES and org.allows_full
    rows = []
    for key, category in CATEGORIES.items():
        if full:
            rows.append(TableRow(category.label, Effect.ALLOW, "modo"))
        elif key in agent.categories:
            rows.append(TableRow(category.label, Effect.ALLOW, "agente"))
        else:
            rows.append(TableRow(category.label, Effect.ASK, "padrão"))
    edits = full or agent.mode in _EDIT_MODES
    rows.append(
        TableRow(
            "Editar arquivos no workspace",
            Effect.ALLOW if edits else Effect.ASK,
            "modo" if edits else "padrão",
        )
    )
    if not org.allows_full:
        rows.append(TableRow("Modo full", Effect.DENY, "organização"))
    else:
        rows.append(
            TableRow(
                "Modo full", Effect.ALLOW if full else Effect.ASK, "modo" if full else "padrão"
            )
        )
    for rules, effect, source in (
        (org.deny, Effect.DENY, "organização"),
        (agent.deny, Effect.DENY, "agente"),
        (org.ask, Effect.ASK, "organização"),
        (agent.ask, Effect.ASK, "agente"),
        (agent.allow, Effect.ALLOW, "agente"),
        (org.allow, Effect.ALLOW, "organização"),
    ):
        rows += [TableRow(rule.text, effect, source) for rule in rules]
    return rows
