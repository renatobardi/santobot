from __future__ import annotations

import os
from pathlib import Path

import pytest

from santobot.permissions.shell import is_workspace_confined, split_commands


@pytest.mark.parametrize(
    ("line", "parts"),
    [
        ("ls", ["ls"]),
        ("ls -la; pwd", ["ls -la", "pwd"]),
        ("a && b || c | d & e\nf", ["a", "b", "c", "d", "e", "f"]),
        ("echo 'a;b' \"c|d\"", ["echo 'a;b' \"c|d\""]),
        ("echo a\\;b", ["echo a\\;b"]),
        ("echo '$(x) `y` > z'", ["echo '$(x) `y` > z'"]),
        ('echo "a > (b)"', ['echo "a > (b)"']),
        ("echo $HOME", ["echo $HOME"]),
        ("echo a#b", ["echo a#b"]),
        ("ls;", ["ls"]),
    ],
)
def test_split(line: str, parts: list[str]) -> None:
    assert split_commands(line) == parts


@pytest.mark.parametrize(
    "line",
    [
        "",
        "   ",
        ";",
        "echo $(rm x)",
        'echo "$(rm x)"',
        "echo `rm x`",
        'echo "`rm x`"',
        "cat <(ls)",
        "ls > f",
        "ls >> f",
        "cat < f",
        "cat <<EOF\nx\nEOF",
        "ls 2>&1",
        "(ls)",
        "{ ls; }",
        "echo ${X}",
        "echo $[1]",
        "echo $'a\\''; rm x; echo '",
        "ls # '\nrm x\n#'",
        "eval ls",
        "exec ls",
        "source x",
        ". x",
        "'eval' ls",
        "X=1 eval ls",
        "command eval ls",
        "if true; then rm x; fi",
        "! rm x",
        "$CMD x",
        "/bin/r? x",
        "=rm x",
        "echo 'unbalanced",
        'echo "unbalanced',
        "echo \\",
        "r\\\nm x",
        "ls\rrm x",
        "ls\u00a0x",
        "ls\x00",
    ],
)
def test_opaque(line: str) -> None:
    assert split_commands(line) is None


@pytest.mark.parametrize(
    "command",
    ["ls", "cat a/b.txt", "grep -r foo src", "go test ./...", "git log HEAD~2..HEAD", "ls *.py"],
)
def test_confined(tmp_path: Path, command: str) -> None:
    assert is_workspace_confined(command, tmp_path)


def test_absolute_inside_workspace_is_confined(tmp_path: Path) -> None:
    assert is_workspace_confined(f"cat {tmp_path}/a", tmp_path)


@pytest.mark.parametrize(
    "command",
    [
        "cat /etc/passwd",
        "cat '/etc/passwd'",
        "cat ~/.ssh/id_rsa",
        "cat ~root/x",
        "cat ../x",
        "cat a/../../x",
        "cat $HOME/x",
        "grep -f/etc/passwd x",
        "grep --file=/etc/passwd x",
        "grep -rf/etc/passwd x",
        "cat .*/x",
        "cat .?/x",
        "cat 'unbalanced",
    ],
)
def test_not_confined(tmp_path: Path, command: str) -> None:
    assert not is_workspace_confined(command, tmp_path)


@pytest.mark.parametrize("command", ["cat link", "cat li*", "cat link/secret"])
def test_symlink_out_is_not_confined(tmp_path: Path, command: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "secret").write_text("x")
    (ws / "link").symlink_to(tmp_path / "out")
    assert not is_workspace_confined(command, ws)


def test_zsh_equals_expansion_is_not_confined(tmp_path: Path) -> None:
    assert not is_workspace_confined("cat =ls", tmp_path)


@pytest.mark.parametrize("command", ["cat **/x", "cat /*/*/x", "ls /**"])
def test_never_globs_outside_or_recursively(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    def forbidden(*args: object, **kwargs: object) -> list[str]:
        raise AssertionError("glob must not run")

    monkeypatch.setattr("santobot.permissions.shell.glob.glob", forbidden)
    assert not is_workspace_confined(command, tmp_path)


# --- Windows: which shell Devin uses there is not known, so its syntaxes all count ------------


@pytest.mark.parametrize(
    "command",
    [
        r"cat ..\..\secret",  # cmd and PowerShell: up two folders; a POSIX shell reads "....secret"
        "cat %USERPROFILE%/.ssh/id_rsa",  # cmd expands it
    ],
)
def test_windows_spellings_are_not_confined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from santobot.permissions import shell

    monkeypatch.setattr(shell, "_WINDOWS", False)
    assert shell.is_workspace_confined(command, tmp_path)  # on POSIX these are odd file names
    monkeypatch.setattr(shell, "_WINDOWS", True)
    assert not shell.is_workspace_confined(command, tmp_path)
    for harmless in ("cat notes.md", "git log -5 --format=%h", r"cat sub\notes.md"):
        assert shell.is_workspace_confined(harmless, tmp_path), harmless


@pytest.mark.skipif(os.name != "nt", reason="needs Windows paths")
def test_windows_paths_are_read_as_paths(tmp_path: Path) -> None:
    assert is_workspace_confined(f"cat {tmp_path}\\sub\\a.txt", tmp_path)
    assert not is_workspace_confined(r"cat C:\Windows\win.ini", tmp_path)
    assert not is_workspace_confined(f"cat {tmp_path.parent}\\other.txt", tmp_path)
