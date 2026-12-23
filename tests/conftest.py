from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path, PurePath
from typing import Any

import pytest

from santobot.db import Database

# What each launch of a browser asked for, before it was forced to be windowless.
ASKED_HEADLESS: list[bool] = []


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


@pytest.fixture(autouse=True)
def asked_headless(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """No test opens a window: every launch is headless, whatever was asked, and noted."""
    ASKED_HEADLESS.clear()
    try:
        from playwright.async_api import BrowserType
    except ImportError:
        return ASKED_HEADLESS

    def force(name: str) -> None:
        real = getattr(BrowserType, name)

        def forced(self: Any, *args: Any, **options: Any) -> Any:
            ASKED_HEADLESS.append(options.get("headless", True))
            return real(self, *args, **{**options, "headless": True})

        monkeypatch.setattr(BrowserType, name, forced)

    force("launch")
    force("launch_persistent_context")
    return ASKED_HEADLESS
