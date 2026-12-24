"""Static reading of shell command lines.

Everything here fails closed: whatever cannot be understood without running the shell is
reported as opaque (``None``) or unconfined (``False``).
"""

from __future__ import annotations

import glob
import os
import re
import shlex
from pathlib import Path

# There Devin runs PowerShell unless the agent asks for bash (its changelog, 2026.5.26 and
# 3000.10.21), so a line has to be harmless as either reads it. In PowerShell "\\" is part of a
# path and escapes nothing. cmd, where %NAME% is a variable, is not among its shells.
_WINDOWS = os.name == "nt"
_CMD_VARIABLE = re.compile(r"%[^%\s]+%")
# PowerShell takes curly quotes for quotes and long dashes for dashes; @' and @" open a text that
# only the same mark at the start of a line closes.
_POWERSHELL_ONLY = re.compile("[\u2018-\u201b\u201c-\u201e\u2013-\u2015]|@['\"]")
_DRIVE = re.compile(r"^[A-Za-z]:(?=[\\/])")
_ASSIGNMENT = re.compile(r"[A-Za-z_]\w*\+?=")
_SEPARATORS = ";&|\n"
_UNREADABLE = "`<>(){}"
# Command words that run or redefine other commands, plus shell keywords that hide one.
_OPAQUE_WORDS = frozenset(
    [
        "eval",
        "exec",
        "source",
        ".",
        "command",
        "builtin",
        "alias",
        "if",
        "then",
        "elif",
        "else",
        "fi",
        "for",
        "while",
        "until",
        "do",
        "done",
        "case",
        "esac",
        "function",
        "coproc",
        "select",
        "time",
        "!",
    ]
)


def assignment_count(tokens: list[str]) -> int:
    """Number of leading ``VAR=value`` tokens."""
    count = 0
    while count < len(tokens) and _ASSIGNMENT.match(tokens[count]):
        count += 1
    return count


def _scan(command: str, *, backslash_escapes: bool = True) -> list[str] | None:
    if any(c not in "\t\n" and not c.isprintable() for c in command):
        return None
    parts: list[str] = []
    current = ""
    quote = ""
    i = 0
    while i < len(command):
        char = command[i]
        following = command[i + 1 : i + 2]
        if quote == "'":
            if char == "'":
                quote = ""
        elif char == "\\" and backslash_escapes:
            if following in ("", "\n"):
                return None
            current += char + following
            i += 2
            continue
        elif quote == '"':
            if char == "`" or (char == "$" and following and following in "([{"):
                return None
            if char == '"':
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in _UNREADABLE or (char == "$" and following and following in "([{'\""):
            return None
        elif char == "#" and (not current or current[-1] in " \t"):
            # A comment may hold quotes that would hide the following lines from this scan.
            return None
        elif char in _SEPARATORS:
            parts.append(current)
            current = ""
            i += 1
            continue
        current += char
        i += 1
    if quote:
        return None
    parts.append(current)
    return [part.strip() for part in parts if part.strip()]


def split_commands(command: str) -> list[str] | None:
    """Split a shell line into simple commands, or ``None`` when it is opaque."""
    parts = _scan(command)
    if not parts:
        return None
    if _WINDOWS and (
        _POWERSHELL_ONLY.search(command) or _scan(command, backslash_escapes=False) != parts
    ):
        return None
    for part in parts:
        tokens = shlex.split(part)
        words = tokens[assignment_count(tokens) :]
        if not words or words[0] in ("[", "[["):
            continue
        program = words[0]
        if program in _OPAQUE_WORDS or program.startswith("=") or any(c in program for c in "$*?["):
            return None
    return parts


def _path_candidates(token: str) -> list[str]:
    """Every substring of an argument that a program could read as a path."""
    candidates = [token, *re.split(r"[=:]", token)]
    if token.startswith("-") and not token.startswith("--"):
        candidates += [token[i:] for i in range(2, len(token))]  # attached value: -f/etc/x
    return candidates


def _leaves_in_powershell(token: str) -> bool:
    """Whether PowerShell may read something other than workspace files at an argument.

    A comma makes a list of paths, and a path may start with the name of a store that is not the
    disk, such as ``env:`` or ``HKCU:``.
    """
    pieces = [re.sub(r"['\"]", "", piece) for piece in token.split(",")]
    return any(":" in _DRIVE.sub("", piece, count=1) for piece in pieces) or any(
        piece.startswith(("/", "\\")) or ".." in re.split(r"[\\/]", piece) for piece in pieces
    )


def _stays_inside(candidate: str, root: Path) -> bool:
    if "$" in candidate or candidate.startswith(("~", "=")):  # zsh expands =cmd
        return False
    segments = re.split(r"[\\/]", candidate)  # either separator: Windows takes both
    if any(s == ".." or (s.startswith(".") and glob.has_magic(s)) for s in segments):
        return False
    paths = [candidate]
    if glob.has_magic(candidate):
        # Never walk the disk: no recursive globs, nothing rooted outside the workspace.
        if "**" in candidate or (root / candidate).parts[: len(root.parts)] != root.parts:
            return False
        paths += glob.glob(candidate, root_dir=root, include_hidden=True)
    return all((root / path).resolve().is_relative_to(root) for path in paths)


def is_workspace_confined(simple_command: str, workspace: Path) -> bool:
    """True only if no argument token can refer outside the workspace."""
    try:
        root = workspace.resolve()
        readings = [shlex.split(simple_command)]
        if _WINDOWS:
            if _CMD_VARIABLE.search(simple_command):
                return False  # cmd puts anything there
            # As cmd and PowerShell split it: backslashes stay. Both readings must hold.
            literal = shlex.split(simple_command, posix=False)
            if any(map(_leaves_in_powershell, literal)):
                return False
            readings.append([token.strip("'\"") for token in literal])
        return all(
            _stays_inside(candidate, root)
            for tokens in readings
            for token in tokens
            for candidate in _path_candidates(token)
        )
    except (OSError, RuntimeError, ValueError):
        return False
