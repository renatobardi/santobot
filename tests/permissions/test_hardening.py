"""Regression tests for the security review: each one starts from the exploit."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

from santobot.permissions.categories import category_allows
from santobot.permissions.engine import AgentPolicy, Decision, Effect, decide, effective_table
from santobot.permissions.modes import PermissionMode as M
from santobot.permissions.policy import OrgPolicy
from santobot.permissions.rules import Action, Rule, parse_rule, rule_blocks, rule_matches
from santobot.permissions.rules import RuleKind as K

DATA = "/System/Volumes/Data"
FULL_MODES = [M.FULL, M.FULL_SANDBOX]


def r(*texts: str) -> tuple[Rule, ...]:
    return tuple(parse_rule(t) for t in texts)


@pytest.fixture
def ws(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "ws"
    root.mkdir()
    return root


def git_init(root: Path) -> None:
    for name in ("objects", "refs"):
        (root / ".git" / name).mkdir(parents=True)
    (root / ".git" / "HEAD").write_text("ref: refs/heads/main\n")


def effect(kind: K, target: str, agent: AgentPolicy, org: OrgPolicy | None = None) -> Effect:
    return decide(Action(kind, target), agent, org or OrgPolicy()).effect


def run(command: str, agent: AgentPolicy, org: OrgPolicy | None = None) -> Decision:
    return decide(Action(K.EXEC, command), agent, org or OrgPolicy())


# D1: the sandbox only holds what Devin runs, not what SantoBot does for it


@pytest.mark.parametrize(
    ("kind", "target"),
    [
        (K.APP, "Terminal"),
        (K.BROWSER, "https://example.com"),
        (K.FETCH, "https://example.com"),
        (K.WRITE, "/etc/hosts"),
        (K.WRITE, "../outside"),
        (K.WRITE, ".git/hooks/pre-commit"),
        (K.WRITE, ".devin/config.json"),
        (K.READ, "~/.ssh/id_rsa"),
    ],
)
def test_sandbox_asks_for_what_happens_outside_it(ws: Path, kind: K, target: str) -> None:
    assert effect(kind, target, AgentPolicy(M.FULL_SANDBOX, ws)) is Effect.ASK
    assert effect(kind, target, AgentPolicy(M.FULL, ws)) is Effect.ALLOW


@pytest.mark.parametrize(
    ("kind", "target"),
    [(K.EXEC, "a $(b) > c"), (K.MCP, "mcp__x__y"), (K.READ, "a"), (K.WRITE, "src/a")],
)
def test_sandbox_still_frees_what_it_holds(ws: Path, kind: K, target: str) -> None:
    assert effect(kind, target, AgentPolicy(M.FULL_SANDBOX, ws)) is Effect.ALLOW


def test_sandbox_honours_allow_rules_for_the_rest(ws: Path) -> None:
    agent = AgentPolicy(M.FULL_SANDBOX, ws, allow=r("App(Notes)", "Browser(domain:a.com)"))
    assert effect(K.APP, "Notes", agent) is Effect.ALLOW
    assert effect(K.BROWSER, "https://a.com/x", agent) is Effect.ALLOW


# D2: git looks for a repository in the parent directories

GIT_READS = ["git show HEAD:secret", "git log -p", "git status", "git diff", "git branch"]


@pytest.mark.parametrize("command", GIT_READS)
def test_git_is_not_free_when_the_repository_may_be_above(ws: Path, command: str) -> None:
    git_init(ws.parent)
    agent = AgentPolicy(M.ASK, ws, frozenset({"shell_read"}))
    assert run(command, agent).effect is Effect.ASK
    (ws / ".git").mkdir()  # not a repository: git ignores it and keeps climbing
    assert run(command, agent).effect is Effect.ASK


@pytest.mark.parametrize("command", GIT_READS)
@pytest.mark.parametrize("windows", [False, True])
def test_git_is_free_in_the_workspace_repository(
    ws: Path, command: str, windows: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", windows)
    git_init(ws)
    agent = AgentPolicy(M.ASK, ws, frozenset({"shell_read"}))
    assert run(command, agent).effect is Effect.ALLOW


def test_git_worktree_file_counts_as_repository(ws: Path) -> None:
    (ws / ".git").write_text("gitdir: /elsewhere\n")
    assert category_allows("shell_read", Action(K.EXEC, "git log"), ws)


@pytest.mark.parametrize(
    "command",
    [
        "git -c core.pager=x log",
        "git -C .. log",
        "git --git-dir=../.git log",
        "git --git-dir ../.git log",
        "git --work-tree=/ status",
        "git diff --no-index a b",
        "git diff /etc/passwd /etc/hosts",
        "git show HEAD:../x",
        "git show HEAD:a/../../x",
        "git log -- ../x",
        "GIT_DIR=../.git git log",
    ],
)
def test_git_arguments_that_escape(ws: Path, command: str) -> None:
    git_init(ws)
    assert not category_allows("shell_read", Action(K.EXEC, command), ws)


# D3: other spellings of the same file


@pytest.mark.skipif(sys.platform == "win32", reason="spellings of a POSIX path")
@pytest.mark.parametrize("prefix", [DATA, DATA.upper(), DATA + DATA])
def test_firmlink_spelling_is_the_same_file(ws: Path, prefix: str) -> None:
    assert rule_blocks(r("Read(/Users/x/.ssh)")[0], Action(K.READ, f"{prefix}/Users/x/.ssh/id"))
    assert rule_blocks(r(f"Read({prefix}/Users/x)")[0], Action(K.READ, "/Users/x/id"))
    assert rule_matches(r(f"Read({prefix}{ws})")[0], Action(K.READ, "a"), workspace=ws)
    assert category_allows("workspace_read", Action(K.READ, f"{prefix}{ws}/a"), ws)


def test_firmlink_in_a_shell_argument(ws: Path) -> None:
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(/Users/x/.ssh)"))
    assert run(f"cat {DATA}/Users/x/.ssh/id", agent).effect is Effect.DENY


INODE_PATHS = ["/.vol/16777234/123", "/.VOL/1/2", "/.nofollow/etc/passwd", "/.resolve/0/etc/passwd"]


@pytest.mark.parametrize("target", INODE_PATHS)
def test_paths_that_hide_the_file_never_match_an_allow(ws: Path, target: str) -> None:
    for rule in r("Read(/**)", "Read(/)", f"Read({target})"):
        assert not rule_matches(rule, Action(K.READ, target), workspace=ws)
    for mode in FULL_MODES:
        assert effect(K.READ, target, AgentPolicy(mode, ws)) is Effect.ASK
        assert run(f"cat {target}", AgentPolicy(mode, ws)).effect is Effect.ASK
        denied = AgentPolicy(mode, ws, deny=r("Read(/nowhere)"))
        assert effect(K.READ, target, denied) is Effect.DENY
        assert run(f"cat {target}", denied).effect is Effect.DENY


def test_a_rule_about_such_a_path_does_not_block_everything(ws: Path) -> None:
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(/.vol/**)"))
    assert effect(K.READ, "a", agent) is Effect.ALLOW


@pytest.mark.skipif(not Path("/private/etc").exists(), reason="macOS layout")
@pytest.mark.parametrize("top", ["etc", "var", "tmp"])
def test_private_aliases(top: str) -> None:
    for rule, target in ((f"/{top}/x", f"/private/{top}/x"), (f"/private/{top}/x", f"/{top}/x")):
        assert rule_blocks(r(f"Read({rule})")[0], Action(K.READ, target))
        assert rule_matches(r(f"Read({rule})")[0], Action(K.READ, target))


# D4: a denied program run by another program

RUNS_RM = [
    "find . -exec rm x +",
    "git -c alias.x='!rm -rf y' x",
    "awk 'BEGIN{system(\"rm x\")}'",
    "python -c 'import os; os.system(\"rm x\")'",
    "perl -e'rm'",
    "make SHELL=/bin/rm",
    "echo 'a\\nrm x'",
]


@pytest.mark.parametrize("command", RUNS_RM)
@pytest.mark.parametrize("windows", [False, True])
def test_denied_program_inside_another_command_asks(
    ws: Path, command: str, windows: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", windows)
    allows = r("Exec(*)", "Exec(find)", "Exec(git)", "Exec(echo)")
    for mode in M:
        d = run(command, AgentPolicy(mode, ws, allow=allows, deny=r("Exec(rm)")))
        assert (d.effect, d.rule, d.org) == (Effect.ASK, "Exec(rm)", False)
        assert "Exec(rm)" in d.reason
        d = run(command, AgentPolicy(mode, ws, allow=allows), OrgPolicy(deny=r("Exec(rm)")))
        assert (d.effect, d.rule, d.org) == (Effect.ASK, "Exec(rm)", True)


@pytest.mark.parametrize(
    "command", ["rm x", "/bin/rm x", "ls; rm x", "sh -c 'rm x'", "env -S'rm x'", "sudo rm x"]
)
def test_denied_program_itself_is_still_refused(ws: Path, command: str) -> None:
    assert run(command, AgentPolicy(M.FULL, ws, deny=r("Exec(rm)"))).effect is Effect.DENY


@pytest.mark.parametrize("command", ["ruff format src", "rmdir x", "ls --rm-x", "ls farm"])
def test_denied_program_name_is_a_whole_word(ws: Path, command: str) -> None:
    assert run(command, AgentPolicy(M.FULL, ws, deny=r("Exec(rm)"))).effect is Effect.ALLOW


def test_denied_subcommand_inside_another_command(ws: Path) -> None:
    agent = AgentPolicy(M.FULL, ws, deny=r("Exec(git fetch)"))
    assert run("find . -exec git fetch +", agent).effect is Effect.ASK
    assert run("make x CMD='git fetch'", agent).effect is Effect.ASK
    assert run("git log", agent).effect is Effect.ALLOW
    assert run("git fetch", agent).effect is Effect.DENY


# D5: files reached through shell arguments


def test_tilde_glob_reaches_a_denied_file(
    ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("x")
    for variable in ("HOME", "USERPROFILE"):  # the second is where Windows looks
        monkeypatch.setenv(variable, str(home))
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(~/.ssh/id_rsa)"))
    for command in ("cat ~/.s*/id_rsa", "cat ~/.ssh/id_*", f"grep -f{home}/.ssh/id_rsa x"):
        assert run(command, agent).effect is Effect.DENY, command


@pytest.mark.parametrize(
    "command",
    ["tar c ~", "grep -r KEY ~/", "cp -R $HOME x", "tar c ~/.ssh/..", "cd ~", "ls ~ | xargs cat"],
)
@pytest.mark.parametrize("rule", ["Read(~/.ssh)", "Read(~/.ssh/**)", "Write(~/.ssh)"])
def test_parent_of_a_denied_path_asks(
    ws: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str, rule: str
) -> None:
    (tmp_path / "home" / ".ssh").mkdir(parents=True)
    for variable in ("HOME", "USERPROFILE"):  # the second is where Windows looks
        monkeypatch.setenv(variable, str(tmp_path / "home"))
    for mode, allow in ((M.FULL, ()), (M.ASK, r("Exec(*)"))):
        d = run(command, AgentPolicy(mode, ws, allow=allow, deny=r(rule)))
        assert (d.effect, d.rule, d.org) == (Effect.ASK, rule, False)
    d = run(command, AgentPolicy(M.FULL, ws), OrgPolicy(deny=r(rule)))
    assert (d.effect, d.rule, d.org) == (Effect.ASK, rule, True)


def test_directory_that_may_hold_a_denied_file_asks(ws: Path) -> None:
    (ws / "src").mkdir()
    agent = AgentPolicy(M.ASK, ws, allow=r("Exec(*)"), deny=r("Read(**/.env)"))
    for command in ("tar c .", "tar c src", f"tar c {ws}"):
        assert run(command, agent).effect is Effect.ASK, command
    for command in ("ls src", "ls -la .", "touch src/a", "echo ."):
        assert run(command, agent).effect is Effect.ALLOW, command


def test_unrelated_directory_is_not_held_back(ws: Path) -> None:
    (ws / "src").mkdir()
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(~/.ssh)", "Read(private/**)"))
    assert run("tar c src", agent).effect is Effect.ALLOW


# D6: a relative rule means "inside the workspace"


def test_relative_allow_does_not_follow_a_symlinked_root(ws: Path, tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (ws / "docs").symlink_to(tmp_path / "out")
    for rule in ("Read(docs/**)", "Read(docs)", f"Read({ws}/docs)", "Read(../out)"):
        agent = AgentPolicy(M.ASK, ws, allow=r(rule))
        assert effect(K.READ, "docs/key", agent) is Effect.ASK, rule
    absolute = AgentPolicy(M.ASK, ws, allow=r(f"Read({tmp_path}/out)"))
    assert effect(K.READ, "docs/key", absolute) is Effect.ALLOW


def test_relative_allow_follows_links_that_stay_inside(ws: Path) -> None:
    (ws / "real").mkdir()
    (ws / "docs").symlink_to(ws / "real")
    agent = AgentPolicy(M.ASK, ws, allow=r("Read(docs/**)"))
    assert effect(K.READ, "docs/a", agent) is Effect.ALLOW


# D7: the table tells the truth

ALL = frozenset({"workspace_read", "shell_read", "build_test", "santo_read"})


def table(agent: AgentPolicy, org: OrgPolicy) -> dict[str, tuple[Effect, str]]:
    return {row.label: (row.effect, row.source) for row in effective_table(agent, org)}


@pytest.mark.parametrize("mode", [M.ASK, M.FULL])
def test_table_shows_what_the_org_denies(ws: Path, mode: M) -> None:
    org = OrgPolicy(deny=r("Exec(*)", "Read(**)", "mcp__santobot__*", "Write(**)"))
    rows = table(AgentPolicy(mode, ws, ALL), org)
    for label in (
        "Ler arquivos da pasta de trabalho",
        "Shell de leitura",
        "Build e testes",
        "Ler dados do SantoBot",
        "Editar arquivos na pasta de trabalho",
    ):
        assert rows[label] == (Effect.DENY, "organização"), label


def test_table_shows_agent_and_partial_restrictions(ws: Path) -> None:
    rows = table(
        AgentPolicy(M.ACCEPT_EDITS, ws, ALL, deny=r("Exec(pytest)")),
        OrgPolicy(ask=r("Write(**)")),
    )
    assert rows["Build e testes"][0] is Effect.ASK  # only part of it is released
    assert rows["Editar arquivos na pasta de trabalho"] == (Effect.ASK, "organização")
    assert rows["Ler dados do SantoBot"] == (Effect.ALLOW, "agente")
    rows = table(AgentPolicy(M.ASK, ws, ALL, deny=r("Read(**)")), OrgPolicy())
    assert rows["Ler arquivos da pasta de trabalho"] == (Effect.DENY, "agente")


def test_table_of_unrestricted_categories(ws: Path) -> None:
    rows = table(AgentPolicy(M.ASK, ws, ALL), OrgPolicy())
    for label in ("Ler arquivos da pasta de trabalho", "Shell de leitura", "Build e testes"):
        assert rows[label] == (Effect.ALLOW, "agente")


# D8: SantoBot's own data


@pytest.fixture
def home(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "santo"
    (root / "agents" / "ana" / "workspace").mkdir(parents=True)
    (root / "santobot.db").write_text("x")
    return root


@pytest.mark.parametrize("mode", list(M))
def test_santobot_home_always_asks(home: Path, mode: M) -> None:
    own = home / "agents" / "ana" / "workspace"
    agent = AgentPolicy(mode, own, ALL, santobot_home=home)
    org = OrgPolicy(allow=r(f"Read({home})", f"Write({home})"))
    for target in (
        f"{home}/santobot.db",
        f"{home}/SANTOBOT.db-wal",
        f"{home.parent}/SANTO/santobot.db",
        "../../../santobot.db",
        "../../bia/devin/config.json",
        str(home),
    ):
        assert effect(K.READ, target, agent, org) is Effect.ASK, target
        assert effect(K.WRITE, target, agent, org) is Effect.ASK, target
        assert run(f"cat {target}", agent).effect is Effect.ASK, target
    assert effect(K.READ, "notes.md", agent) is Effect.ALLOW
    assert effect(K.READ, f"{own}/notes.md", agent) is Effect.ALLOW


def test_workspace_link_into_santobot_home_asks(home: Path, ws: Path) -> None:
    (ws / "link").symlink_to(home)
    agent = AgentPolicy(M.FULL, ws, santobot_home=home)
    assert effect(K.READ, "link/santobot.db", agent) is Effect.ASK


def test_santobot_home_opens_only_to_an_explicit_agent_rule(home: Path, ws: Path) -> None:
    target = f"{home}/santobot.db"
    agent = AgentPolicy(M.FULL, ws, allow=r(f"Read({target})"), santobot_home=home)
    assert effect(K.READ, target, agent) is Effect.ALLOW
    assert effect(K.WRITE, target, agent) is Effect.ASK
    denied = OrgPolicy(deny=r(f"Read({home})"))
    assert effect(K.READ, target, agent, denied) is Effect.DENY


def test_no_home_no_check(home: Path, ws: Path) -> None:
    assert effect(K.READ, f"{home}/santobot.db", AgentPolicy(M.FULL, ws)) is Effect.ALLOW


# What PowerShell reads as the denied thing: a list, its escape, its quotes, "!" in brackets


@pytest.mark.parametrize(
    "line",
    [
        "cat a.txt,secret.txt",
        "cat a.txt,'secret.txt'",
        "cat sec`ret.txt",
        "cat sec\u2019\u2019ret.txt",
        "cat [!s]ecret.txt",
    ],
)
def test_a_denied_file_spelled_for_powershell_is_refused(
    line: str, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", True)
    (ws / "secret.txt").touch()
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(secret.txt)"))
    assert run(line, agent).effect is Effect.DENY


@pytest.mark.parametrize(
    "line", ["n`pm publish", "n\u2019\u2019pm publish", "np\u201c\u201dm publish"]
)
def test_a_denied_command_spelled_for_powershell_is_not_allowed(line: str, ws: Path) -> None:
    agent = AgentPolicy(M.FULL, ws, deny=r("Exec(npm publish)"))
    assert run(line, agent).effect is not Effect.ALLOW


@pytest.mark.parametrize(
    "line", [". santobot agents", "&{santobot agents}", "santo\u2019\u2019bot agents"]
)
def test_santobot_called_through_powershell_asks(
    line: str, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", True)
    assert run(line, AgentPolicy(M.FULL, ws)).effect is Effect.ASK


# Second review: the decision itself, on the whole line, where PowerShell may be the shell


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", True)


READS = frozenset({"shell_read", "build_test"})


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize(
    "line",
    [
        "cat paths.txt | ls | cat",  # the paths come through the pipe
        "cat paths.txt |& cat",
        "cat paths.txt |\nls",
        "echo x -OutVariable b.txt",  # its value names what is written
        "echo x -ov env:PATH",
        "pwd -pi x",
        "git log -OutV b.txt",
        "cat '[!l]ink/secret.txt'",  # "!" or "l" there, and not "all but l" as here
        "npm run build -- --script-shell=calc",  # a .ps1 loses the first "--"
        "git log -x=a.b",
    ],
)
def test_powershell_line_is_asked_about(line: str, ws: Path) -> None:
    git_init(ws)
    allows = r("Exec(echo)", "Exec(pwd)", "Exec(git log)")
    assert run(line, AgentPolicy(M.ASK, ws, READS, allow=allows)).effect is Effect.ASK


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize(
    "line", ["cat a.txt | grep x", "ls -Recurse", "echo ok", "git log -5", "npm run build"]
)
def test_powershell_line_that_only_reads_is_free(line: str, ws: Path) -> None:
    git_init(ws)
    agent = AgentPolicy(M.ASK, ws, READS, allow=r("Exec(echo)"))
    assert run(line, agent).effect is Effect.ALLOW


@pytest.mark.usefixtures("windows")
@pytest.mark.parametrize("target", ["\\\\host\\share\\x", "//host/share/x", "\\\\?\\UNC\\host\\x"])
def test_deciding_never_touches_another_machine(
    target: str, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    looked: list[str] = []
    resolve = Path.resolve

    def noted(self: Path, strict: bool = False) -> Path:
        looked.append(str(self))
        return resolve(self, strict)

    monkeypatch.setattr(Path, "resolve", noted)
    agent = AgentPolicy(
        M.FULL, ws, READS, deny=r("Read(/nowhere/x)"), santobot_home=ws.parent / "h"
    )
    assert run(f"cat {target}", agent).effect is Effect.ASK
    assert effect(K.READ, target, agent) is Effect.ASK
    # Without its backslashes, as bash reads it, it is a name in the workspace.
    assert not [path for path in looked if re.search(r"[\\/]host[\\/]", path)]


def test_a_file_named_like_an_option_is_not_given_by_a_wildcard(ws: Path) -> None:
    agent = AgentPolicy(M.ASK, ws, READS)
    (ws / "a.txt").touch()
    assert run("rg x *", agent).effect is Effect.ALLOW
    (ws / "--pre=sh").touch()
    assert run("rg x *", agent).effect is Effect.ASK
    assert run("rg x ./*", agent).effect is Effect.ALLOW


@pytest.mark.parametrize("option", ["--output=/tmp/x", "--output /tmp/x", "--outp=x"])
def test_a_rule_for_reading_git_does_not_let_it_write(option: str, ws: Path) -> None:
    for rule in ("git log", "git diff", "git show"):
        agent = AgentPolicy(M.ASK, ws, allow=r(f"Exec({rule})"))
        assert run(f"{rule} -5 --output-indicator-new=x", agent).effect is Effect.ALLOW
        assert run(f"{rule} {option}", agent).effect is Effect.ASK
        written = AgentPolicy(M.ASK, ws, allow=r(f"Exec({rule} {option})"))
        assert run(f"{rule} {option}", written).effect is Effect.ALLOW


def test_what_only_powershell_reads_so_is_not_refused_elsewhere(
    ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", False)
    (ws / ".env").touch()
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(.env)"))
    assert run("ls [!.]*", agent).effect is not Effect.DENY
    copied = run("find . -name x -exec cp {} santobot +", AgentPolicy(M.FULL, ws))
    assert copied.effect is Effect.ALLOW


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize("odd", ["[!", "a/", "a", "*", "-[", "a[!"])
def test_a_long_odd_line_is_decided_quickly(
    odd: str, windows: bool, ws: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", windows)
    started = time.monotonic()
    run("cat -" + odd * (4000 // len(odd)), AgentPolicy(M.ASK, ws, READS))
    assert time.monotonic() - started < 2


@pytest.mark.parametrize("option", ["-f", "-rf", "-iiiiiiiiiiiiiiiiiiiiif", "-@", "-0"])
def test_a_denied_file_attached_to_an_option_is_refused(option: str, ws: Path) -> None:
    agent = AgentPolicy(M.FULL, ws, deny=r("Read(/nowhere/secret)"))
    assert run(f"grep {option}/nowhere/secret x", agent).effect is Effect.DENY
