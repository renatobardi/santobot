from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from santobot.paths import ensure_private_dir, santobot_home

posix = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def test_home_from_env(tmp_path: Path) -> None:
    assert santobot_home({"SANTOBOT_HOME": str(tmp_path)}) == tmp_path


@pytest.mark.parametrize("env", [{}, {"SANTOBOT_HOME": ""}])
def test_home_defaults_to_user_dir(env: dict[str, str]) -> None:
    assert santobot_home(env) == Path.home() / ".santobot"


def test_ensure_private_dir_creates_parents(tmp_path: Path) -> None:
    target = tmp_path / "a" / "b"
    assert ensure_private_dir(target) == target
    assert target.is_dir()


@posix
def test_ensure_private_dir_tightens_existing(tmp_path: Path) -> None:
    target = tmp_path / "open"
    target.mkdir()
    target.chmod(0o755)
    ensure_private_dir(target)
    assert stat.S_IMODE(target.stat().st_mode) == 0o700
