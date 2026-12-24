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
# 3000.10.21), so a line has to be harmless as either reads it. The two differ in too many ways
# to list (quotes, escapes, comments, lists, what a program is given), so only lines written in
# what both read alike are readable: plain words, and whole words in quotes.
_WINDOWS = os.name == "nt"
_CMD_VARIABLE = re.compile(r"%[^%\s]+%")
_PLAIN = r"[\w./\\=+:*?%~-]+(?<!\\)"
# Nor what a batch file, which is given the text without its quotes, would act on.
_QUOTED = r"[^'\"`$&|<>^\r\n\u2018-\u201e]+(?<!\\)"
_ALIKE = re.compile(
    rf"[\s;&|]*(?:(?:{_PLAIN}|'{_QUOTED}'|\"{_QUOTED}\")(?:[ \t]+|[ \t]*[;&|\n][\s;&|]*|$))+"
)
# "--%" ends PowerShell's reading, and it cuts "-x.y" in two for a program. The options that any
# of its commands takes to set a variable write a file when that is what the name stands for.
_CUT = re.compile(
    r"--%|(?<![^\s'\";&|])-(?:\w\S*\.|(?:[opewi]v|outv\w*|pi\w*|(?:error|warning|information)v\w*)\b)",
    re.IGNORECASE,
)
# Commands of PowerShell itself: the paths they take need not be of the disk.
_CMDLETS = frozenset(["ls", "cat", "echo", "pwd"])
# Options that keep them to reading here: others follow links.
_CMDLET_OPTIONS = frozenset(
    [
        "-recurse",
        "-force",
        "-name",
        "-file",
        "-directory",
        "-hidden",
        "-depth",
        "-filter",
        "-include",
        "-exclude",
        "-path",
        "-literalpath",
        "-totalcount",
        "-head",
        "-first",
        "-tail",
        "-raw",
    ]
)
_LETTERS = re.compile("-[laAhrRtS1dFn]+")  # of the bash programs with the same names
# They take the paths to read from the pipe too, where nobody sees them.
_PIPED_INTO_CMDLET = re.compile(r"\|[\s&]*(ls|cat)\b", re.IGNORECASE)
_REMOTE = re.compile(r"[\\/]{2}")
_MAX_PATH = 4096
_MAX_NAME = 255
_PATH_MARK = re.compile(r"[/\\~.]")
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


def _scan(command: str) -> list[str] | None:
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
        elif char == "\\":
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


def _read_alike(command: str, parts: list[str]) -> bool:
    """Whether PowerShell and bash both run just these commands, with the same arguments."""
    if not _ALIKE.fullmatch(command) or _CUT.search(command) or _PIPED_INTO_CMDLET.search(command):
        return False
    # In quotes a program is only a text there, and with a backslash another file in bash.
    for program, *arguments in map(str.split, parts):
        if set(program) & set("'\"\\"):
            return False
        if program.casefold() in _CMDLETS and any(
            word.split(":")[0].casefold() not in _CMDLET_OPTIONS and not _LETTERS.fullmatch(word)
            for word in arguments
            if word.startswith("-")
        ):
            return False
    return True


def is_remote(path: str) -> bool:
    """Whether Windows would ask another machine about it, and tell it who the user is."""
    return _WINDOWS and _REMOTE.match(path) is not None


def split_as_posix(command: str) -> list[str] | None:
    """The simple commands of a line in a POSIX shell, or ``None`` when it is opaque.

    Enough to refuse something, not to release it: see ``split_commands``.
    """
    parts = _scan(command)
    if not parts:
        return None
    for part in parts:
        try:
            tokens = shlex.split(part)
        except ValueError:  # it ended in an escaped space
            return None
        words = tokens[assignment_count(tokens) :]
        if not words or words[0] in ("[", "[["):
            continue
        program = words[0]
        if program in _OPAQUE_WORDS or program.startswith("=") or any(c in program for c in "$*?["):
            return None
    return parts


def split_commands(command: str) -> list[str] | None:
    """Split a line into simple commands, or ``None`` when it is opaque or shells may differ."""
    parts = split_as_posix(command)
    if parts and _WINDOWS and not _read_alike(command, parts):
        return None
    return parts


def attached_values(word: str) -> list[str]:
    """What may be the value of a short option written together with it: ``-rf/etc/x``."""
    letters = re.match(r"-(?!-)\w*", word)
    if letters is None or len(word) > _MAX_PATH:
        return []
    # The value starts after one of the letters, or is a path after any other mark. Not every
    # end of the word: each is looked up on the disk, and a line may be made of thousands.
    first = max(2, letters.end() - _MAX_NAME)
    starts = {
        *range(first, letters.end() + 1),
        *(m.start() for m in [_PATH_MARK.search(word)] if m),
    }
    return [word[start:] for start in sorted(starts) if word[start:]]


def _path_candidates(token: str) -> list[str]:
    """Every substring of an argument that a program could read as a path."""
    return [token, *re.split(r"[=:]", token), *attached_values(token)]


def _names_a_store(token: str) -> bool:
    """Whether PowerShell may look outside the disk: ``env:`` and ``HKCU:`` are paths there."""
    return ":" in _DRIVE.sub("", token.strip("'\""))


def _stays_inside(candidate: str, root: Path) -> bool:
    if "$" in candidate or candidate.startswith(("~", "=")):  # zsh expands =cmd
        return False
    if is_remote(candidate) or (_WINDOWS and "[" in candidate):  # "[!a]" is "!" or "a" there
        return False
    segments = re.split(r"[\\/]", candidate)  # either separator: Windows takes both
    if any(s == ".." or (s.startswith(".") and glob.has_magic(s)) for s in segments):
        return False
    paths = [candidate]
    if glob.has_magic(candidate):
        # Never walk the disk: no recursive globs, nothing rooted outside the workspace.
        if "**" in candidate or (root / candidate).parts[: len(root.parts)] != root.parts:
            return False
        found = glob.glob(candidate, root_dir=root, include_hidden=True)
        if any(name.startswith("-") for name in found):  # it would be read as an option
            return False
        paths += found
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
            if literal[0].casefold() in _CMDLETS and any(map(_names_a_store, literal)):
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
