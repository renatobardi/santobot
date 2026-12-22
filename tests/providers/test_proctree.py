from __future__ import annotations

import asyncio
import os
import subprocess
from typing import Any

from fakes import is_running, wait_gone
from santobot.providers.proctree import kill_tree, spawn_kwargs


def test_spawn_kwargs_posix_starts_new_session() -> None:
    assert spawn_kwargs("darwin") == {"start_new_session": True}


def test_spawn_kwargs_windows_creates_process_group() -> None:
    assert spawn_kwargs("win32") == {"creationflags": 0x00000200}


async def test_kill_tree_kills_child_and_grandchild() -> None:
    proc = await asyncio.create_subprocess_exec(
        "sh", "-c", "sleep 30 & echo $!; wait", stdout=subprocess.PIPE, **spawn_kwargs()
    )
    assert proc.stdout is not None
    grandchild = int(await proc.stdout.readline())
    try:
        assert os.getpgid(proc.pid) == proc.pid
        kill_tree(proc.pid)
        assert await wait_gone(proc.pid, grandchild)
    finally:
        for pid in (proc.pid, grandchild):
            if is_running(pid):
                os.kill(pid, 9)


async def test_kill_tree_tolerates_dead_process() -> None:
    proc = await asyncio.create_subprocess_exec("true", **spawn_kwargs())
    await proc.wait()
    kill_tree(proc.pid)


def test_kill_tree_windows_uses_taskkill() -> None:
    calls: list[list[str]] = []

    def fake_run(argv: list[str], **kwargs: Any) -> None:
        calls.append(argv)

    kill_tree(1234, platform="win32", run=fake_run)
    assert calls == [["taskkill", "/T", "/F", "/PID", "1234"]]
