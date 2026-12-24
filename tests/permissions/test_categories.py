from __future__ import annotations

from pathlib import Path

import pytest

from santobot.permissions.categories import CATEGORIES, DEFAULT_CATEGORIES, category_allows
from santobot.permissions.rules import Action, RuleKind


def run(key: str, command: str, ws: Path) -> bool:
    return category_allows(key, Action(RuleKind.EXEC, command), ws)


def test_registry() -> None:
    assert list(CATEGORIES) == ["workspace_read", "shell_read", "build_test", "santo_read"]
    assert all(c.key == k and c.label and c.description for k, c in CATEGORIES.items())
    assert DEFAULT_CATEGORIES == ("workspace_read", "santo_read")


def test_workspace_read(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "link").symlink_to(tmp_path)

    def read(target: str) -> bool:
        return category_allows("workspace_read", Action(RuleKind.READ, target), ws)

    assert read("a.txt")
    assert read(str(ws / "d/a"))
    assert not read("../x")
    assert not read("/etc/passwd")
    assert not read("link/x")
    assert not read("")
    assert not category_allows("workspace_read", Action(RuleKind.WRITE, "a"), ws)


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "cat a | head -n 3 && wc -l a",
        "grep -rn foo src",
        "rg -n foo",
        "find . -name '*.py' -type f",
        "pwd; echo hi; which python",
        "file a; stat a; du -sh .; tree -L 2",
        "git status --short",
        "git diff --stat HEAD",
        "git log --oneline -n 5",
        "git log -5 --format=%h",
        "git show HEAD",
        "git branch -a",
    ],
)
def test_shell_read_allows(tmp_path: Path, command: str) -> None:
    (tmp_path / ".git").write_text("gitdir: /elsewhere\n")  # git only runs in its own repository
    assert run("shell_read", command, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "rm a",
        "sed -n 1p a",
        "awk 1 a",
        "xargs ls",
        "env ls",
        "tee a",
        "/bin/ls",
        "./ls",
        "FOO=1 ls",
        "PATH=.; ls",
        "ls; rm a",
        "ls > f",
        "cat $(ls)",
        "cat /etc/passwd",
        "cat ~/.ssh/id_rsa",
        "find . -exec rm x +",
        "find . -execdir rm x +",
        "find . -delete",
        "find . -ok rm x +",
        "find . -fprint f",
        "find . -fprintf f %p",
        "find . -fls f",
        "find -L .",
        "grep -R foo .",
        "grep -rS foo .",
        "grep --dereference-rec foo .",
        "rg --pre sh foo",
        "rg --pre=sh foo",
        "rg -nL foo",
        "rg --follow foo",
        "rg -z foo",
        "tree -o out",
        "tree -l",
        "file -C -m magic",
        "wc --files0-from=list",
        "du -L .",
        "git",
        "git fetch",
        "git -c core.pager=sh log",
        "git -C sub status",
        "git diff --output=f",
        "git diff --outp=f",
        "git diff --ext-diff",
        "git log --show-signature",
        "git log --format=%G?",
        "git branch -m main",
        "git branch newbranch",
        "git branch --list -d x",
        "git remote -v",
    ],
)
def test_shell_read_rejects(tmp_path: Path, command: str) -> None:
    assert not run("shell_read", command, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "pytest -q tests/a.py",
        "python -m pytest",
        "npm test",
        "npm run test -- --watch=false",
        "npm run build && npm run lint",
        "pnpm test",
        "yarn test",
        "make test",
        "make build -j4",
        "make lint",
        "cargo test",
        "cargo build --release",
        "cargo check",
        "go test ./...",
        "go build ./...",
        "go vet ./...",
        "ruff check src",
        "ruff format --check src",
        "mypy --strict src",
        "tsc --noEmit -p .",
    ],
)
def test_build_test_allows(tmp_path: Path, command: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", False)
    assert run("build_test", command, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "pytests",
        "python -c 'x'",
        "python -m pip install x",
        "npm install",
        "npm run deploy",
        "npm test --script-shell=x",
        "make",
        "make deploy",
        "make test deploy",
        "make test SHELL=x",
        "make test -f other.mk",
        "cargo test --config x",
        "cargo run",
        "go test -exec rm ./...",
        "go test --exec=rm",
        "go build -toolexec x",
        "go vet -vettool=x",
        "go run .",
        "ruff check --fix",
        "ruff format src",
        "mypy --install-types",
        "mypy --python-exec x",
        "pytest --pastebin=all",
        "tsc",
        "tsc --noEmit --noEmit false",
        "tsc --noEmit -b",
        "pytest /other",
        "pytest; rm x",
        "pytest > f",
    ],
)
def test_build_test_rejects(tmp_path: Path, command: str) -> None:
    assert not run("build_test", command, tmp_path)


def test_santo_read(tmp_path: Path) -> None:
    def mcp(name: str) -> bool:
        return category_allows("santo_read", Action(RuleKind.MCP, name), tmp_path)

    for tool in ("memory_search", "list_agents", "read_messages", "channel_read"):
        assert mcp(f"mcp__santobot__santo_{tool}")
    assert not mcp("mcp__santobot__santo_send_message")
    assert not mcp("mcp__other__santo_list_agents")


def test_unknown_category(tmp_path: Path) -> None:
    assert not run("nope", "ls", tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "ruff check --config fix=true",
        "ruff check --add-noqa",
        "tsc --noEmit --init",
    ],
)
def test_build_test_rejects_file_rewrites(tmp_path: Path, command: str) -> None:
    assert not run("build_test", command, tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "ls -Recurse -FollowSymlink src",
        "ls -Fol src",
        "cat a.txt -OutVariable b.txt",  # its value names what is written
        "echo x -ov env:PATH",
        "pwd -PipelineVariable x",
        "cat paths.txt | ls | cat",  # the paths come through the pipe
        "cat paths.txt |& cat",
        "cat paths.txt |\nls",
    ],
)
def test_powershell_commands_that_do_more_than_read(
    command: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("santobot.permissions.shell._WINDOWS", True)
    for harmless in ("ls -la src", "ls -Recurse -Force", "cat a.txt | grep x", "cat a.txt; ls"):
        assert run("shell_read", harmless, tmp_path), harmless
    assert not run("shell_read", command, tmp_path)
