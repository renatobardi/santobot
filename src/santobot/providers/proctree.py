"""Spawn a child in its own process group and kill it together with its descendants."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import sys
from collections.abc import Callable
from typing import Any

_POLL_S = 0.02


def spawn_kwargs(platform: str = sys.platform) -> dict[str, Any]:
    if platform == "win32":
        # The constant only exists on Windows builds of `subprocess`.
        return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)}
    return {"start_new_session": True}


def kill_tree(
    pid: int, *, platform: str = sys.platform, run: Callable[..., Any] = subprocess.run
) -> None:
    """Kill the process group led by `pid` (spawned with `spawn_kwargs`). Never raises if gone."""
    if platform == "win32":
        run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        return
    # macOS answers EPERM, not ESRCH, for a group made only of zombies.
    # Looked up dynamically: neither name exists on Windows builds, where mypy would reject them.
    killpg: Callable[[int, int], None] = getattr(os, "killpg")  # noqa: B009
    sigkill: int = getattr(signal, "SIGKILL")  # noqa: B009
    with contextlib.suppress(ProcessLookupError, PermissionError):
        killpg(pid, sigkill)


async def wait_exit(proc: asyncio.subprocess.Process) -> None:
    """Wait for the process itself to exit.

    Unlike `proc.wait()`, this does not also wait for its pipes, which a grandchild
    may keep open long after the child is gone.
    """
    while proc.returncode is None:  # noqa: ASYNC110 - there is no event to await
        await asyncio.sleep(_POLL_S)
