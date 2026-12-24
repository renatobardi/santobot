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

from santobot.permissions import shell
from santobot.permissions.categories import CATEGORIES, CATEGORY_SAMPLES, category_allows
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import (
    Action,
    Rule,
    RuleKind,
    is_under,
    real_target,
    resolve_in_workspace,
    rule_blocks,
    rule_matches,
    rule_may_be_bypassed,
)
from santobot.permissions.selfcall import calls_santobot
from santobot.permissions.shell import attached_values, split_as_posix, split_commands

_FULL_MODES = (PermissionMode.FULL, PermissionMode.FULL_SANDBOX)
_EDIT_MODES = (PermissionMode.ACCEPT_EDITS, PermissionMode.SMART)
_EDITS = "Editar arquivos na pasta de trabalho"
# Writing here can turn an edit into code execution or more permissions.
_PROTECTED_DIRS = frozenset({".git", ".devin"})
# Scheduling its own return is something the agent may do on its own from "smart" upwards.
_SMART_TOOLS = frozenset(f"mcp__santobot__santo_followup_{name}" for name in ("create", "cancel"))
# After one of these, what a later command reaches can no longer be checked in advance.
_PATH_REDIRECTORS = frozenset({"cd", "pushd", "popd", "ln", "cp", "mv", "export"})
_CONTENT_READERS = frozenset({"cat", "head", "tail", "wc", "grep", "rg"})
# These show at most the names of the files below a directory, never their contents.
_NAME_READERS = frozenset({"ls", "pwd", "echo", "which", "stat", "du", "tree"})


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
    # SantoBot's own data: only a rule of the agent opens it. ``None`` skips the check.
    santobot_home: Path | None = None
    # MCP tools the user has switched off: refused, so that nobody is asked about them.
    off: frozenset[str] = frozenset()


@dataclass(frozen=True)
class TableRow:
    label: str
    effect: Effect
    source: str


_POWERSHELL_JOINS = re.compile("[`\u2018-\u201e]")  # its escape and its curly quotes
_POWERSHELL_VARIABLE = re.compile(r"\$env:(\w+)", re.IGNORECASE)


def _env(found: re.Match[str]) -> str:
    return os.environ.get(found[1], found[0])


def _shell_arguments(line: str, workspace: Path) -> set[str]:
    """Words of a command line that could name a file, readable or not."""
    unquoted = re.sub(r"['\"]", "", line)
    # A backslash is an escape in a POSIX shell and part of a path in cmd and PowerShell.
    words = {
        word
        for text in (unquoted.replace("\\", ""), unquoted, _POWERSHELL_JOINS.sub("", unquoted))
        for word in re.split(r"[\s;&|<>()`]+", text)
    }
    for part in split_as_posix(line) or []:
        words.update(shlex.split(part))
    # A comma makes a list of files in PowerShell.
    words |= {piece for word in words for piece in re.split(r"[=:,]", word)}
    words |= {value for word in words for value in attached_values(word)}
    words |= {
        os.path.expanduser(os.path.expandvars(_POWERSHELL_VARIABLE.sub(_env, word)))
        for word in words
    }
    if shell._WINDOWS:  # in PowerShell "[!s]" is "!" or "s", not anything but "s"
        words |= {re.sub(r"\[(?=[!^])", "[[", word) for word in words}
    for word in [w for w in words if glob.has_magic(w) and not shell.is_remote(w)]:
        words.update(glob.glob(word, root_dir=workspace, include_hidden=True))  # not recursive
    return {word for word in words if word}


def _blocking(
    rules: Iterable[Rule],
    action: Action,
    workspace: Path,
    arguments: set[str],
    via_shell: tuple[RuleKind, ...],
) -> Rule | None:
    """First deny/ask rule hitting the action, or a file named on its command line."""
    for rule in rules:
        if rule_blocks(rule, action, workspace=workspace):
            return rule
        if action.kind is RuleKind.EXEC and rule.kind in via_shell:
            for word in arguments:
                if rule_blocks(rule, Action(rule.kind, word), workspace=workspace):
                    return rule
    return None


def _bypassed(
    rules: Iterable[Rule], action: Action, workspace: Path, arguments: set[str]
) -> Rule | None:
    """First deny/ask rule that a command line may get around."""
    if action.kind is not RuleKind.EXEC:
        return None
    programs = {shlex.split(part)[0] for part in split_commands(action.target) or []}
    if programs and programs <= _NAME_READERS:
        arguments = set()
    for rule in rules:
        if rule_may_be_bypassed(rule, action.target, workspace=workspace, arguments=arguments):
            return rule
    return None


def _needs_human(action: Action, agent: AgentPolicy, arguments: set[str]) -> str | None:
    """Why no mode releases it: SantoBot's own data and command line, and hidden paths."""
    # Not even an allow rule: a request made that way counts as the person's own.
    if action.kind is RuleKind.EXEC and calls_santobot(action.target):
        return "O comando chama o próprio SantoBot: pode enviar pedidos em seu nome."
    workspace = agent.workspace
    if action.kind in (RuleKind.READ, RuleKind.WRITE):
        if any(rule_matches(rule, action, workspace=workspace) for rule in agent.allow):
            return None
        targets = {action.target}
    else:
        targets = arguments
    hidden = any(
        real_target(target, workspace) is None
        or (agent.santobot_home is not None and is_under(target, agent.santobot_home, workspace))
        for target in targets
        if resolve_in_workspace(target, workspace) is None
    )
    return "Dados do SantoBot ou caminho que não dá para verificar." if hidden else None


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


