"""Permission rules in the Devin CLI syntax, and how they match actions.

``rule_matches`` is precise and is used to allow. ``rule_blocks`` is deliberately broader and
is used for deny/ask rules, so that doubt never turns into permission.
"""

from __future__ import annotations

import os
import re
import shlex
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path
from urllib.parse import urlsplit

from santobot.permissions.shell import assignment_count, split_commands


class RuleKind(StrEnum):
    READ = "Read"
    WRITE = "Write"
    EXEC = "Exec"
    FETCH = "Fetch"
    BROWSER = "Browser"
    APP = "App"
    MCP = "Mcp"


class RuleSyntaxError(ValueError):
    """A permission rule that cannot be understood."""


@dataclass(frozen=True)
class Rule:
    kind: RuleKind
    pattern: str

    @property
    def text(self) -> str:
        if self.kind is RuleKind.MCP and _is_bare_mcp(self.pattern):
            return self.pattern
        return f"{self.kind}({self.pattern})"


@dataclass(frozen=True)
class Action:
    kind: RuleKind
    target: str


# Programs that run their arguments: a denied word anywhere in the line counts.
_WRAPPERS = frozenset(
    [
        "sudo",
        "doas",
        "su",
        "env",
        "nohup",
        "nice",
        "timeout",
        "stdbuf",
        "setsid",
        "xargs",
        "parallel",
        "trap",
        "ssh",
        "bash",
        "sh",
        "zsh",
        "dash",
        "ksh",
        "fish",
    ]
)


def _is_bare_mcp(text: str) -> bool:
    return text.startswith("mcp__") and "(" not in text and ")" not in text


def parse_rule(text: str) -> Rule:
    text = text.strip()
    if _is_bare_mcp(text):
        return Rule(RuleKind.MCP, text)
    found = re.fullmatch(r"([A-Za-z]+)\((.*)\)", text, re.DOTALL)
    if not found or found[1] not in [kind.value for kind in RuleKind] or not found[2].strip():
        raise RuleSyntaxError(f"invalid permission rule: {text!r}")
    rule = Rule(RuleKind(found[1]), found[2].strip())
    if rule.kind is RuleKind.EXEC and rule.pattern != "*":
        try:
            tokens = _exec_pattern(rule.pattern)
        except ValueError as error:
            raise RuleSyntaxError(f"invalid command in rule: {text!r}") from error
        # Only a trailing "*" means something; elsewhere the rule would silently never match.
        if not tokens or any("*" in token for token in tokens):
            raise RuleSyntaxError(f"wildcards are only allowed at the end: {text!r}")
    if rule.kind in (RuleKind.FETCH, RuleKind.BROWSER):
        prefix, _, domain = rule.pattern.partition(":")
        domain = domain.lower().rstrip(".")
        if prefix != "domain" or not (domain == "*" or _host(domain) == domain):
            raise RuleSyntaxError(f"expected domain:<host>: {text!r}")
    return rule


# --- paths -------------------------------------------------------------------------------


def _absolute(text: str, workspace: Path | None) -> Path | None:
    if not text or "\x00" in text:
        return None
    path = Path(os.path.expanduser(text))
    if path.is_absolute():
        return path
    return None if workspace is None else workspace / path


