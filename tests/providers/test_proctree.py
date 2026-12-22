from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Any

from fakes import is_running, wait_gone
from santobot.providers.proctree import adopt, kill_tree, spawn_kwargs


def test_spawn_kwargs_posix_starts_new_session() -> None:
    assert spawn_kwargs("darwin") == {"start_new_session": True}


def test_spawn_kwargs_windows_creates_process_group() -> None:
    assert spawn_kwargs("win32") == {"creationflags": 0x00000200}


SLEEPER = "import time; time.sleep(30)"
# A child that starts a grandchild, tells its pid and then stays ({0}) or leaves.
PARENT = (
    "import subprocess, sys, time\n"
    f"child = subprocess.Popen([sys.executable, '-c', {SLEEPER!r}])\n"
    "print(child.pid, flush=True)\n"
    "{0}"
)


async def family(then: str) -> tuple[asyncio.subprocess.Process, int]:
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-c", PARENT.format(then), stdout=subprocess.PIPE, **spawn_kwargs()
    )
    adopt(proc.pid)
    assert proc.stdout is not None
    return proc, int(await proc.stdout.readline())


async def test_kill_tree_kills_child_and_grandchild() -> None:
    proc, grandchild = await family("time.sleep(30)")
    try:
        assert is_running(proc.pid) and is_running(grandchild)
        kill_tree(proc.pid)
        assert await wait_gone(proc.pid, grandchild)
    finally:
        kill_tree(proc.pid)


async def test_kill_tree_reaches_a_grandchild_whose_parent_is_gone() -> None:
    proc, grandchild = await family("")
    try:
        assert await wait_gone(proc.pid)
        assert is_running(grandchild)
        kill_tree(proc.pid)
        assert await wait_gone(grandchild)
    finally:
        kill_tree(proc.pid)


async def test_kill_tree_tolerates_dead_process() -> None:
    proc = await asyncio.create_subprocess_exec(sys.executable, "-c", "", **spawn_kwargs())
    await proc.wait()
    kill_tree(proc.pid)


def test_kill_tree_windows_uses_taskkill() -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> None:
        calls.append(argv)

    kill_tree(1234, platform="win32", run=fake_run)
    assert calls == [["taskkill", "/T", "/F", "/PID", "1234"]]
