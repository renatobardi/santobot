"""Permission rules in the Devin CLI syntax, and how they match actions.

``rule_matches`` is precise and is used to allow. ``rule_blocks`` is deliberately broader and
is used for deny/ask rules, so that doubt never turns into permission.
"""

from __future__ import annotations

import os
import re
import shlex
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from fnmatch import fnmatchcase
from pathlib import Path, PureWindowsPath
from urllib.parse import urlsplit

from santobot.permissions.shell import assignment_count, is_remote, split_as_posix, split_commands


class RuleKind(StrEnum):
    READ = "Read"
    WRITE = "Write"
    EXEC = "Exec"
    FETCH = "Fetch"
    BROWSER = "Browser"
    APP = "App"
    OPEN = "Open"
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
    # Other names of the same application, for deny and ask rules only.
    aliases: tuple[str, ...] = field(default=(), compare=False)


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

# macOS shows the data volume twice: /System/Volumes/Data/Users is /Users.
_DATA_VOLUME = ("system", "volumes", "data")
# macOS directories that reach any file without naming where it really is.
_HIDING_DIRS = frozenset({".vol", ".nofollow", ".resolve"})


def _absolute(text: str, workspace: Path | None) -> Path | None:
    if not text or "\x00" in text:
        return None
    path = Path(os.path.expanduser(text))
    if path.is_absolute():
        return path
    return None if workspace is None else workspace / path


def _without_data_volume(path: Path) -> Path:
    parts = path.parts
    while tuple(part.casefold() for part in parts[1:4]) == _DATA_VOLUME:
        parts = (parts[0], *parts[4:])
    return Path(*parts)


def _resolved(path: Path) -> Path | None:
    try:
        return _without_data_volume(path.resolve())
    except (OSError, RuntimeError, ValueError):
        return None


def _lexical(path: Path) -> Path:
    return _without_data_volume(Path(os.path.normpath(path)))


def _hides_location(path: Path) -> bool:
    return any(part.casefold() in _HIDING_DIRS for part in path.parts)


def _on_another_machine(target: str, workspace: Path | None) -> bool:
    """Whether only looking at it would already reach a machine that is not the workspace's."""
    if not is_remote(target):
        return False
    share = PureWindowsPath(target).drive.casefold()
    return workspace is None or share != PureWindowsPath(workspace).drive.casefold()


def real_target(target: str, workspace: Path | None) -> Path | None:
    """Real location of a file an action names, or ``None`` if it cannot be known."""
    path = _absolute(target, workspace)
    if path is None or _hides_location(path) or _on_another_machine(target, workspace):
        return None
    real = _resolved(path)
    return None if real is None or _hides_location(real) else real


def _contains(directory: Path, path: Path) -> bool:
    """Broad containment: ignores case, as macOS and Windows file systems do."""
    outer, inner = (
        unicodedata.normalize("NFC", p.as_posix()).casefold().rstrip("/") for p in (directory, path)
    )
    return inner == outer or inner.startswith(outer + "/")


def is_under(target: str, directory: Path, workspace: Path) -> bool:
    """Whether ``target`` may be ``directory`` or something in it; doubt counts as yes."""
    real, root = real_target(target, workspace), _resolved(directory)
    return real is None or root is None or _contains(root, real)


def resolve_in_workspace(target: str, workspace: Path) -> Path | None:
    """Real location of ``target`` relative to the workspace, or ``None`` if it is outside."""
    real = real_target(target, workspace)
    root = _resolved(workspace)
    if real is None or root is None or not real.is_relative_to(root):
        return None
    return real.relative_to(root)


def _segment_regex(segment: str) -> str:
    translated = {"**": ".*", "*": "[^/]*", "?": "[^/]"}
    return "".join(translated.get(t, re.escape(t)) for t in re.findall(r"\*\*|.", segment, re.S))


