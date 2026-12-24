"""Pre-approval categories: conservative, fixed definitions of "harmless enough"."""

from __future__ import annotations

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from santobot.permissions import shell
from santobot.permissions.rules import Action, RuleKind, resolve_in_workspace
from santobot.permissions.shell import is_workspace_confined, split_commands


@dataclass(frozen=True)
class Category:
    key: str
    label: str
    description: str


CATEGORIES: dict[str, Category] = {
    category.key: category
    for category in (
        Category(
            "workspace_read",
            "Ler arquivos da pasta de trabalho",
            "Leitura de qualquer arquivo dentro da pasta de trabalho do agente.",
        ),
        Category(
            "shell_read",
            "Shell de leitura",
            "Comandos que só leem (ls, cat, grep, git status...), restritos à pasta de trabalho.",
        ),
        Category(
            "build_test",
            "Build e testes",
            "Comandos conhecidos de build, teste e lint. Executam código da pasta de trabalho.",
        ),
        Category(
            "santo_read",
            "Ler dados do SantoBot",
            "Ferramentas do SantoBot que apenas consultam memória, agentes, mensagens e retornos.",
        ),
    )
}
DEFAULT_CATEGORIES: tuple[str, ...] = ("workspace_read", "santo_read")

_SANTO_READ_TOOLS = frozenset(
    f"mcp__santobot__santo_{name}"
    for name in (
        "memory_search",
        "list_agents",
        "read_messages",
        "channel_read",
        "followup_list",
    )
)

_READ_PROGRAMS = frozenset(
    [
        "ls",
        "cat",
        "head",
        "tail",
        "wc",
        "grep",
        "rg",
        "find",
        "pwd",
        "echo",
        "which",
        "file",
        "stat",
        "du",
        "tree",
    ]
)
# program -> (long options, short option letters) that write, execute or follow symlinks
_UNSAFE_OPTIONS: dict[str, tuple[tuple[str, ...], str]] = {
    "ls": (("--dereference",), "L"),
    "grep": (("--dereference-recursive",), "RS"),
    "rg": (("--follow", "--pre", "--pre-glob", "--search-zip", "--hostname-bin"), "Lz"),
    "tree": (("--fromfile",), "loR"),
    "file": (("--compile", "--files-from", "--uncompress"), "CfzZ"),
    "wc": (("--files0-from",), ""),
    "du": (("--files0-from", "--dereference", "--dereference-args"), "L"),
}
_UNSAFE_FIND = frozenset(
    [
        "-exec",
        "-execdir",
        "-delete",
        "-ok",
        "-okdir",
        "-fprint",
        "-fprint0",
        "-fprintf",
        "-fls",
        "-follow",
        "-files0-from",
    ]
)

# Allow-list, not deny-list: git accepts abbreviated long options.
_GIT_FLAGS = frozenset(
    [
        "--",
        "--stat",
        "--cached",
        "--staged",
        "--name-only",
        "--name-status",
        "--numstat",
        "--shortstat",
        "--no-color",
        "-p",
        "--patch",
        "-w",
        "--oneline",
        "--graph",
        "--all",
        "--decorate",
        "-n",
    ]
)
_GIT_VALUE_FLAGS = ("--author=", "--since=", "--until=", "--grep=", "--format=", "--pretty=")
_GIT_STATUS_FLAGS = frozenset(
    [
        "--",
        "-s",
        "--short",
        "-b",
        "--branch",
        "--porcelain",
        "-u",
        "-uno",
        "--untracked-files",
        "--ignored",
        "--long",
        "-v",
    ]
)
_GIT_BRANCH_FLAGS = frozenset(
    [
        "-a",
        "-r",
        "-v",
        "-vv",
        "--all",
        "--remotes",
        "--list",
        "--show-current",
        "--verbose",
        "--no-color",
    ]
)


def _has_long_option(args: list[str], options: tuple[str, ...]) -> bool:
    """True if any argument is, or abbreviates, one of the long options."""
    names = [arg.split("=", 1)[0] for arg in args if arg.startswith("--") and len(arg) > 2]
    return any(option.startswith(name) for name in names for option in options)


def _git_is_read_only(args: list[str]) -> bool:
    if not args:
        return False
    subcommand, rest = args[0], args[1:]
    flags = [arg for arg in rest if arg.startswith("-")]
    if subcommand == "status":
        return all(flag in _GIT_STATUS_FLAGS for flag in flags)
    if subcommand == "branch":
        return all(arg in _GIT_BRANCH_FLAGS for arg in rest)
    if subcommand in ("diff", "log", "show"):
        return all(
            flag in _GIT_FLAGS
            or re.fullmatch(r"-\d+|-n\d+|-U\d+|--unified=\d+", flag) is not None
            # %G* format placeholders run gpg
            or (flag.startswith(_GIT_VALUE_FLAGS) and "%G" not in flag)
            for flag in flags
        )
    return False


