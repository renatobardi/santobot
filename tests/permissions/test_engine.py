from __future__ import annotations

from pathlib import Path

import pytest

from santobot.permissions.engine import AgentPolicy, Decision, Effect, decide, effective_table
from santobot.permissions.modes import PermissionMode as M
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import Action, Rule, parse_rule
from santobot.permissions.rules import RuleKind as K


def r(*texts: str) -> tuple[Rule, ...]:
    return tuple(parse_rule(t) for t in texts)


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    root.mkdir()
    return root


def agent(
    ws: Path,
    mode: M = M.ASK,
    categories: tuple[str, ...] = (),
    allow: tuple[str, ...] = (),
    ask: tuple[str, ...] = (),
    deny: tuple[str, ...] = (),
) -> AgentPolicy:
    return AgentPolicy(mode, ws, frozenset(categories), r(*allow), r(*ask), r(*deny))


TOUCH = Action(K.EXEC, "touch a")


def check(d: Decision, effect: Effect, org: bool = False) -> None:
    assert (d.effect, d.org) == (effect, org), d
    assert d.reason


# precedence, one per line


def test_01_org_deny_beats_everything(ws: Path) -> None:
    a = agent(ws, M.FULL, allow=("Exec(touch)",), deny=("Exec(touch)",))
    org = OrgPolicy(allow=r("Exec(touch)"), ask=r("Exec(touch)"), deny=r("Exec(touch)"))
    d = decide(TOUCH, a, org, asked_by_provider=True)
    check(d, Effect.DENY, org=True)
    assert d.rule == "Exec(touch)"


def test_02_agent_deny_beats_org_ask(ws: Path) -> None:
    a = agent(ws, M.FULL, deny=("Exec(touch)",))
    check(decide(TOUCH, a, OrgPolicy(ask=r("Exec(touch)")), asked_by_provider=True), Effect.DENY)


def test_03_org_ask_beats_full_and_allows(ws: Path) -> None:
    a = agent(ws, M.FULL, allow=("Exec(touch)",))
    org = OrgPolicy(allow=r("Exec(touch)"), ask=r("Exec(touch)"))
    check(decide(TOUCH, a, org), Effect.ASK, org=True)


@pytest.mark.parametrize("mode", [M.FULL, M.FULL_SANDBOX])
def test_04_provider_asking_in_bypass_is_org(ws: Path, mode: M) -> None:
    a = agent(ws, mode, allow=("Exec(touch)",))
    check(decide(TOUCH, a, OrgPolicy(), asked_by_provider=True), Effect.ASK, org=True)


@pytest.mark.parametrize("mode", [M.FULL, M.FULL_SANDBOX])
def test_04a_provider_asking_in_bypass_for_an_agent_ask_rule_is_not_blamed_on_org(
    ws: Path, mode: M
) -> None:
    # The agent's ask rules are mirrored into Devin's config, so Devin asks because of them.
    a = agent(ws, mode, ask=("Exec(touch)",), allow=("Exec(touch)",))
    d = decide(TOUCH, a, OrgPolicy(), asked_by_provider=True)
    check(d, Effect.ASK, org=False)
    assert d.rule == "Exec(touch)"


def test_04b_provider_asking_outside_bypass(ws: Path) -> None:
    a = agent(ws, allow=("Exec(touch)",))
    check(decide(TOUCH, a, OrgPolicy(), asked_by_provider=True), Effect.ALLOW)


def test_05_agent_ask_beats_full(ws: Path) -> None:
    check(decide(TOUCH, agent(ws, M.FULL, ask=("Exec(touch)",)), OrgPolicy()), Effect.ASK)


@pytest.mark.parametrize("mode", [M.FULL, M.FULL_SANDBOX])
def test_06_full_allows(ws: Path, mode: M) -> None:
    check(decide(Action(K.EXEC, "echo $(x) > y"), agent(ws, mode), OrgPolicy()), Effect.ALLOW)


