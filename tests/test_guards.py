from __future__ import annotations

import asyncio

import pytest


@pytest.mark.parametrize("program", ["devin", "/usr/local/bin/devin", "devin.exe"])
async def test_no_test_can_start_the_users_devin(program: str) -> None:
    with pytest.raises(FileNotFoundError, match="tests never start the real Devin"):
        await asyncio.create_subprocess_exec(program, "--version")
