from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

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
