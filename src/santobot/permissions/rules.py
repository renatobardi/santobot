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
# Only for noticing SantoBot's own command line. Project runners, with the word after which comes
# what they run, and the Windows shells and launchers.
_RUNNERS = {
    "uv": "run",
    "uvx": None,
    "poetry": "run",
    "pipx": "run",
    "pdm": "run",
    "hatch": "run",
    "rye": "run",
}
_WINDOWS_SHELLS = frozenset(["cmd", "powershell", "pwsh", "start"])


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


def real_target(target: str, workspace: Path | None) -> Path | None:
    """Real location of a file an action names, or ``None`` if it cannot be known."""
    path = _absolute(target, workspace)
    if path is None or _hides_location(path):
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


def _names_program(wanted: list[str], line: str) -> bool:
    """The words of a rule, in order and whole, anywhere in the line, even inside quotes."""
    words = wanted[assignment_count(wanted) :] or wanted
    words = [words[0].rsplit("/", 1)[-1], *words[1:]]
    # Quotes and escapes may join letters ("r''m") or separate them ("-S'rm x'", "a\\nrm").
    for text in (re.sub(r"['\"\\]", "", line), re.sub(r"['\"]|\\.", " ", line, flags=re.S)):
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
    return _names_program(wanted[: assignment_count(wanted) + 1], line)


# SantoBot's own command line, for lines that cannot be split: its name as a program, or as the
# module Python runs. A path or a file that merely holds the name does not count.
_NAMES_SANTOBOT = re.compile(
    r"(?<![\w.-])santobot(\.exe)?(?![\w./\\-])|(?<![\w-])-[a-z]*m\s*santobot(?![\w-])"
)
# As what a runner runs: bare or installed, maybe with a version. Not a folder of that name.
_RUN_AS_SANTOBOT = re.compile(r"([\w-]+:|.*/(bin|scripts)/)?santobot(\.exe)?([@=<>~].*)?")
_PYTHON = re.compile(r"(python[0-9.]*w?|py)(\.exe)?")
_RUNS_SANTOBOT = re.compile(r"(?:^| )-[a-z]*m ?santobot(\.[\w.]+)?(?= |$)")


def calls_santobot(line: str) -> bool:
    """Whether the command line runs SantoBot, which would speak to it as the person."""
    parts = split_commands(line)
    wrapped = False
    for part in parts or []:
        for text in (part, part.replace("\\", "/")):  # as a POSIX shell and as Windows read it
            words = [word.casefold() for word in _tokens(text)]
            words = words[assignment_count(words) :]
            if not words:
                continue
            program = words[0].rsplit("/", 1)[-1]
            if program in ("santobot", "santobot.exe"):
                return True
            if _PYTHON.fullmatch(program) and _RUNS_SANTOBOT.search(" ".join(words[1:])):
                return True
            name = program.removesuffix(".exe")
            run = _run_by(name, words[1:])
            if any(map(_RUN_AS_SANTOBOT.fullmatch, run)) or _RUNS_SANTOBOT.search(" ".join(run)):
                return True
            wrapped = (
                wrapped or name in _WINDOWS_SHELLS or not _WRAPPERS.isdisjoint((program, *run))
            )
    if parts is None and _globs_santobot(line):
        return True
    if parts is not None and not wrapped:
        return False
    return any(
        _NAMES_SANTOBOT.search(re.sub(quoting, "", line).casefold())
        for quoting in (r"['\"]", r"['\"\\]")
    )


def _run_by(program: str, arguments: list[str]) -> list[str]:
    """The words a project runner passes on; none when this is not one running something."""
    if program not in _RUNNERS:
        return []
    after = _RUNNERS[program]
    if after is None:
        return arguments
    return arguments[arguments.index(after) + 1 :] if after in arguments else []


def _globs_santobot(line: str) -> bool:
    """Whether a glob in the line, such as ``/bin/santo*ot``, may stand for the program."""
    names = (w.casefold().rsplit("/", 1)[-1].removesuffix(".exe") for w in line.split())
    return any(
        set(name) & set("*?[") and len(name.strip("*?")) >= 3 and fnmatchcase("santobot", name)
        for name in names
    )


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