def _pattern_split(
    pattern: str, workspace: Path | None, *, real: bool
) -> tuple[Path, tuple[str, ...]] | None:
    """Literal root of a pattern and its wildcard segments; the workspace is never a glob."""
    expanded = _absolute(pattern, workspace)
    if expanded is None:
        return None
    parts = expanded.parts
    # Not `is_absolute`: on Windows "/x" has a root and no drive, and is still not relative.
    relative = not Path(os.path.expanduser(pattern)).anchor
    start = len(workspace.parts) if relative and workspace is not None else 0
    wildcards = (i for i in range(start, len(parts)) if "*" in parts[i] or "?" in parts[i])
    split = next(wildcards, len(parts))
    literal = Path(*parts[:split])
    root = _resolved(literal) if real else _lexical(literal)
    return None if root is None else (root, parts[split:])


def _pattern_regex(pattern: str, workspace: Path | None, *, real: bool) -> tuple[str, bool] | None:
    """Regex for a pattern and whether it has wildcards."""
    found = _pattern_split(pattern, workspace, real=real)
    if found is None:
        return None
    root, segments = found
    regex = re.escape(unicodedata.normalize("NFC", root.as_posix()).rstrip("/"))
    for segment in segments:
        regex += "(?:/[^/]*)*" if segment == "**" else "/" + _segment_regex(segment)
    return regex, bool(segments)


def _path_matches(pattern: str, target: str, workspace: Path | None) -> bool:
    real = real_target(target, workspace)
    if real is None:
        return False
    if workspace is not None:
        named, root = _absolute(pattern, workspace), _resolved(workspace)
        inside = named is not None and any(
            base is not None and named.is_relative_to(base) for base in (workspace, root)
        )
        # A rule about the workspace must not follow a link the agent can plant there.
        if inside and (root is None or not real.is_relative_to(root)):
            return False
    compiled = _pattern_regex(pattern, workspace, real=True)
    if compiled is None:
        return False
    regex, is_glob = compiled
    if not is_glob:
        regex += "(?:/.*)?"
    return re.fullmatch(regex, unicodedata.normalize("NFC", real.as_posix()), re.S) is not None


def _anywhere(pattern: str) -> list[str]:
    """A deny rule on ``**/name`` holds outside the workspace too."""
    return [pattern, "/" + pattern] if pattern.startswith("**/") else [pattern]


def _path_may_reach(pattern: str, target: str, workspace: Path | None) -> bool:
    path, real = _absolute(target, workspace), real_target(target, workspace)
    if path is None or real is None:
        return True
    for candidate in _anywhere(pattern):
        for use_real in (False, True):
            found = _pattern_split(candidate, workspace, real=use_real)
            if found is None:
                return True
            root, segments = found
            for directory in (_lexical(path), real):
                if _contains(directory, root):
                    return True
                depth = len(directory.parts) - len(root.parts)
                deep = depth < len(segments) or any("**" in segment for segment in segments)
                if segments and deep and _contains(root, directory) and os.path.isdir(directory):
                    return True
    return False


def _path_blocks(pattern: str, target: str, workspace: Path | None) -> bool:
    path, real = _absolute(target, workspace), real_target(target, workspace)
    if path is not None and _on_another_machine(target, workspace):
        real = _lexical(path)  # only its name is compared; no mode releases it without asking
    if path is None or real is None:
        return True
    targets = [unicodedata.normalize("NFC", p.as_posix()) for p in (_lexical(path), real)]
    for candidate in _anywhere(pattern):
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


def _writes_from_git(wanted: list[str], words: list[str]) -> bool:
    """Whether a rule to read the history is used to write a file, which it does not say."""
    if wanted[:1] != ["git"] or wanted[1:2] not in (["log"], ["diff"], ["show"]):
        return False
    names = (word.split("=", 1)[0] for word in words[len(wanted) :])
    return any("--output".startswith(name) and len(name) > 3 for name in names)


def _names_program(wanted: list[str], line: str) -> bool:
    """The words of a rule, in order and whole, anywhere in the line, even inside quotes."""
    words = wanted[assignment_count(wanted) :] or wanted
    words = [words[0].rsplit("/", 1)[-1], *words[1:]]
    # Quotes and escapes may join letters ("r''m") or separate them ("-S'rm x'", "a\\nrm").
    # PowerShell also has curly quotes, and escapes with a backtick.
    for text in (
        re.sub(r"['\"\\]", "", line),
        re.sub(r"['\"]|\\.", " ", line, flags=re.S),
        re.sub("['\"`\u2018-\u201e]", "", line),
    ):
        position = 0
        for word in words:
            found = re.compile(rf"(?<![\w-]){re.escape(word)}(?![\w-])").search(
                text.casefold(), position
            )
            if found is None:
                break
            position = found.end()
        else:
            return True
    return False