def _resolved(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        return None


def _lexical(path: Path) -> Path:
    return Path(os.path.normpath(path))


def resolve_in_workspace(target: str, workspace: Path) -> Path | None:
    """Real location of ``target`` relative to the workspace, or ``None`` if it is outside."""
    path = _absolute(target, workspace)
    real = None if path is None else _resolved(path)
    root = _resolved(workspace)
    if real is None or root is None or not real.is_relative_to(root):
        return None
    return real.relative_to(root)


def _segment_regex(segment: str) -> str:
    translated = {"**": ".*", "*": "[^/]*", "?": "[^/]"}
    return "".join(translated.get(t, re.escape(t)) for t in re.findall(r"\*\*|.", segment, re.S))


def _pattern_regex(pattern: str, workspace: Path | None, *, real: bool) -> tuple[str, bool] | None:
    """Regex for a pattern and whether it has wildcards; the workspace part is never a glob."""
    expanded = _absolute(pattern, workspace)
    if expanded is None:
        return None
    parts = expanded.parts
    relative = not Path(os.path.expanduser(pattern)).is_absolute()
    start = len(workspace.parts) if relative and workspace is not None else 0
    wildcards = (i for i in range(start, len(parts)) if "*" in parts[i] or "?" in parts[i])
    split = next(wildcards, len(parts))
    literal = Path(*parts[:split])
    root = _resolved(literal) if real else _lexical(literal)
    if root is None:
        return None
    regex = re.escape(unicodedata.normalize("NFC", root.as_posix()).rstrip("/"))
    for segment in parts[split:]:
        regex += "(?:/[^/]*)*" if segment == "**" else "/" + _segment_regex(segment)
    return regex, split < len(parts)


def _path_matches(pattern: str, target: str, workspace: Path | None) -> bool:
    path = _absolute(target, workspace)
    real = None if path is None else _resolved(path)
    if real is None:
        return False
    compiled = _pattern_regex(pattern, workspace, real=True)
    if compiled is None:
        return False
    regex, is_glob = compiled
    if not is_glob:
        regex += "(?:/.*)?"
    return re.fullmatch(regex, unicodedata.normalize("NFC", real.as_posix()), re.S) is not None


def _path_blocks(pattern: str, target: str, workspace: Path | None) -> bool:
    path = _absolute(target, workspace)
    real = None if path is None else _resolved(path)
    patterns = [pattern, "/" + pattern] if pattern.startswith("**/") else [pattern]
    if path is None or real is None:
        return True
    targets = [unicodedata.normalize("NFC", p.as_posix()) for p in (_lexical(path), real)]
    for candidate in patterns:
        for use_real in (False, True):
            compiled = _pattern_regex(candidate, workspace, real=use_real)
            if compiled is None:
                return True
            regex = compiled[0] + "(?:/.*)?"
            if any(re.fullmatch(regex, t, re.S | re.I) for t in targets):
                return True
    return False


# --- commands ----------------------------------------------------------------------------


def _exec_pattern(pattern: str) -> list[str]:
    tokens = shlex.split(pattern)
    return tokens[:-1] if tokens and tokens[-1] == "*" else tokens


def _tokens(command: str) -> list[str]:
    try:
        return shlex.split(command)
    except ValueError:
        return []


def _starts_with(tokens: Sequence[str], prefix: Sequence[str]) -> bool:
    return list(tokens[: len(prefix)]) == list(prefix)


def _is_subsequence(wanted: Sequence[str], tokens: Sequence[str]) -> bool:
    remaining = iter(tokens)
    return all(word in remaining for word in wanted)


def _command_blocks(wanted: list[str], command: str) -> bool:
    """Prefix match that also sees past assignments, program paths, case and global options."""
    tokens = [t.casefold() for t in _tokens(command)]
    words = tokens[assignment_count(tokens) :]
    if _starts_with(tokens, wanted):
        return True
    if not words:
        return False
    words = [words[0].rsplit("/", 1)[-1], *words[1:]]
    if _starts_with(words, wanted):
        return True
    return (
        len(wanted) > 1
        and len(words) > 1
        and words[0] == wanted[0]
        and words[1].startswith("-")
        and _is_subsequence(wanted[1:], words[1:])
    )


def _exec_blocks(pattern: str, line: str) -> bool:
    if pattern == "*":
        return True
    wanted = [t.casefold() for t in _exec_pattern(pattern)]
    parts = split_commands(line)
    if any(_command_blocks(wanted, command) for command in [line, *(parts or [])]):
        return True
    programs = []
    for part in parts or []:
        tokens = _tokens(part)
        programs += tokens[assignment_count(tokens) :][:1]
    if parts is not None and not any(p.rsplit("/", 1)[-1] in _WRAPPERS for p in programs):
        return False
    # Unreadable line: the program name appearing as a word is enough.
    word = rf"(?<![\w-]){re.escape(wanted[0].rsplit('/', 1)[-1])}(?![\w-])"
    return re.search(word, re.sub(r"['\"\\]", "", line).casefold()) is not None


# --- hosts, apps -------------------------------------------------------------------------


def _host(target: str) -> str | None:
    """Host of a URL or bare host name; ``None`` whenever parsers could disagree about it."""
    if not target or any(c.isspace() or not c.isprintable() or c == "\\" for c in target):
        return None
    try:
        url = urlsplit(target if "://" in target else f"//{target}")
        _ = url.port  # raises on a malformed port
        host = url.hostname
    except ValueError:
        return None
    if url.scheme not in ("", "http", "https", "ws", "wss") or not url.netloc.isascii():
        return None
    if not host or url.netloc.endswith(":"):
        return None
    host = host.rstrip(".")
    return host if re.fullmatch(r"[a-z0-9._-]+|[0-9a-f]*:[0-9a-f:.]+", host) else None


def _domain_matches(pattern: str, host: str) -> bool:
    domain = pattern.partition(":")[2].lower().rstrip(".")
    return domain == "*" or host == domain or host.endswith(f".{domain}")


def _app_name(text: str) -> str:
    return text.strip().rstrip("/").rsplit("/", 1)[-1].casefold().removesuffix(".app")


# --- entry points ------------------------------------------------------------------------


def rule_matches(rule: Rule, action: Action, *, workspace: Path | None = None) -> bool:
    """Precise match, safe to allow on."""
    if rule.kind is not action.kind:
        return False
    pattern, target = rule.pattern, action.target
    match rule.kind:
        case RuleKind.READ | RuleKind.WRITE:
            return _path_matches(pattern, target, workspace)
        case RuleKind.EXEC:
            if pattern == "*":
                return True
            parts = split_commands(target)
            if parts is None or len(parts) != 1:
                return False
            return _starts_with(shlex.split(parts[0]), _exec_pattern(pattern))
        case RuleKind.FETCH | RuleKind.BROWSER:
            host = _host(target)
            return host is not None and _domain_matches(pattern, host)
        case RuleKind.APP:
            return pattern == "*" or target.casefold() == pattern.casefold()
        case RuleKind.MCP:
            return fnmatchcase(target, pattern)


def rule_blocks(rule: Rule, action: Action, *, workspace: Path | None = None) -> bool:
    """Fail-closed match for deny and ask rules."""
    if rule.kind is not action.kind:
        return False
    pattern, target = rule.pattern, action.target
    match rule.kind:
        case RuleKind.READ | RuleKind.WRITE:
            return _path_blocks(pattern, target, workspace)
        case RuleKind.EXEC:
            return _exec_blocks(pattern, target)
        case RuleKind.FETCH | RuleKind.BROWSER:
            host = _host(target)
            return host is None or _domain_matches(pattern, host)
        case RuleKind.APP:
            return pattern == "*" or _app_name(target) == _app_name(pattern)
        case RuleKind.MCP:
            return fnmatchcase(target.casefold(), pattern.casefold())
