from __future__ import annotations

import os
from pathlib import Path

import pytest

from santobot.permissions import shell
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
def test_split(line: str, parts: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell, "_WINDOWS", False)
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
        "echo a\\ ; b",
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


# --- Windows: Devin runs PowerShell, or the shell the agent picks, so both readings count -------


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


# How PowerShell reads these was checked with its own parser (7.x).
@pytest.mark.parametrize(
    "line",
    [
        "cat a\\;Remove-Item x",  # its backslash escapes nothing
        "cat a\\|Remove-Item x",
        'echo "\\" ; Remove-Item x #"',
        "echo ' \u2019 ; Remove-Item x ; \u2018 '",  # curly quotes are quotes there
        'echo " \u201d ; Remove-Item x ; \u201c "',
        "ls \u2013FollowSymlink",  # and long dashes, dashes
        "echo @'\na'b\n'@; Remove-Item x; 'c'",
        "echo --% '|Remove-Item x #'",  # nothing after it is quoted by '
        "echo '--%' x",
        'echo "a"#"\nRemove-Item x\n#"',  # a comment, right after a quote or a comma
        'echo a,#"\nb\nRemove-Item x\n#"',
        'git log "HEAD"--output=x',  # two arguments
        'git log "a\\" --output=x "b"',
        "git log a\\ --output=x",
        "git log 'HEAD\" --output=x \"--'",  # 5.1 does not escape the inner quotes
        "git log 'a b\\' ' --output=x '",  # nor the last backslash
        "git log --grep '' --output=x",  # and drops an empty argument
        "go build -toolexec.x",  # an option and its value, to a program
        "l\\s",  # a script in the workspace
        "'ls' x",
        "cat a,..\\secret.txt",  # a list of files
        "cat a,~/.ssh/id_rsa",
        "ls @HOME",  # the value of a variable
        "cat $HOME",
        "cat [!l]ink",  # "!" or "l", and not "all but l"
        "yarn test 'a&calc'",  # a batch file gets it without the quotes
    ],
)
def test_windows_shells_would_not_agree(line: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell, "_WINDOWS", True)
    assert split_commands(line) is None


@pytest.mark.parametrize(
    ("line", "parts"),
    [
        ("cat src\\a.txt; pwd", ["cat src\\a.txt", "pwd"]),
        ('cat "C:\\ws\\a b.txt"', ['cat "C:\\ws\\a b.txt"']),
        ("git log -5 --format=%h HEAD~2", ["git log -5 --format=%h HEAD~2"]),
        ('git commit -m "fix(x): a, b"', ['git commit -m "fix(x): a, b"']),
        ("cat ação.txt | grep 'a b' && ls *.py", ["cat ação.txt", "grep 'a b'", "ls *.py"]),
        ("python -m pytest tests/a.py -k x", ["python -m pytest tests/a.py -k x"]),
    ],
)
def test_windows_shells_agree(line: str, parts: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(shell, "_WINDOWS", True)
    assert split_commands(line) == parts


@pytest.mark.parametrize(
    "line",
    [
        "cat env:API_KEY",  # not only files are read by path
        "cat -Path:env:API_KEY",
        "ls env:",
        "ls HKCU:\\Software",
        "cat C:secret.txt",
    ],
)
def test_powershell_stores_are_not_the_workspace(
    line: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shell, "_WINDOWS", True)
    assert not is_workspace_confined(line, tmp_path)


def test_only_values_that_can_name_a_file_are_looked_up() -> None:
    # Each is looked up on the disk, and no name there is longer than 255.
    values = shell.attached_values("-" + "a" * 3000)
    assert max(map(len, values)) == 255
    path = "a" * 255 + "/secret"
    assert path in shell.attached_values("-" + "f" * 3000 + path)
