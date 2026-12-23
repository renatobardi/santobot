from __future__ import annotations

import asyncio
import json
import os
import re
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


# Where Chrome saves when left to itself, as it is while the person has the browser: it asks the
# system for the folder, so changing ``HOME`` does not move it.
REAL_DOWNLOADS = Path.home() / "Downloads"


# Chrome makes one of these in the system's folder at any download, wherever that one goes, and
# drops it at once.
_SCRATCH = re.compile(r"\.(com\.google\.Chrome|com\.microsoft\.edgemac)\.\w+")


def _is_scratch(path: Path) -> bool:
    """An empty one, or one gone already: it holds nothing of anybody's."""
    if not _SCRATCH.fullmatch(path.name):
        return False
    try:
        return path.stat().st_size == 0
    except FileNotFoundError:
        return True


def names_in(folder: Path) -> set[str]:
    try:
        return {entry.name for entry in os.scandir(folder)}
    except FileNotFoundError:
        return set()


def assert_nothing_new(folder: Path, before: set[str]) -> None:
    """Only the new names are said: what else is there is nobody's business."""
    new = sorted(name for name in names_in(folder) - before if not _is_scratch(folder / name))
    assert not new, f"something was saved into {folder} during a test: {new}"


def _keep_downloads_in(profile: Path, root: Path) -> None:
    """Point the profile's download folder into ``root``, unless it already is inside it."""
    path = profile / "Default" / "Preferences"
    preferences = json.loads(path.read_text()) if path.exists() else {}
    download = preferences.setdefault("download", {})
    chosen = download.get("default_directory", "")
    if chosen and Path(chosen).is_relative_to(root):
        return
    folder = root / "chrome-downloads"
    folder.mkdir(exist_ok=True)
    download |= {"default_directory": str(folder), "prompt_for_download": False}
    preferences.setdefault("savefile", {})["default_directory"] = str(folder)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(preferences))


@pytest.fixture(autouse=True)
def downloads_stay_in_the_test(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Iterator[None]:
    """No browser a test launches can save into the person's own folder."""
    try:
        from playwright.async_api import BrowserType
    except ImportError:
        yield
        return
    real = BrowserType.launch_persistent_context

    def kept(self: Any, *args: Any, **options: Any) -> Any:
        _keep_downloads_in(Path(args[0] if args else options["user_data_dir"]), tmp_path)
        return real(self, *args, **options)

    monkeypatch.setattr(BrowserType, "launch_persistent_context", kept)
    drives_one = request.node.get_closest_marker("browser") is not None
    before = names_in(REAL_DOWNLOADS) if drives_one else set()
    yield
    if drives_one:
        assert_nothing_new(REAL_DOWNLOADS, before)
