"""In-process scripted ``AgentProvider``, shaped after what the real Devin was seen doing."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any

from santobot.providers.base import (
    ClientHandlers,
    McpServerSpec,
    PermissionDecision,
    PermissionOption,
    PermissionRequest,
    ProviderCrashed,
    ProviderError,
    ProviderEvent,
    ProviderInfo,
    SessionInfo,
    TurnResult,
)

MODES = ("accept-edits", "smart", "ask", "plan", "bypass")
SANDBOX_MODES = ("autonomous", "plan")
OPTIONS = (
    PermissionOption("allow_once", "Allow", "allow_once"),
    PermissionOption("reject_once", "Reject", "reject_once"),
)

Script = Callable[["FakeProvider", str], Awaitable[None]]


async def say_ok(provider: FakeProvider, prompt: str) -> None:
    await provider.say("ok")


class FakeDevin:
    """The installed agent: its sessions outlive the processes (``spawned``)."""

    def __init__(self) -> None:
        self.script: Script = say_ok
        self.modes = MODES
        self.sandbox_modes = SANDBOX_MODES
        self.can_load = True
        self.honours_cancel = True
        self.crash_on_load = False
        self.on_open: Callable[[], Awaitable[None]] | None = None
        self.sessions: list[str] = []
        self.model_in_use: tuple[str | None, bool | None] = (None, None)
        self.spawned: list[FakeProvider] = []

    def factory(self, handlers: ClientHandlers, **options: Any) -> FakeProvider:
        provider = FakeProvider(self, handlers, **options)
        self.spawned.append(provider)
        return provider

    @property
    def last(self) -> FakeProvider:
        return self.spawned[-1]


class FakeProvider:
    name = "acp"

    def __init__(
        self,
        devin: FakeDevin,
        handlers: ClientHandlers,
        *,
        config_path: Path,
        sandbox: bool,
        model: str | None,
    ) -> None:
        self.devin = devin
        self.handlers = handlers
        self.config_path = config_path
        self.config = json.loads(config_path.read_text(encoding="utf-8"))
        self.sandbox = sandbox
        self.model = model
        self.cwd: Path | None = None
        self.mcp_servers: tuple[McpServerSpec, ...] = ()
        self.resume_asked: str | None = None
        self.mode: str | None = None
        self.modes_set: list[str] = []
        self.prompts: list[str] = []
        self.images: list[bytes] = []
        self.cancels = 0
        self.closed = False
        self._started = False
        self._chunks: list[str] = []
        self._over: asyncio.Future[str] | None = None
        self._permissions: set[asyncio.Task[PermissionDecision]] = set()

    @property
    def alive(self) -> bool:
        return self._started and not self.closed

    async def start(self) -> ProviderInfo:
        self._started = True
        return ProviderInfo(can_load_session=self.devin.can_load, raw={})

    async def open_session(
        self,
        *,
        cwd: Path,
        mcp_servers: Sequence[McpServerSpec] = (),
        resume_session_id: str | None = None,
    ) -> SessionInfo:
        self.cwd, self.mcp_servers = cwd, tuple(mcp_servers)
        self.resume_asked = resume_session_id
        if self.devin.on_open is not None:
            await self.devin.on_open()
        if self.closed:
            raise ProviderCrashed("connection closed")
        if resume_session_id and self.devin.crash_on_load:
            self.closed = True
            raise ProviderCrashed("connection closed")
        resumed = self.devin.can_load and resume_session_id in self.devin.sessions
        if resumed:
            assert resume_session_id is not None
            session_id = resume_session_id
            for kind in ("message", "tool_call"):
                data = {"text": "antiga", "tool_call_id": "old", "title": "old"}
                await self.handlers.on_event(ProviderEvent(kind, data, replay=True))
        else:
            session_id = f"s{len(self.devin.sessions) + 1}"
            self.devin.sessions.append(session_id)
        modes = self.devin.sandbox_modes if self.sandbox else self.devin.modes
        self.mode = modes[0]
        return SessionInfo(session_id, resumed, modes, self.mode, *self.devin.model_in_use)

    async def set_mode(self, mode_id: str) -> None:
        modes = self.devin.sandbox_modes if self.sandbox else self.devin.modes
        if mode_id not in modes:
            raise ProviderError(f"unknown mode: {mode_id}")
        self.modes_set.append(mode_id)
        self.mode = mode_id
        await self.handlers.on_event(ProviderEvent("mode", {"mode_id": mode_id}))

    async def prompt(self, text: str, images: Sequence[bytes] = ()) -> TurnResult:
        if self.closed:
            raise ProviderCrashed("connection closed")
        self.prompts.append(text)
        self.images += images
        self._chunks = []
        self._over = asyncio.get_running_loop().create_future()
        script = asyncio.ensure_future(self.devin.script(self, text))
        try:
            await asyncio.wait({script, self._over}, return_when=asyncio.FIRST_COMPLETED)
            if self._over.done():
                stop_reason = self._over.result()
            else:
                script.result()
                stop_reason = "end_turn"
        finally:
            script.cancel()
            self._over = None
        if stop_reason == "crashed":
            raise ProviderCrashed("connection closed")
        return TurnResult(stop_reason, "".join(self._chunks), {"tokens": 1})

    async def cancel(self) -> None:
        self.cancels += 1
        for task in self._permissions:
            task.cancel()
        if self.devin.honours_cancel:
            self._end("cancelled")

    async def close(self) -> None:
        self.closed = True
        for task in self._permissions:
            task.cancel()
        self._end("crashed")

    def _end(self, stop_reason: str) -> None:
        if self._over is not None and not self._over.done():
            self._over.set_result(stop_reason)

    # --- what scripts can do -------------------------------------------------------------

    async def crash(self) -> None:
        self.closed = True
        self._end("crashed")
        await asyncio.Event().wait()

    async def say(self, text: str) -> None:
        self._chunks.append(text)
        await self.handlers.on_event(ProviderEvent("message", {"text": text}))

    async def tool_call(self, call_id: str = "t1", title: str = "", **raw_input: Any) -> None:
        data = {
            "tool_call_id": call_id,
            "title": title,
            "tool_kind": "other",
            "command": raw_input.get("command"),
            "path": raw_input.get("file_path"),
            "raw_input": raw_input,
        }
        await self.handlers.on_event(ProviderEvent("tool_call", data))

    async def tool_update(self, status: str, output: str = "", call_id: str = "t1") -> None:
        data = {"tool_call_id": call_id, "status": status, "output": output}
        await self.handlers.on_event(ProviderEvent("tool_update", data))

    async def permission(
        self, rule: str = "", command: str | None = None, call_id: str = "t1", **raw_input: Any
    ) -> PermissionDecision:
        """Like the real one: no title, no kind and (normally) no raw input."""
        request = PermissionRequest(call_id, rule, command, "", None, raw_input, OPTIONS)
        task = asyncio.ensure_future(self.handlers.on_permission(request))
        self._permissions.add(task)
        try:
            return await task
        finally:
            self._permissions.discard(task)