def test_06b_full_forbidden_by_org_does_not_allow(ws: Path) -> None:
    check(decide(TOUCH, agent(ws, M.FULL), OrgPolicy(allows_full=False)), Effect.ASK)


def test_07_agent_allow_and_category(ws: Path) -> None:
    check(decide(TOUCH, agent(ws, allow=("Exec(touch)",)), OrgPolicy()), Effect.ALLOW)
    a = agent(ws, categories=("workspace_read", "bogus"))
    check(decide(Action(K.READ, "x"), a, OrgPolicy()), Effect.ALLOW)


def test_08_org_allow(ws: Path) -> None:
    d = decide(TOUCH, agent(ws), OrgPolicy(allow=r("Exec(touch)")))
    check(d, Effect.ALLOW, org=True)
    assert d.rule == "Exec(touch)"


@pytest.mark.parametrize("mode", [M.ACCEPT_EDITS, M.SMART])
def test_09_edit_in_workspace(ws: Path, mode: M) -> None:
    check(decide(Action(K.WRITE, "src/a"), agent(ws, mode), OrgPolicy()), Effect.ALLOW)
    for target in ("../a", "/etc/hosts", ".git/hooks/pre-commit", ".GIT/config", ".devin/x"):
        check(decide(Action(K.WRITE, target), agent(ws, mode), OrgPolicy()), Effect.ASK)
    check(decide(TOUCH, agent(ws, mode), OrgPolicy()), Effect.ASK)


def test_09b_deny_beats_edit(ws: Path) -> None:
    a = agent(ws, M.ACCEPT_EDITS, deny=("Write(**/.env)",))
    check(decide(Action(K.WRITE, "a/.env"), a, OrgPolicy()), Effect.DENY)


def test_10_default_ask(ws: Path) -> None:
    check(decide(Action(K.WRITE, "a"), agent(ws), OrgPolicy()), Effect.ASK)
    check(decide(TOUCH, agent(ws), OrgPolicy()), Effect.ASK)


# compound commands


def test_every_part_must_be_allowed(ws: Path) -> None:
    a = agent(ws, categories=("shell_read",), allow=("Exec(touch)",))
    check(decide(Action(K.EXEC, "touch a && ls"), a, OrgPolicy()), Effect.ALLOW)
    check(decide(Action(K.EXEC, "touch a && rm b"), a, OrgPolicy()), Effect.ASK)
    check(decide(Action(K.EXEC, "touch a > b"), a, OrgPolicy()), Effect.ASK)
    check(decide(Action(K.EXEC, "touch $(rm b)"), a, OrgPolicy()), Effect.ASK)


def test_parts_may_be_covered_by_different_sources(ws: Path) -> None:
    a = agent(ws, allow=("Exec(touch)",))
    org = OrgPolicy(allow=r("Exec(mkdir)"))
    check(decide(Action(K.EXEC, "mkdir d; touch d/a"), a, org), Effect.ALLOW, org=True)


def test_star_allow_still_refuses_opaque(ws: Path) -> None:
    check(decide(Action(K.EXEC, "a > b"), agent(ws, allow=("Exec(*)",)), OrgPolicy()), Effect.ASK)


@pytest.mark.parametrize("command", ["ls && rm x", "echo $(rm x)", "ls > rm"])
def test_deny_any_part_or_opaque_word(ws: Path, command: str) -> None:
    a = agent(ws, M.FULL, deny=("Exec(rm)",))
    check(decide(Action(K.EXEC, command), a, OrgPolicy()), Effect.DENY)


# protected files reached through the shell


@pytest.mark.parametrize(
    "command",
    ["cat secret.txt", "head 'a/secret.txt'", "git show HEAD:secret.txt", "cat<secret.txt"],
)
def test_read_deny_applies_to_shell_arguments(ws: Path, command: str) -> None:
    a = agent(ws, M.FULL)
    org = OrgPolicy(deny=r("Read(**/secret.txt)"))
    check(decide(Action(K.EXEC, command), a, org), Effect.DENY, org=True)