def _is_repository(workspace: Path) -> bool:
    """Whether git stops at the workspace instead of climbing to a repository above it."""
    git = workspace / ".git"
    return git.is_file() or all((git / name).exists() for name in ("HEAD", "objects", "refs"))


def _is_read_command(tokens: list[str], workspace: Path) -> bool:
    program, args = tokens[0], tokens[1:]
    if program == "git":
        return _git_is_read_only(args) and _is_repository(workspace)
    if program not in _READ_PROGRAMS:
        return False
    if program == "find":
        return not any(
            a in _UNSAFE_FIND or re.fullmatch(r"-[HPEXdsx]*L[HLPEXdsx]*", a) for a in args
        )
    long_options, letters = _UNSAFE_OPTIONS.get(program, ((), ""))
    short = "".join(a[1:] for a in args if a.startswith("-") and not a.startswith("--"))
    return not _has_long_option(args, long_options) and not set(short) & set(letters)


_BUILD_COMMANDS = tuple(
    tuple(command.split())
    for command in (
        "pytest",
        "python -m pytest",
        "npm test",
        "npm run test",
        "npm run build",
        "npm run lint",
        "pnpm test",
        "yarn test",
        "make test",
        "make build",
        "make lint",
        "cargo test",
        "cargo build",
        "cargo check",
        "go test",
        "go build",
        "go vet",
        "ruff check",
        "ruff format --check",
        "mypy",
        "tsc --noEmit",
    )
)


# What each category typically releases, to show what is left of it under the rules.
CATEGORY_SAMPLES: dict[str, tuple[Action, ...]] = {
    "workspace_read": (Action(RuleKind.READ, "arquivo"),),
    "shell_read": tuple(Action(RuleKind.EXEC, f"{p} arquivo") for p in sorted(_READ_PROGRAMS)),
    "build_test": tuple(Action(RuleKind.EXEC, " ".join(c)) for c in _BUILD_COMMANDS),
    "santo_read": tuple(Action(RuleKind.MCP, name) for name in sorted(_SANTO_READ_TOOLS)),
}


def _safe_build_args(program: str, args: list[str]) -> bool:
    """Reject extra arguments that run arbitrary commands, install, publish or rewrite files."""
    if any(arg.startswith("@") for arg in args):  # options read from a file
        return False
    flags = [arg for arg in args if arg.startswith("-")]
    match program:
        case "make":
            return all(re.fullmatch(r"-j\d*|-k|-s", arg) for arg in args)
        case "npm" | "pnpm" | "yarn":
            # On Windows it may be a PowerShell script, which loses the first "--".
            split = "--" in args and not shell._WINDOWS
            own = args[: args.index("--")] if split else args
            return not any((arg.startswith("-") and arg != "--") or "=" in arg for arg in own)
        case "cargo":
            return not _has_long_option(args, ("--config",)) and not any(
                flag.startswith("-Z") for flag in flags
            )
        case "go":
            unsafe = {"exec", "toolexec", "vettool", "ldflags", "gccgoflags"}
            return not any(flag.lstrip("-").split("=")[0] in unsafe for flag in flags)
        case "ruff":
            unsafe_long = (
                "--fix",
                "--fix-only",
                "--unsafe-fixes",
                "--output-file",
                "--add-noqa",
                "--config",
            )
            return not _has_long_option(args, unsafe_long) and "-o" not in args
        case "mypy":
            return not _has_long_option(args, ("--python-executable", "--install-types"))
        case "tsc":
            names = {flag.lstrip("-").lower() for flag in flags}
            return "false" not in args and not names & {"b", "build", "init", "noemit"}
        case _:
            return not _has_long_option(args, ("--pastebin",))


def _is_build_command(tokens: list[str]) -> bool:
    return any(
        tuple(tokens[: len(command)]) == command
        and _safe_build_args(tokens[0], tokens[len(command) :])
        for command in _BUILD_COMMANDS
    )


def _every_command(action: Action, workspace: Path, check: Callable[[list[str]], bool]) -> bool:
    if action.kind is not RuleKind.EXEC:
        return False
    parts = split_commands(action.target)
    return parts is not None and all(
        check(shlex.split(part)) and is_workspace_confined(part, workspace) for part in parts
    )


def category_allows(key: str, action: Action, workspace: Path) -> bool:
    match key:
        case "workspace_read":
            return (
                action.kind is RuleKind.READ
                and resolve_in_workspace(action.target, workspace) is not None
            )
        case "shell_read":
            return _every_command(action, workspace, lambda t: _is_read_command(t, workspace))
        case "build_test":
            return _every_command(action, workspace, _is_build_command)
        case "santo_read":
            return action.kind is RuleKind.MCP and action.target in _SANTO_READ_TOOLS
        case _:
            return False
