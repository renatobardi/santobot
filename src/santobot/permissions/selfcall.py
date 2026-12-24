"""Noticing that a command line runs SantoBot's own command line, which speaks to it as the person.

Best effort by nature: a name put together while the line runs, or a script written and then run,
gets through. Only a program position counts: as an argument of ``cd``, ``grep`` or ``pytest`` the
name is just a word.
"""

from __future__ import annotations

import itertools
import re
import shlex
from collections.abc import Iterator
from fnmatch import fnmatchcase

from santobot.permissions import shell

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
        "call",
        "command",
        "builtin",
        "coproc",
        ".",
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
        "wsl",
        "caffeinate",
        "arch",
        "watch",
        "script",
        "tmux",
    ]
)
_SHELLS = frozenset(["bash", "sh", "zsh", "dash", "ksh", "fish"])
# Options whose value is a name, which may well be ours, and not the program that is run.
_NAMING_OPTIONS = {
    "tmux": ("-s", "-n", "-t"),
    "sudo": ("-u", "-g", "-h", "-p", "-C", "-r", "-t", "-D"),
    "doas": ("-u", "-C"),
}
# Project runners, with the word after which comes what they run.
_RUNNERS = {
    "uv": "run",
    "uvx": None,
    "poetry": "run",
    "pipx": "run",
    "pdm": "run",
    "hatch": "run",
    "rye": "run",
    "conda": "run",
    "coverage": "run",
}
# Their arguments are a command line, as text.
_TEXT_RUNNERS = frozenset(["eval", "iex", "invoke-expression"])
_STARTERS = frozenset(["start", "start-process", "saps"])
_CARRIERS = frozenset(["cmd", "forfiles", "powershell", "pwsh"])
_PYTHON = re.compile(r"(python|pypy)[0-9.]*w?|py")
_INTERPRETER = re.compile(rf"{_PYTHON.pattern}|node|nodejs|ruby|perl|php|bun|deno|osascript")
_CODE_OPTION = re.compile(r"-[A-Za-z]*[ceEpr]|--eval")
# SantoBot in the code given to an interpreter: imported, or named in a string as a module or as
# the program to run.
_IN_CODE = re.compile(
    r"\b(import|from)\b[^;\n'\"]*(?<![\w.])santobot\b"
    r"|['\"](santobot(\.[\w.]+)?|([^'\"\s]*[/\\])?santobot(\.exe)?)['\"\s]"
)
_MODULE = re.compile(r"santobot(\.[\w.]+)?")
# What an argument must look like to be SantoBot when it may only be some option's value.
_RUN_AS_SANTOBOT = re.compile(r"([\w-]+:|.*/(bin|scripts)/)?santobot(\.exe)?([@=<>~].*)?")
# For a line that cannot be split into words: its name as a program, anywhere.
_NAMED = re.compile(
    r"(?<![\w.-])santobot(\.exe)?(?![\w./\\-])|(?<![\w-])-[a-z]*m\s*santobot(?![\w-])"
)


def calls_santobot(line: str) -> bool:
    """Whether the command line runs SantoBot."""
    # As a POSIX shell reads it, with the backslashes of a Windows path, and without the carets of
    # cmd and the backticks of PowerShell, which may sit inside a name.
    readings = {line, line.replace("\\", "/")}
    readings |= {reading.replace("^", "").replace("`", "") for reading in readings}
    # And PowerShell's curly quotes, which may sit there too, and its script blocks.
    readings |= {re.sub("[\u2018-\u201e]", "", reading) for reading in readings}
    if shell._WINDOWS:
        readings |= {re.sub("[{}]", ";", reading) for reading in readings}
    return any(map(_line_runs, readings))


def _line_runs(line: str) -> bool:
    lexer = shlex.shlex(line, posix=True, punctuation_chars=_SEPARATORS)
    lexer.whitespace, lexer.whitespace_split, lexer.commenters = " \t\r", True, ""
    try:
        tokens = list(lexer)
    except ValueError:  # where each command starts cannot be told
        return _NAMED.search(line.casefold()) is not None
    fed = "<<" in tokens and any(_INTERPRETER.fullmatch(_name(token)) for token in tokens)
    if fed and _IN_CODE.search(line):  # a here-document is an interpreter's code
        return True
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
    return re.sub(r"\.(exe|cmd|bat)$", "", re.split(r"[@=<>~]", base)[0])


def _command_runs(words: list[str]) -> bool:
    """Whether one simple command runs SantoBot, itself or through what it was given."""
    while words and (words[0] in _KEYWORDS or _ASSIGNMENT_OR_NUMBER.fullmatch(words[0])):
        words = words[1:]
    if not words:
        return False
    program, arguments = _name(words[0].removeprefix("@")), words[1:]
    lowered = [word.casefold() for word in arguments]
    if program == "santobot" or _may_expand_to_santobot(program) or _runs_the_module(arguments):
        return True
    if _INTERPRETER.fullmatch(program) and any(
        _CODE_OPTION.fullmatch(word) and (_IN_CODE.search(code) or _line_runs(code))
        for word, code in itertools.pairwise(arguments)
    ):
        return True
    if _PYTHON.fullmatch(program):
        return _python_runs(arguments)
    if program in _TEXT_RUNNERS:
        return _line_runs(" ".join(arguments))
    if program in _SHELLS:
        for index, word in enumerate(lowered[:-1]):
            if re.fullmatch(r"-[a-z]*c", word):
                return _line_runs(arguments[index + 1])
    if program in _CARRIERS:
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
    if program in _STARTERS:
        return any(_name(word) == "santobot" for word in arguments)
    if named := _NAMING_OPTIONS.get(program):
        pairs = itertools.pairwise(["", *arguments])
        arguments = [word for before, word in pairs if before not in named]
    if program == "tmux":  # its subcommand comes first
        return _carried_runs(arguments[1:])
    if program == "ssh":  # the machine comes first, and then the command
        return any(_carried_runs(start[1:]) for start in _starts(arguments))
    if program in _WRAPPERS | _SHELLS | _CARRIERS:
        return _carried_runs(arguments)
    return False


def _may_expand_to_santobot(program: str) -> bool:
    """Whether a glob or a brace expansion in the program's place may stand for it."""
    pattern = re.sub(r"\{[^}]*\}", "*", program)
    return bool(set(pattern) & set("*?[")) and fnmatchcase("santobot", pattern)


def _runs_the_module(arguments: list[str]) -> bool:
    """``-m santobot``, whatever program is given it."""
    return any(
        (found := re.fullmatch(r"-[A-Za-z]*?m(santobot.*)?", word))
        and _MODULE.fullmatch(found[1] or following)
        for word, following in itertools.pairwise([*arguments, ""])
    )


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