@pytest.mark.parametrize("command", ["grep -r key .", "cat sec*", "git diff"])
def test_content_readers_not_auto_allowed_with_read_rules(ws: Path, command: str) -> None:
    (ws / ".git").write_text("gitdir: /elsewhere\n")
    a = agent(ws, categories=("shell_read",))
    action = Action(K.EXEC, command)
    check(decide(action, a, OrgPolicy()), Effect.ALLOW)
    assert decide(action, a, OrgPolicy(deny=r("Read(**/secret.txt)"))).effect is Effect.ASK


def test_listing_still_allowed_with_read_rules(ws: Path) -> None:
    a = agent(ws, categories=("shell_read",))
    org = OrgPolicy(deny=r("Read(**/secret.txt)"))
    check(decide(Action(K.EXEC, "ls -la"), a, org), Effect.ALLOW)


def test_write_rules_make_shell_ask(ws: Path) -> None:
    a = agent(ws, M.FULL, deny=("Write(protected)",))
    check(decide(Action(K.EXEC, "touch protected/a"), a, OrgPolicy()), Effect.ASK)


# table


def test_table_defaults(ws: Path) -> None:
    rows = {
        row.label: row.effect
        for row in effective_table(agent(ws, categories=("workspace_read",)), OrgPolicy())
    }
    assert rows == {
        "Ler arquivos da pasta de trabalho": Effect.ALLOW,
        "Shell de leitura": Effect.ASK,
        "Build e testes": Effect.ASK,
        "Ler dados do SantoBot": Effect.ASK,
        "Editar arquivos na pasta de trabalho": Effect.ASK,
        "Modo total": Effect.ASK,
    }


def test_table_rules_and_org(ws: Path) -> None:
    a = agent(ws, M.ACCEPT_EDITS, allow=("Exec(a)",), ask=("Exec(b)",), deny=("Exec(c)",))
    org = OrgPolicy(allow=r("Exec(d)"), ask=r("Exec(e)"), deny=r("Exec(f)"), allows_full=False)
    rows = {row.label: (row.effect, row.source) for row in effective_table(a, org)}
    assert rows["Modo total"] == (Effect.DENY, "organização")
    assert rows["Editar arquivos na pasta de trabalho"] == (Effect.ALLOW, "modo")
    expected = {
        "a": (Effect.ALLOW, "agente"),
        "b": (Effect.ASK, "agente"),
        "c": (Effect.DENY, "agente"),
        "d": (Effect.ALLOW, "organização"),
        "e": (Effect.ASK, "organização"),
        "f": (Effect.DENY, "organização"),
    }
    for name, value in expected.items():
        assert rows[f"Exec({name})"] == value


def test_table_full(ws: Path) -> None:
    rows = effective_table(agent(ws, M.FULL), OrgPolicy())
    assert {row.effect for row in rows} == {Effect.ALLOW}


