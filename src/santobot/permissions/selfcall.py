"""Noticing that a command line runs SantoBot's own command line, which speaks to it as the person.

Best effort by nature: a name put together while the line runs, or a script written and then run,
gets through. Only a program position counts: as an argument of ``cd``, ``grep`` or ``pytest`` the
name is just a word.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from fnmatch import fnmatchcase

_SEPARATORS = "();<>|&\n`"
# Words that come before the program without being it.
_KEYWORDS = frozenset(
    [
        "if",
        "then",
        "elif",
        "else",
        "do",
        "while",
        "until",
        "time",
        "!",
        "{",
        "}",
        "exec",
        "eval",
        "command",
        "builtin",
        "coproc",
    ]
)
_ASSIGNMENT_OR_NUMBER = re.compile(r"[A-Za-z_]\w*\+?=(?!=).*|[0-9.]+[smhd]?")
# Programs that run what their arguments say.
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
    ]
)
_SHELLS = frozenset(["bash", "sh", "zsh", "dash", "ksh", "fish"])
# Project runners, with the word after which comes what they run.
_RUNNERS = {
    "uv": "run",
    "uvx": None,
    "poetry": "run",
    "pipx": "run",
    "pdm": "run",
    "hatch": "run",
    "rye": "run",
}
_PYTHON = re.compile(r"python[0-9.]*w?|py")
_MODULE = re.compile(r"santobot(\.[\w.]+)?")
# What an argument must look like to be SantoBot when it may only be some option's value.
_RUN_AS_SANTOBOT = re.compile(r"([\w-]+:|.*/(bin|scripts)/)?santobot(\.exe)?([@=<>~].*)?")
# For a line that cannot be split into words: its name as a program, anywhere.
_NAMED = re.compile(
    r"(?<![\w.-])santobot(\.exe)?(?![\w./\\-])|(?<![\w-])-[a-z]*m\s*santobot(?![\w-])"
)


def calls_santobot(line: str) -> bool:
    """Whether the command line runs SantoBot."""
    # As a POSIX shell reads it, and with the backslashes of a Windows path.
    return any(_line_runs(reading) for reading in {line, line.replace("\\", "/")})


def _line_runs(line: str) -> bool:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:  # where each command starts cannot be told
        return _NAMED.search(line.casefold()) is not None
    words: list[str] = []
    redirected = False
    for token in [*tokens, ";"]:
        if token and set(token) <= set(_SEPARATORS):
            if set(token) & set("<>") and "(" not in token:
                redirected = True  # the next word names a file, not a program
                continue
            if _command_runs(words):
                return True
            words, redirected = [], False
        elif redirected:
            redirected = False
        else:
            # A substitution inside quotes runs too.
            inner = re.sub(r"\$\(|[`)]", "\n", token)
            if inner != token and ("$(" in token or "`" in token) and _line_runs(inner):
                return True
            words.append(token)
    return False


def _name(word: str) -> str:
    """The program a word stands for: no folder, extension, version or environment."""
    base = re.sub(r"^[\w-]+:", "", word.rsplit("/", 1)[-1].casefold())
    return re.split(r"[@=<>~]", base)[0].removesuffix(".exe")


def _command_runs(words: list[str]) -> bool:
    """Whether one simple command runs SantoBot, itself or through what it was given."""
    while words and (words[0] in _KEYWORDS or _ASSIGNMENT_OR_NUMBER.fullmatch(words[0])):
        words = words[1:]
    if not words:
        return False
    program, arguments = _name(words[0]), words[1:]
    lowered = [word.casefold() for word in arguments]
    # A glob may stand for the program.
    if program == "santobot" or (set(program) & set("*?[") and fnmatchcase("santobot", program)):
        return True
    if _PYTHON.fullmatch(program):
        return _python_runs(arguments)
    if program in _SHELLS:
        for index, word in enumerate(lowered[:-1]):
            if re.fullmatch(r"-[a-z]*c", word):
                return _line_runs(arguments[index + 1])
    if program in ("cmd", "powershell", "pwsh"):
        for index, word in enumerate(lowered):
            if word in ("/c", "/k", "-c", "-command"):
                return _line_runs(" ".join(arguments[index + 1 :]))
    if program in _RUNNERS:
        after = _RUNNERS[program]
        if after is not None:
            if after not in arguments:
                return False
            arguments = arguments[arguments.index(after) + 1 :]
        return _carried_runs(arguments)
    if program == "find":
        return any(
            _command_runs(arguments[index + 1 :])
            for index, word in enumerate(lowered)
            if word in ("-exec", "-execdir", "-ok", "-okdir")
        )
    if program == "start":
        return any(_name(word) == "santobot" for word in arguments)
    if program in _WRAPPERS | _SHELLS | {"cmd", "powershell", "pwsh"}:
        return _carried_runs(arguments)
    return False


def _python_runs(arguments: list[str]) -> bool:
    for index, word in enumerate(arguments):
        if found := re.fullmatch(r"-[A-Za-z]*?m(.*)", word):
            module, *rest = (
                [found[1], *arguments[index + 1 :]] if found[1] else arguments[index + 1 :]
            )
            return bool(_MODULE.fullmatch(module)) or _command_runs([module, *rest])
        if not word.startswith("-"):  # the script
            return _RUN_AS_SANTOBOT.fullmatch(word.casefold()) is not None
    return False


def _carried_runs(arguments: list[str]) -> bool:
    """Whether what a wrapper or runner was given runs SantoBot."""
    if any(" " in word and _line_runs(word) for word in arguments):  # a whole command line
        return True
    return any(map(_command_runs, _starts(arguments)))


def _starts(arguments: list[str]) -> Iterator[list[str]]:
    """Where the command that was passed on may begin, after the options of whoever passes it."""
    option = False
    for index, word in enumerate(arguments):
        if word.startswith("-") or _ASSIGNMENT_OR_NUMBER.fullmatch(word):
            option = word.startswith("-")
            continue
        yield arguments[index:]
        # After an option, this word may have been its value and the next one the program.
        following = arguments[index + 1 : index + 2]
        if (
            option
            and following
            and not following[0].startswith("-")
            and ("/" not in following[0] or _RUN_AS_SANTOBOT.fullmatch(following[0].casefold()))
        ):
            yield arguments[index + 1 :]
        return