def _exec_blocks(pattern: str, line: str) -> bool:
    if pattern == "*":
        return True
    wanted = [t.casefold() for t in _exec_pattern(pattern)]
    parts = split_as_posix(line)  # what only PowerShell reads in it is asked about, not refused
    if any(_command_blocks(wanted, command) for command in [line, *(parts or [])]):
        return True
    programs = []
    for part in parts or []:
        tokens = _tokens(part)
        programs += tokens[assignment_count(tokens) :][:1]
    if parts is not None and not any(p.rsplit("/", 1)[-1] in _WRAPPERS for p in programs):
        return False
    # Unreadable line: the program name appearing as a word is enough.
    return _names_program(wanted[: assignment_count(wanted) + 1], line)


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
            wanted, words = _exec_pattern(pattern), shlex.split(parts[0])
            return _starts_with(words, wanted) and not _writes_from_git(wanted, words)
        case RuleKind.FETCH | RuleKind.BROWSER:
            host = _host(target)
            return host is not None and _domain_matches(pattern, host)
        case RuleKind.APP | RuleKind.OPEN:
            return pattern == "*" or target.casefold() == pattern.casefold()
        case RuleKind.MCP:
            return fnmatchcase(target, pattern)


def rule_blocks(rule: Rule, action: Action, *, workspace: Path | None = None) -> bool:
    """Fail-closed match for deny and ask rules."""
    # Whoever denies an application denies launching it too; the reverse does not follow.
    covers_launch = rule.kind is RuleKind.APP and action.kind is RuleKind.OPEN
    if rule.kind is not action.kind and not covers_launch:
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
        case RuleKind.APP | RuleKind.OPEN:
            names = (target, *action.aliases)
            return pattern == "*" or _app_name(pattern) in {_app_name(name) for name in names}
        case RuleKind.MCP:
            return fnmatchcase(target.casefold(), pattern.casefold())


def rule_may_be_bypassed(
    rule: Rule, line: str, *, workspace: Path, arguments: Iterable[str]
) -> bool:
    """Whether a command line that a deny/ask rule does not hit could still do what it covers.

    Another program may run the denied one, or walk down from a directory to the denied file.
    """
    match rule.kind:
        case RuleKind.EXEC:
            wanted = [t.casefold() for t in _exec_pattern(rule.pattern)]
            return not wanted or _names_program(wanted, line)
        case RuleKind.READ | RuleKind.WRITE:
            return any(_path_may_reach(rule.pattern, word, workspace) for word in arguments)
        case _:
            return False


_SUBCOMMAND = re.compile(r"[a-z][a-z0-9-]*")


def narrowest_rule(action: Action) -> Rule | None:
    """A rule that covers ``action`` and as little else as a rule can; ``None`` if there is none."""
    match action.kind:
        case RuleKind.EXEC:
            pattern = _narrowest_command(action.target)
        case RuleKind.FETCH | RuleKind.BROWSER:
            host = _host(action.target)
            pattern = host and f"domain:{host}"
        case _:
            pattern = action.target
    if not pattern or set(pattern) & set("*?["):  # in a rule these would mean something else
        return None
    try:
        return parse_rule(Rule(action.kind, pattern).text)  # only what can be stored is offered
    except RuleSyntaxError:
        return None


def _narrowest_command(line: str) -> str | None:
    parts = split_commands(line)
    if parts is None or len(parts) != 1:
        return None
    words = shlex.split(parts[0])
    # "git status" also covers "git status --short". With no subcommand to stop at, the program
    # alone would cover far more than was asked ("rm"), so the rule is the command itself.
    if len(words) > 1 and _SUBCOMMAND.fullmatch(words[1]):
        words = words[:2]
    return shlex.join(words)