@pytest.mark.parametrize(
    "command",
    ["cat sec?et.txt", "cat *.txt", "cat $SANTO_TEST_DIR/secret.txt"],
)
def test_read_deny_sees_through_globs_and_variables(
    ws: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    (ws / "secret.txt").write_text("x")
    monkeypatch.setenv("SANTO_TEST_DIR", str(ws))
    org = OrgPolicy(deny=r("Read(**/secret.txt)"))
    check(decide(Action(K.EXEC, command), agent(ws, M.FULL), org), Effect.DENY, org=True)


@pytest.mark.parametrize(
    "command",
    [
        "cd /etc && cat passwd",
        "pushd / ; ls etc",
        "ln -s /etc x && cat x/passwd",
        "cp -R link x; cat x/passwd",
        "mv link x; cat x/passwd",
        "export PATH=. && ls",
    ],
)
def test_category_void_when_the_line_redirects_paths(ws: Path, command: str) -> None:
    rules = ("Exec(cd)", "Exec(pushd)", "Exec(ln)", "Exec(cp)", "Exec(mv)", "Exec(export)")
    a = agent(ws, categories=("shell_read",), allow=rules)
    check(decide(Action(K.EXEC, command), a, OrgPolicy()), Effect.ASK)


@pytest.mark.parametrize("target", [".git./hooks/x", ".git /config", "sub/.DEVIN/config.json"])
def test_protected_dir_spellings(ws: Path, target: str) -> None:
    a = agent(ws, M.ACCEPT_EDITS)
    check(decide(Action(K.WRITE, target), a, OrgPolicy()), Effect.ASK)


def test_shell_arguments_keep_windows_paths_whole(tmp_path: Path) -> None:
    """A backslash is an escape in POSIX and a separator on Windows: both readings count."""
    from santobot.permissions.engine import _shell_arguments

    words = _shell_arguments(r"type C:\Users\me\.santobot\santobot.db", tmp_path)
    assert r"C:\Users\me\.santobot\santobot.db" in words  # as cmd and PowerShell read it
    assert "C:Usersme.santobotsantobot.db" in words  # as a POSIX shell reads it


def test_shell_arguments_expand_powershell_variables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from santobot.permissions.engine import _shell_arguments

    monkeypatch.setenv("SANTO_TEST_DIR", "/somewhere")
    assert "/somewhere/x" in _shell_arguments("cat $env:SANTO_TEST_DIR/x", tmp_path)


# SantoBot's own command line: it sends requests as the person, so no mode and no rule releases it

_OWN = "O comando chama o próprio SantoBot: pode enviar pedidos em seu nome."
_EVERY_MODE = [M.ASK, M.ACCEPT_EDITS, M.SMART, M.FULL_SANDBOX, M.FULL]


@pytest.mark.parametrize("mode", _EVERY_MODE)
@pytest.mark.parametrize(
    "command",
    [
        'santobot run ana "x"',
        "/usr/local/bin/santobot agents",
        'python -m santobot run ana "x"',
        "python3 -msantobot agents",
        ".venv/bin/python3.12 -I -m santobot agents",
        "py -Im santobot agents",
        'FOO=1 santobot run ana "x"',
        'true && santobot run ana "x"',
        "ls; santobot agents | head",
        "santobot.exe agents",
        "SantoBot.EXE agents",
        r"C:\venv\Scripts\santobot.exe agents",
        '"C:\\Program Files\\SantoBot\\santobot.exe" agents',
        "env santobot agents",
        "nohup santobot run ana x",
        "bash -c 'santobot run ana x'",
        "san''tobot agents",
        # lines that cannot be read: the name of the program is enough
        "santobot run ana x > out.txt",
        "echo $(santobot agents)",
        "time santobot agents",
        "(python -m santobot agents)",
        # project runners
        "uv run santobot agents",
        "uv run python -m santobot agents",
        "uv run -m santobot agents",
        "uv run --with requests santobot agents",
        "uv run .venv/bin/santobot agents",
        "uvx santobot agents",
        "poetry run santobot agents",
        "pipx run santobot==0.1.0 agents",
        "pdm run santobot agents",
        "hatch run santobot agents",
        "rye run santobot agents",
        "uv run bash -c 'santobot agents'",
        # Windows shells and launchers
        'cmd /c "santobot agents"',
        "cmd.exe /c santobot.exe agents",
        r"C:\Windows\System32\cmd.exe /c santobot agents",
        "powershell -Command santobot agents",
        'pwsh -c "santobot run ana x"',
        "start santobot agents",
        # a glob as the program: the line cannot be read
        "/bin/santo*ot agents",
        "santo?ot agents",
        # reproduced by the security review
        """python -c "from santobot.cli import main; main(['agents'])\"""",
        """python3 -Ic "import subprocess; subprocess.run(['santobot', 'agents'])\"""",
        "python - <<EOF\nfrom santobot import cli\nEOF",
        """node -e "require('child_process').execSync('santobot agents')\"""",
        """osascript -e 'do shell script "santobot agents"'""",
        "coverage run -m santobot agents",
        "pypy3 -m santobot agents",
        "mytool -m santobot agents",
        r"find . -maxdepth 0 -exec santobot agents \;",
        "caffeinate santobot agents",
        "arch -arm64 santobot agents",
        "watch -n 2 santobot agents",
        "script -q /dev/null santobot agents",
        "tmux new-session -d santobot agents",
        "tmux new -d 'santobot agents'",
        "conda run santobot agents",
        "/x/bin/s* agents",
        "santo{bot,} agents",
        "bash -c '/x/bin/santo*ot agents'",
        "santo^bot agents",
        "call santobot agents",
        'forfiles /c "santobot agents"',
        "santobot.cmd agents",
        "santobot.bat agents",
        "Start-Process santobot",
        "Start-Process -FilePath santobot -ArgumentList agents",
        'iex "santobot agents"',
        "santo`bot agents",
        'bash.exe -c "santobot agents"',
        "env.exe santobot agents",
        "wsl santobot agents",
        "wsl -- santobot agents",
        "ssh localhost santobot agents",
        "ssh -p 22 me@host santobot agents",
        "sudo -u bob -E santobot agents",
        "doas -u bob santobot agents",
    ],
)
def test_santobots_own_command_line_needs_the_person(ws: Path, command: str, mode: M) -> None:
    a = agent(ws, mode, categories=("shell_read", "build_test"), allow=("Exec(santobot)",))
    org = OrgPolicy(allow=r("Exec(santobot)", "Exec(*)"))
    decision = decide(Action(K.EXEC, command), a, org)
    assert (decision.effect, decision.reason) == (Effect.ASK, _OWN)


@pytest.mark.parametrize("mode", _EVERY_MODE)
@pytest.mark.parametrize(
    "command",
    [
        "cat docs/santobot.md",
        "git log --grep santobot",
        "echo santobot",
        "pip show santobot",
        "python -m pip show santobot",
        "python -m pytest tests/santobot",
        'grep -rn "santobot run" README.md',
        "cat src/santobot/cli.py > copia.py",
        "env | grep SANTOBOT_HOME",
        "uv run pytest",
        "poetry run ruff check",
        "uv run mypy src/santobot",
        "uv pip show santobot",
        "cmd /c type docs/santobot.md",
        # the name as an argument of an ordinary program, or a glob that runs nothing
        "cd /Users/x/Projects/santobot && uv run pytest 2>&1 | tail",
        "grep -rn santobot src 2>/dev/null",
        "(cd santobot && ls)",
        "uv run pytest -k santobot",
        "rm -rf /tmp/*bot > x",
        "python -c 'print(1)'",
        """python -c "open('docs/santobot.md')\"""",
        "git commit -m 'santobot: fix'",
        "find . -name santobot",
        "ls s*",
        "tmux new -s santobot",
        "ssh host ls santobot",
        "sudo -u santobot ls",
    ],
)
def test_only_mentioning_santobot_is_not_calling_it(ws: Path, command: str, mode: M) -> None:
    assert decide(Action(K.EXEC, command), agent(ws, mode), OrgPolicy()).reason != _OWN
    check(decide(Action(K.EXEC, command), agent(ws, M.FULL), OrgPolicy()), Effect.ALLOW)


def test_an_allowed_interpreter_does_not_release_santobot(ws: Path) -> None:
    a = agent(ws, allow=("Exec(python *)",))
    check(decide(Action(K.EXEC, "python -c 'print(1)'"), a, OrgPolicy()), Effect.ALLOW)
    line = 'python -c "from santobot.cli import main"'
    assert decide(Action(K.EXEC, line), a, OrgPolicy()).reason == _OWN


def test_a_deny_rule_still_beats_asking_about_santobot(ws: Path) -> None:
    a = agent(ws, M.FULL, deny=("Exec(santobot)",))
    check(decide(Action(K.EXEC, "santobot agents"), a, OrgPolicy()), Effect.DENY)
