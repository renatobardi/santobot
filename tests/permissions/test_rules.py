from __future__ import annotations

import sys
from pathlib import Path

import pytest

from santobot.permissions.rules import (
    Action,
    Rule,
    RuleKind,
    RuleSyntaxError,
    narrowest_rule,
    parse_rule,
    rule_blocks,
    rule_matches,
)


def matches(rule: str, kind: RuleKind, target: str, workspace: Path | None = None) -> bool:
    return rule_matches(parse_rule(rule), Action(kind, target), workspace=workspace)


def blocks(rule: str, kind: RuleKind, target: str, workspace: Path | None = None) -> bool:
    return rule_blocks(parse_rule(rule), Action(kind, target), workspace=workspace)


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


@pytest.mark.parametrize(
    "text",
    [
        "Exec(touch)",
        "Exec(gh workflow)",
        "Write(/private/tmp)",
        "Write(~/.codeium/windsurf/memories)",
        "Read(**/secret.txt)",
        "Fetch(domain:htmx.org)",
        "Browser(domain:example.com)",
        "App(Safari)",
        "mcp__atlassian__*",
        "Mcp(other)",
        'Exec(echo ")")',
    ],
)
def test_parse_round_trips(text: str) -> None:
    assert parse_rule(text).text == text


def test_bare_mcp_is_mcp_kind() -> None:
    assert parse_rule("mcp__atlassian__*") == Rule(RuleKind.MCP, "mcp__atlassian__*")


@pytest.mark.parametrize(
    "text",
    [
        "",
        "Exec",
        "Exec()",
        "Exec(   )",
        "Exec(ls",
        "exec(ls)",
        "Delete(x)",
        "read",
        'Exec(echo "a)',
        "Exec(rm*)",
        "Exec(git * log)",
        "Fetch(https://example.com)",
        "Fetch(domain:)",
        "Fetch(domain:exa mple.com)",
        "mcp__a(b)",
    ],
)
def test_parse_rejects(text: str) -> None:
    with pytest.raises(RuleSyntaxError):
        parse_rule(text)


def test_kind_must_match(ws: Path) -> None:
    assert not matches("Read(a)", RuleKind.WRITE, "a", ws)
    assert not blocks("Read(a)", RuleKind.WRITE, "a", ws)


# --- paths ---


def test_literal_path_has_directory_semantics(ws: Path) -> None:
    assert matches("Write(src)", RuleKind.WRITE, "src", ws)
    assert matches("Write(src)", RuleKind.WRITE, str(ws / "src/a/b.py"), ws)
    assert not matches("Write(src)", RuleKind.WRITE, "src2/a.py", ws)


def test_dotdot_cannot_escape(ws: Path) -> None:
    assert not matches("Write(src)", RuleKind.WRITE, "src/../other", ws)
    assert not matches(f"Write({ws})", RuleKind.WRITE, "../outside", ws)


