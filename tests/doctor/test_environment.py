from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from doctor.support import Runner, completed
from santobot.doctor.environment import detect_management, is_within, is_writable, run_command


def test_run_command_captures_output_and_merges_env() -> None:
    code = "import os,sys; print(os.environ['DOCTOR_X'], 'PATH' in os.environ); sys.exit(3)"
    result = run_command([sys.executable, "-c", code], env={"DOCTOR_X": "ok"}, timeout=10)
    assert (result.returncode, result.stdout.strip()) == (3, "ok True")


def test_run_command_times_out() -> None:
    with pytest.raises(subprocess.TimeoutExpired):
        run_command([sys.executable, "-c", "import time; time.sleep(5)"], env={}, timeout=0.1)


@pytest.mark.parametrize(
    ("output", "managed"),
    [
        ("Enrolled via DEP: No\nMDM enrollment: No\n", False),
        ("Enrolled via DEP: Yes\nMDM enrollment: Yes (User Approved)\n", True),
        ("something unexpected\n", None),
    ],
)
def test_darwin_enrollment(tmp_path: Path, output: str, managed: bool | None) -> None:
    run = Runner({"profiles status -type enrollment": completed(output)})
    result = detect_management(run, "darwin", managed_prefs=tmp_path / "absent")
    assert result.managed is managed


def test_darwin_managed_preferences_mean_managed(tmp_path: Path) -> None:
    (tmp_path / "com.example.plist").touch()
    run = Runner({"enrollment": completed("MDM enrollment: No\n")})
    result = detect_management(run, "darwin", managed_prefs=tmp_path)
    assert result.managed is True
    assert "Managed Preferences" in result.evidence


def test_darwin_empty_managed_preferences_are_ignored(tmp_path: Path) -> None:
    run = Runner({"enrollment": completed("MDM enrollment: No\n")})
    assert detect_management(run, "darwin", managed_prefs=tmp_path).managed is False


@pytest.mark.parametrize(
    "reply",
    [
        None,
        completed("MDM enrollment: No\n", code=1),
        subprocess.TimeoutExpired(["profiles"], 5),
    ],
)
def test_darwin_unknown_when_command_unusable(tmp_path: Path, reply: object) -> None:
    run = Runner({} if reply is None else {"enrollment": reply})
    result = detect_management(run, "darwin", managed_prefs=tmp_path / "absent")
    assert result.managed is None
    assert result.evidence


_DSREG_CLEAN = "  AzureAdJoined : NO\n  EnterpriseJoined : NO\n  DomainJoined : NO\n"


@pytest.mark.parametrize(
    ("output", "managed"),
    [
        (_DSREG_CLEAN, False),
        (_DSREG_CLEAN.replace("AzureAdJoined : NO", "AzureAdJoined : YES"), True),
        (_DSREG_CLEAN.replace("DomainJoined : NO", "DomainJoined : YES"), True),
        (_DSREG_CLEAN + "  MdmUrl : https://enrollment.example/tenant-secret\n", True),
        (_DSREG_CLEAN + "  MdmUrl : \n", False),
        ("garbage", None),
    ],
)
def test_windows_dsregcmd(output: str, managed: bool | None) -> None:
    run = Runner({"dsregcmd /status": completed(output)})
    result = detect_management(run, "win32")
    assert result.managed is managed
    assert "tenant-secret" not in result.evidence


def test_windows_unknown_without_dsregcmd() -> None:
    assert detect_management(Runner(), "win32").managed is None


def test_linux_is_not_probed() -> None:
    run = Runner()
    assert detect_management(run, "linux").managed is None
    assert run.calls == []


def test_is_within(tmp_path: Path) -> None:
    (tmp_path / "home" / "bin").mkdir(parents=True)
    (tmp_path / "home" / "bin" / "devin").touch()
    assert is_within(tmp_path / "home" / "bin" / "devin", tmp_path / "home")
    assert not is_within(tmp_path / "other", tmp_path / "home")


def test_is_writable(tmp_path: Path) -> None:
    assert is_writable(tmp_path / "new" / "dir")
    (tmp_path / "file").touch()
    assert not is_writable(tmp_path / "file")
    assert list((tmp_path / "new" / "dir").iterdir()) == []


@pytest.mark.skipif(os.name != "posix" or os.geteuid() == 0, reason="needs POSIX permissions")
def test_is_not_writable_in_read_only_parent(tmp_path: Path) -> None:
    parent = tmp_path / "ro"
    parent.mkdir(mode=0o500)
    assert not is_writable(parent / "child")
