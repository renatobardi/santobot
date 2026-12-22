from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path, PurePath
from typing import Any

import pytest

from santobot.db import Database


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database.open(tmp_path / "santobot.db")
    yield database
    database.close()


@pytest.fixture(autouse=True)
async def _hang_guard() -> AsyncIterator[None]:
    """Fail a test stuck on an await instead of holding the whole run (CI has no terminal)."""
    loop = asyncio.get_running_loop()
    guard = loop.call_later(120, lambda: [task.cancel() for task in asyncio.all_tasks(loop)])
    yield
    guard.cancel()


@pytest.fixture(autouse=True)
def _no_real_devin(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whatever a test forgets to replace, the user's own Devin is never started (nor paid for)."""
    spawn = asyncio.create_subprocess_exec

    async def guarded(program: Any, *args: Any, **options: Any) -> asyncio.subprocess.Process:
        if PurePath(str(program)).stem.casefold() == "devin":
            raise FileNotFoundError(f"tests never start the real Devin: {program}")
        return await spawn(program, *args, **options)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", guarded)