def test_symlink_cannot_escape(ws: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (ws / "link").symlink_to(tmp_path / "out")
    assert not matches(f"Write({ws})", RuleKind.WRITE, "link/x", ws)
    # `..` after a symlink is physical, not lexical; except on Windows, which removes the
    # `..` before it ever looks at the link, so there the name really is ws/x.
    assert matches(f"Write({ws})", RuleKind.WRITE, "link/../x", ws) is (sys.platform == "win32")


def test_symlinked_pattern_is_resolved(ws: Path, tmp_path: Path) -> None:
    (tmp_path / "real").mkdir()
    (tmp_path / "alias").symlink_to(tmp_path / "real")
    assert matches(f"Write({tmp_path}/real)", RuleKind.WRITE, f"{tmp_path}/alias/x", ws)


def test_deny_matches_lexical_or_resolved(ws: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (ws / "link").symlink_to(tmp_path / "out")
    assert blocks("Write(link)", RuleKind.WRITE, "link/x", ws)
    assert blocks(f"Write({tmp_path}/out)", RuleKind.WRITE, "link/x", ws)


def test_tilde(ws: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for variable in ("HOME", "USERPROFILE"):  # the second is where Windows looks
        monkeypatch.setenv(variable, str(tmp_path / "home"))
    assert matches("Write(~/notes)", RuleKind.WRITE, f"{tmp_path}/home/notes/a", ws)
    assert matches(f"Read({tmp_path}/home)", RuleKind.READ, "~/a", ws)


@pytest.mark.parametrize(
    ("pattern", "target", "expected"),
    [
        ("*.py", "a.py", True),
        ("*.py", "d/a.py", False),
        ("**/secret.txt", "secret.txt", True),
        ("**/secret.txt", "a/b/secret.txt", True),
        ("**/secret.txt", "a/b/secret.txtx", False),
        ("a/**/z", "a/z", True),
        ("a/**/z", "a/b/c/z", True),
        ("a/?.txt", "a/b.txt", True),
        ("a/?.txt", "a/bc.txt", False),
        ("a/[1].txt", "a/1.txt", False),
        ("*.py", "A.PY", False),
    ],
)
def test_globs(ws: Path, pattern: str, target: str, expected: bool) -> None:
    assert matches(f"Read({pattern})", RuleKind.READ, target, ws) is expected


@pytest.mark.skipif(sys.platform == "win32", reason="Windows allows no * in a name")
def test_workspace_glob_characters_are_literal(tmp_path: Path) -> None:
    root = tmp_path / "w*"
    root.mkdir()
    assert not matches("Read(a)", RuleKind.READ, f"{tmp_path}/wx/a", root)


@pytest.mark.parametrize(
    ("rule", "target"),
    [
        ("Read(**/secret.txt)", "/elsewhere/secret.txt"),
        ("Read(**/secret.txt)", "SECRET.TXT"),
        ("Read(**/secrets)", "a/secrets/key"),
        ("Read(x)", "bad\x00path"),
    ],
)
def test_deny_is_broader(ws: Path, rule: str, target: str) -> None:
    assert blocks(rule, RuleKind.READ, target, ws)


def test_unresolvable_never_allows(ws: Path) -> None:
    assert not matches("Read(**)", RuleKind.READ, "bad\x00path", ws)
    assert not matches("Read(a)", RuleKind.READ, "a", None)
    assert not matches("Read(**)", RuleKind.READ, "", ws)


# --- exec ---


@pytest.mark.parametrize(
    ("pattern", "command", "expected"),
    [
        ("gh workflow", "gh workflow run x", True),
        ("gh workflow", "gh workflow", True),
        ("gh workflow", "gh workflowx", False),
        ("gh workflow", "gh pr list", False),
        ("gh workflow", "'gh workflow'", False),
        ("touch", "FOO=1 touch a", False),
        ("FOO=1 touch", "FOO=1 touch a", True),
        ("touch", "/usr/bin/touch a", False),
        ("touch", "touch a; rm b", False),
        ("touch", "touch $(rm b)", False),
        ("git *", "git log", True),
        ("*", "anything $(at all)", True),
    ],
)
def test_exec(pattern: str, command: str, expected: bool) -> None:
    assert matches(f"Exec({pattern})", RuleKind.EXEC, command) is expected


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf x",
        "FOO=1 rm x",
        "/bin/rm x",
        "RM x",
        "\\rm x",
        "r''m x",
        "ls; rm x",
        'ls && "rm" x',
        "echo $(rm x)",
        "echo `rm x`",
        "bash -c 'rm x'",
        "sudo rm x",
        "find . | xargs rm",
        "if true; then rm x; fi",
        "echo 'oops; rm x",
    ],
)
def test_exec_deny_fails_closed(command: str) -> None:
    assert blocks("Exec(rm)", RuleKind.EXEC, command)


@pytest.mark.parametrize("command", ["ls rm", "rmdir x", "git commit -m rm", "echo 'a; rm'"])
def test_exec_deny_no_false_positive(command: str) -> None:
    assert not blocks("Exec(rm)", RuleKind.EXEC, command)


@pytest.mark.parametrize("command", ["git -C . fetch", "git -c a=b fetch -f", "git fetch"])
def test_exec_deny_sees_past_global_options(command: str) -> None:
    assert blocks("Exec(git fetch)", RuleKind.EXEC, command)


def test_exec_deny_subcommand_only() -> None:
    assert not blocks("Exec(git fetch)", RuleKind.EXEC, "git log fetch")


# --- fetch / browser ---


@pytest.mark.parametrize("kind", [RuleKind.FETCH, RuleKind.BROWSER])
@pytest.mark.parametrize(
    "target",
    [
        "example.com",
        "EXAMPLE.com.",
        "https://example.com/path",
        "http://api.example.com:8080/x",
        "example.com:443",
        "https://user:pw@example.com/",
    ],
)
def test_domain_match(kind: RuleKind, target: str) -> None:
    assert matches(f"{kind}(domain:example.com)", kind, target)


@pytest.mark.parametrize(
    "target",
    [
        "https://example.com.evil.net",
        "https://evil.net/?u=example.com",
        "https://example.com@evil.net/",
        "https://evil.net#@example.com",
        "https://evil.net\\@example.com/",
        "https://evilexample.com",
        "https://ex\u0430mple.com",
        "https://example.com\u3002evil.net",
        "https://evil.net%2F.example.com",
        " https://example.com",
        "https://exa\tmple.com",
        "file://example.com/etc/passwd",
        "javascript:alert(1)//.example.com",
        "https:////example.com",
        "",
    ],
)
def test_domain_not_fooled(target: str) -> None:
    assert not matches("Fetch(domain:example.com)", RuleKind.FETCH, target)


def test_domain_star_needs_a_host() -> None:
    assert matches("Fetch(domain:*)", RuleKind.FETCH, "https://a.b")
    assert not matches("Fetch(domain:*)", RuleKind.FETCH, "file:///etc/passwd")


def test_domain_deny_fails_closed_on_unreadable_host() -> None:
    assert blocks("Fetch(domain:evil.net)", RuleKind.FETCH, "https://evil.net\\@example.com/")
    assert blocks("Fetch(domain:evil.net)", RuleKind.FETCH, "https://a.evil.net/")
    assert not blocks("Fetch(domain:evil.net)", RuleKind.FETCH, "https://example.com/")


# --- app / mcp ---


def test_app() -> None:
    assert matches("App(Safari)", RuleKind.APP, "safari")
    assert not matches("App(Safari)", RuleKind.APP, "Safari Preview")
    assert matches("App(*)", RuleKind.APP, "anything")
    assert blocks("App(Safari)", RuleKind.APP, "/Applications/Safari.app")


def test_mcp() -> None:
    assert matches("mcp__atlassian__*", RuleKind.MCP, "mcp__atlassian__search")
    assert not matches("mcp__atlassian__*", RuleKind.MCP, "mcp__Atlassian__search")
    assert blocks("mcp__atlassian__*", RuleKind.MCP, "mcp__Atlassian__search")


# --- an application goes by several names -----------------------------------------------------


def named(target: str, *aliases: str) -> Action:
    return Action(RuleKind.APP, target, aliases)


TEXTEDIT = named("com.apple.TextEdit", "TextEdit", "com.apple.TextEdit", "Editor de Texto")


@pytest.mark.parametrize(
    "rule",
    [
        "App(com.apple.TextEdit)",
        "App(TextEdit)",
        "App(textedit.app)",
        "App(Editor de Texto)",
        "App(/Applications/TextEdit.app)",
    ],
)
def test_a_deny_or_ask_rule_matches_any_name_of_the_app(rule: str) -> None:
    assert rule_blocks(parse_rule(rule), TEXTEDIT)


def test_a_deny_rule_for_another_app_does_not_match() -> None:
    assert not rule_blocks(parse_rule("App(Notes)"), TEXTEDIT)


@pytest.mark.parametrize("rule", ["App(TextEdit)", "App(Editor de Texto)"])
def test_allow_does_not_get_wider_with_the_other_names(rule: str) -> None:
    assert not rule_matches(parse_rule(rule), TEXTEDIT)
    assert rule_matches(parse_rule("App(com.apple.TextEdit)"), TEXTEDIT)


def test_names_do_not_change_what_an_action_is() -> None:
    assert Action(RuleKind.APP, "com.apple.TextEdit") == TEXTEDIT


# --- launching is not controlling ---------------------------------------------------------------


def opening(target: str, *aliases: str) -> Action:
    return Action(RuleKind.OPEN, target, aliases)


def test_an_open_rule_is_understood() -> None:
    assert parse_rule("Open(com.apple.Notes)").text == "Open(com.apple.Notes)"


@pytest.mark.parametrize("rule", ["Open(com.apple.Notes)", "Open(*)"])
def test_open_allows_launching_and_nothing_else(rule: str) -> None:
    assert rule_matches(parse_rule(rule), opening("com.apple.Notes"))
    assert not rule_matches(parse_rule(rule), Action(RuleKind.APP, "com.apple.Notes"))
    assert not rule_blocks(parse_rule(rule), Action(RuleKind.APP, "com.apple.Notes"))


@pytest.mark.parametrize("rule", ["App(com.apple.Notes)", "App(*)"])
def test_allowing_control_never_allows_launching(rule: str) -> None:
    assert not rule_matches(parse_rule(rule), opening("com.apple.Notes"))


@pytest.mark.parametrize("rule", ["App(Notes)", "Open(Notes)", "App(*)"])
def test_denying_the_app_or_its_launch_blocks_launching(rule: str) -> None:
    assert rule_blocks(parse_rule(rule), opening("com.apple.Notes", "Notes"))


def test_the_standing_rule_of_a_launch_is_an_open_rule() -> None:
    rule = narrowest_rule(opening("com.apple.Notes", "Notes"))
    assert rule is not None and rule.text == "Open(com.apple.Notes)"
