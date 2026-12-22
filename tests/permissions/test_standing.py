from __future__ import annotations

import pytest

from santobot.permissions.rules import Action, RuleKind, narrowest_rule, parse_rule


@pytest.mark.parametrize(
    ("kind", "target", "rule"),
    [
        (RuleKind.EXEC, "git status", "Exec(git status)"),
        (RuleKind.EXEC, "git status --short", "Exec(git status)"),
        (RuleKind.EXEC, "pytest", "Exec(pytest)"),
        # No subcommand to stop at: only this very command, never the whole program.
        (RuleKind.EXEC, "pytest tests/test_a.py", "Exec(pytest tests/test_a.py)"),
        (RuleKind.EXEC, "rm -rf build", "Exec(rm -rf build)"),
        (RuleKind.EXEC, "python 'my script.py'", "Exec(python 'my script.py')"),
        (RuleKind.BROWSER, "https://www.example.com/a?b=c", "Browser(domain:www.example.com)"),
        (RuleKind.FETCH, "https://api.example.com/v1", "Fetch(domain:api.example.com)"),
        (RuleKind.APP, "com.apple.TextEdit", "App(com.apple.TextEdit)"),
        (RuleKind.READ, "/work/notes.md", "Read(/work/notes.md)"),
        (RuleKind.WRITE, "/work/notes.md", "Write(/work/notes.md)"),
        # A tool is written bare, as Devin writes it.
        (
            RuleKind.MCP,
            "mcp__santobot__santo_memory_remember",
            "mcp__santobot__santo_memory_remember",
        ),
    ],
)
def test_the_rule_covers_no_more_than_was_asked(kind: RuleKind, target: str, rule: str) -> None:
    found = narrowest_rule(Action(kind, target))
    assert found is not None and found.text == rule
    assert parse_rule(found.text) == found  # what is offered can be stored


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        (RuleKind.EXEC, "git status && rm -rf /"),  # two commands: one rule cannot name both
        (RuleKind.EXEC, "ls *.py"),  # a wildcard in a rule means something else
        (RuleKind.EXEC, "echo 'unclosed"),
        (RuleKind.EXEC, ""),
        (RuleKind.BROWSER, "not a url"),
        (RuleKind.FETCH, "file:///etc/passwd"),
        (RuleKind.READ, "/work/*.md"),
        (RuleKind.MCP, "mcp__*"),
    ],
)
def test_nothing_is_offered_when_no_narrow_rule_exists(kind: RuleKind, target: str) -> None:
    assert narrowest_rule(Action(kind, target)) is None
