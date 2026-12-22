"""Fake Devin binaries plus the helpers shared by the provider tests."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

from santobot.providers.base import (
    FsDenied,
    PermissionDecision,
    PermissionRequest,
    ProviderEvent,
)

# Mode of a file only its owner may use. Windows has no such mode bits: there a file is
# private by where it is kept (the user's profile).
PRIVATE = 0o600 if os.name == "posix" else 0o666


def is_running(pid: int) -> bool:
    """True while the pid exists and is not a zombie."""
    if sys.platform == "win32":
        listing = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH", "/FO", "CSV"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
        return f'"{pid}"' in listing
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


async def wait_gone(*pids: int) -> bool:
    for _ in range(100):
        if not any(is_running(p) for p in pids):
            return True
        await asyncio.sleep(0.02)
    return False


class Handlers:
    def __init__(self) -> None:
        self.events: list[ProviderEvent] = []
        self.permissions: list[PermissionRequest] = []
        self.reads: list[tuple[str, int | None, int | None]] = []
        self.writes: list[tuple[str, str]] = []
        self.decision: PermissionDecision | None = PermissionDecision.ALLOW
        self.asked = asyncio.Event()
        self.permission_cancelled = False

    async def on_event(self, event: ProviderEvent) -> None:
        self.events.append(event)

    async def on_permission(self, request: PermissionRequest) -> PermissionDecision:
        self.permissions.append(request)
        self.asked.set()
        if self.decision is None:  # a human who never answers
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                self.permission_cancelled = True
                raise
        assert self.decision is not None
        return self.decision

    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str:
        if "secret" in path:
            raise FsDenied("access denied: secret")
        self.reads.append((path, line, limit))
        return "CLIENT-SIDE-CONTENT-42\n"

    async def write_text_file(self, path: str, content: str) -> None:
        if "secret" in path:
            raise FsDenied("access denied: secret")
        self.writes.append((path, content))
