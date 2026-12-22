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

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    # Windows forgets who started whom once the parent exits, so `taskkill /T` no longer finds
    # the descendants. A job keeps them together for as long as its handle is open.
    _PROCESS_TERMINATE, _PROCESS_SET_QUOTA = 0x0001, 0x0100
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    _kernel32.CreateJobObjectW.argtypes = (wintypes.LPVOID, wintypes.LPCWSTR)
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    _kernel32.AssignProcessToJobObject.argtypes = (wintypes.HANDLE, wintypes.HANDLE)
    _kernel32.TerminateJobObject.argtypes = (wintypes.HANDLE, wintypes.UINT)
    _kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    _jobs: dict[int, int] = {}  # pid of the child -> handle of its job

    def adopt(pid: int) -> None:
        """Call right after spawning: lets `kill_tree` reach descendants that outlive `pid`."""
        job = _kernel32.CreateJobObjectW(None, None)
        process = _kernel32.OpenProcess(_PROCESS_TERMINATE | _PROCESS_SET_QUOTA, False, pid)
        if job and process and _kernel32.AssignProcessToJobObject(job, process):
            _jobs[pid] = job
        elif job:
            _kernel32.CloseHandle(job)
        if process:
            _kernel32.CloseHandle(process)

    def _kill_job(pid: int) -> None:
        job = _jobs.pop(pid, None)
        if job:
            _kernel32.TerminateJobObject(job, 1)
            _kernel32.CloseHandle(job)

else:

    def adopt(pid: int) -> None:
        """Call right after spawning. Nothing to do here: the process group already holds."""

    def _kill_job(pid: int) -> None:
        pass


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
        # The tree first, for whatever was started before the job existed; then the job.
        run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True, check=False)
        _kill_job(pid)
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
