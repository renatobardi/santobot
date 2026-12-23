from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from conftest import assert_nothing_new, names_in


@pytest.mark.parametrize("program", ["devin", "/usr/local/bin/devin", "devin.exe"])
async def test_no_test_can_start_the_users_devin(program: str) -> None:
    with pytest.raises(FileNotFoundError, match="tests never start the real Devin"):
        await asyncio.create_subprocess_exec(program, "--version")


def test_a_test_that_writes_into_the_real_folder_fails(tmp_path: Path) -> None:
    (tmp_path / "theirs.txt").write_text("x")
    before = names_in(tmp_path)
    assert_nothing_new(tmp_path, before)
    (tmp_path / "leaked.txt").write_text("x")
    with pytest.raises(AssertionError, match=r"leaked\.txt") as failed:
        assert_nothing_new(tmp_path, before)
    assert "theirs.txt" not in str(failed.value)
    assert names_in(tmp_path / "missing") == set()


def test_an_empty_scratch_file_of_chromes_is_not_a_leak(tmp_path: Path) -> None:
    """Chrome makes and drops one there at any download, wherever the download goes."""
    before = names_in(tmp_path)
    scratch = tmp_path / ".com.google.Chrome.Ab12cd"
    scratch.touch()
    assert_nothing_new(tmp_path, before)
    scratch.write_bytes(b"of the page")
    with pytest.raises(AssertionError, match="Ab12cd"):
        assert_nothing_new(tmp_path, before)