def _mode_releases(action: Action, agent: AgentPolicy) -> bool:
    if agent.mode is PermissionMode.FULL:
        return True
    if agent.mode is not PermissionMode.FULL_SANDBOX:
        return False
    # The sandbox holds what Devin runs; SantoBot does the rest itself, outside of it.
    match action.kind:
        case RuleKind.EXEC | RuleKind.MCP:
            return True
        case RuleKind.READ:
            return resolve_in_workspace(action.target, agent.workspace) is not None
        case _:
            return _is_workspace_edit(action, agent.workspace)


def decide(
    action: Action, agent: AgentPolicy, org: OrgPolicy, *, asked_by_provider: bool = False
) -> Decision:
    """Highest precedence first; whatever nothing allows is asked."""
    workspace = agent.workspace
    read, write = (RuleKind.READ,), (RuleKind.WRITE,)
    is_exec = action.kind is RuleKind.EXEC
    words = _shell_arguments(action.target, workspace) if is_exec else set()

    if action.kind is RuleKind.MCP and action.target in agent.off:
        return Decision(Effect.DENY, "Proatividade desligada pelo usuário: nada foi agendado.")
    if rule := _blocking(org.deny, action, workspace, words, read):
        return Decision(Effect.DENY, "Bloqueado pela organização.", rule.text, org=True)
    if rule := _blocking(agent.deny, action, workspace, words, read):
        return Decision(Effect.DENY, "Bloqueado por regra do agente.", rule.text)
    # A Write deny rule named on a command line may be only a read of it: ask, do not refuse.
    rule = _blocking(org.ask, action, workspace, words, read + write) or _blocking(
        org.deny, action, workspace, words, write
    )
    if rule:
        return Decision(Effect.ASK, "A organização exige aprovação para isto.", rule.text, org=True)
    if rule := _bypassed((*org.deny, *org.ask), action, workspace, words):
        reason = f"O comando pode contornar a regra {rule.text} da organização."
        return Decision(Effect.ASK, reason, rule.text, org=True)
    # Before the provider check: the agent's ask rules are mirrored into Devin's config, so a
    # request they caused must not be blamed on the organisation.
    rule = _blocking(agent.ask, action, workspace, words, read + write) or _blocking(
        agent.deny, action, workspace, words, write
    )
    if rule:
        return Decision(Effect.ASK, "Regra do agente pede aprovação.", rule.text)
    if rule := _bypassed((*agent.deny, *agent.ask), action, workspace, words):
        reason = f"O comando pode contornar a regra {rule.text} do agente."
        return Decision(Effect.ASK, reason, rule.text)
    if asked_by_provider and agent.mode in _FULL_MODES:
        return Decision(
            Effect.ASK,
            "O Devin pediu aprovação mesmo em modo total: exigência da política da organização.",
            org=True,
        )
    if why := _needs_human(action, agent, words):
        return Decision(Effect.ASK, why)
    if org.allows_full and _mode_releases(action, agent):
        return Decision(Effect.ALLOW, "Modo total.")
    if allowed := _allowed(action, agent, org):
        return allowed
    if agent.mode in _EDIT_MODES and _is_workspace_edit(action, workspace):
        return Decision(Effect.ALLOW, "Edição dentro da pasta de trabalho liberada pelo modo.")
    smart = agent.mode is PermissionMode.SMART and action.kind is RuleKind.MCP
    if smart and action.target in _SMART_TOOLS:
        return Decision(Effect.ALLOW, "Retorno do próprio agente liberado pelo modo.")
    return Decision(Effect.ASK, "Precisa da sua aprovação.")


def _table_row(
    label: str, samples: Iterable[Action], agent: AgentPolicy, org: OrgPolicy
) -> TableRow:
    """The common decision for the samples; "ask" when only some of them are released."""
    decisions = [decide(action, agent, org) for action in samples]
    effects = {d.effect for d in decisions}
    effect = effects.pop() if len(effects) == 1 else Effect.ASK
    held = [d for d in decisions if d.effect is not Effect.ALLOW]
    shown = next((d for d in held if d.rule), (held or decisions)[0])
    if shown.org:
        source = "organização"
    elif shown.rule:
        source = "agente"
    elif shown.effect is Effect.ASK:
        source = "padrão"
    else:
        source = "modo" if label == _EDITS or agent.mode in _FULL_MODES else "agente"
    return TableRow(label, effect, source)


def effective_table(agent: AgentPolicy, org: OrgPolicy) -> list[TableRow]:
    """What is effectively released, for ``santobot doctor --probe-policy``."""
    full = agent.mode in _FULL_MODES and org.allows_full
    rows = [
        _table_row(category.label, CATEGORY_SAMPLES[key], agent, org)
        for key, category in CATEGORIES.items()
    ]
    rows.append(_table_row(_EDITS, [Action(RuleKind.WRITE, "arquivo")], agent, org))
    if not org.allows_full:
        rows.append(TableRow("Modo total", Effect.DENY, "organização"))
    else:
        rows.append(
            TableRow(
                "Modo total", Effect.ALLOW if full else Effect.ASK, "modo" if full else "padrão"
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
