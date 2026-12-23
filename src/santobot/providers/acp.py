"""`devin acp` adapter: the Agent Client Protocol over the child's stdio."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from santobot import __version__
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
from santobot.providers.jsonrpc import JsonRpcPeer
from santobot.providers.proctree import adopt, kill_tree, spawn_kwargs, wait_exit

_LINE_LIMIT = 32 * 1024 * 1024  # file contents travel inside a single line
_BASE64_PNG = re.compile(r"iVBORw0KGgo[A-Za-z0-9+/=]*")  # every PNG in base64 starts like this
_REQUEST_TIMEOUT_S = 120.0  # every request but session/prompt
_EXIT_GRACE_S = 1.0
_CANCELLED = {"outcome": {"outcome": "cancelled"}}


def _model_in_use(options: list[dict[str, Any]]) -> tuple[str | None, bool | None]:
    """The session's model and whether it takes images; Devin does not always say."""
    for option in options:
        if option.get("id") == "model":
            current = option.get("currentValue")
            for choice in option.get("options") or ():
                if choice.get("value") == current:
                    return current, (choice.get("_meta") or {}).get("cognition.ai/supportsImages")
            return current, None
    return None, None


class AcpProvider:
    name = "acp"

    def __init__(
        self,
        handlers: ClientHandlers,
        *,
        command: Sequence[str] = ("devin",),
        config_path: Path | None = None,
        sandbox: bool = False,
        model: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._handlers = handlers
        self._argv = [*command]
        if config_path:
            self._argv += ["--config", str(config_path)]
        self._argv.append("acp")
        if model:
            self._argv += ["--model", model]
        self._env = dict(env or {})
        if sandbox:
            self._env["DEVIN_SANDBOX"] = "true"
        self._proc: asyncio.subprocess.Process | None = None
        self._peer: JsonRpcPeer | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._can_load = False
        self._image_prompts = False
        self._session_id: str | None = None
        self._replaying = False
        self._chunks: list[str] = []
        self._busy = False
        self._cancelled = False
        self._permissions: set[asyncio.Task[PermissionDecision]] = set()

    @property
    def alive(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and self._peer is not None
            and not self._peer.closed
        )

    async def start(self) -> ProviderInfo:
        try:
            proc = await asyncio.create_subprocess_exec(
                *self._argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,  # noisy logging, never parsed
                env={**os.environ, **self._env},
                limit=_LINE_LIMIT,
                **spawn_kwargs(),
            )
        except OSError as exc:
            raise ProviderError(f"could not start the agent: {exc}") from exc
        adopt(proc.pid)
        assert proc.stdin is not None and proc.stdout is not None
        peer = JsonRpcPeer(proc.stdout, proc.stdin)
        peer.on_notification("session/update", self._on_update)
        peer.on_request("session/request_permission", self._on_permission)
        peer.on_request("fs/read_text_file", self._on_read)
        peer.on_request("fs/write_text_file", self._on_write)
        peer.start()
        self._proc, self._peer = proc, peer
        self._watcher = asyncio.create_task(self._watch(proc, peer))
        try:
            result = await self._request(
                "initialize",
                {
                    "protocolVersion": 1,
                    "clientCapabilities": {
                        "fs": {"readTextFile": True, "writeTextFile": True},
                        "terminal": False,
                    },
                    "clientInfo": {"name": "santobot", "version": __version__},
                },
            )
        except BaseException:
            await self.close()
            raise
        capabilities = result.get("agentCapabilities", {})
        self._can_load = bool(capabilities.get("loadSession"))
        self._image_prompts = bool(capabilities.get("promptCapabilities", {}).get("image"))
        return ProviderInfo(can_load_session=self._can_load, raw=result)

    async def open_session(
        self,
        *,
        cwd: Path,
        mcp_servers: Sequence[McpServerSpec] = (),
        resume_session_id: str | None = None,
    ) -> SessionInfo:
        params: dict[str, Any] = {
            "cwd": str(cwd),
            "mcpServers": [
                {
                    "name": server.name,
                    "command": server.command,
                    "args": list(server.args),
                    "env": [{"name": k, "value": v} for k, v in server.env.items()],
                }
                for server in mcp_servers
            ],
        }
        if resume_session_id and self._can_load:
            self._session_id = resume_session_id
            self._replaying = True
            try:
                result = await self._request(
                    "session/load",
                    {"sessionId": resume_session_id, **params},
                    on_response=self._end_replay,
                )
            except ProviderCrashed:
                raise
            except ProviderError:
                # Unknown or unreadable session: start a new one. The replay may still come.
                self._session_id = None
            else:
                return self._session_info(resume_session_id, True, result or {})
            finally:
                self._replaying = False
        result = await self._request("session/new", params)
        self._session_id = result["sessionId"]
        return self._session_info(result["sessionId"], False, result)

    async def set_mode(self, mode_id: str) -> None:
        await self._request(
            "session/set_mode", {"sessionId": self._require_session(), "modeId": mode_id}
        )

    async def prompt(self, text: str, images: Sequence[bytes] = ()) -> TurnResult:
        session_id = self._require_session()
        if self._busy:
            raise ProviderError("a prompt is already in progress")
        self._busy, self._cancelled, self._chunks = True, False, []
        # https://agentclientprotocol.com/protocol/content, "Image content".
        blocks = [{"type": "text", "text": text}] + [
            {"type": "image", "mimeType": "image/png", "data": base64.b64encode(png).decode()}
            for png in images
        ]
        try:
            result = await self._require_peer().request(
                "session/prompt", {"sessionId": session_id, "prompt": blocks}
            )
            return TurnResult(
                stop_reason=result["stopReason"],
                text="".join(self._chunks),
                usage=result.get("usage") or {},
            )
        finally:
            self._busy = self._cancelled = False

    async def cancel(self) -> None:
        if self._peer is None or self._session_id is None:
            return
        self._cancelled = self._busy
        with contextlib.suppress(ProviderCrashed):
            await self._peer.notify("session/cancel", {"sessionId": self._session_id})
        for task in self._permissions:
            task.cancel()

    async def close(self) -> None:
        proc, peer = self._proc, self._peer
        if proc is None or peer is None:
            return
        self._proc = None
        assert proc.stdin is not None
        proc.stdin.close()
        try:
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_EXIT_GRACE_S):
                    await wait_exit(proc)
        finally:  # even if cancelled, or after a clean exit: descendants may linger
            kill_tree(proc.pid)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_EXIT_GRACE_S):
                await proc.wait()
        await peer.close()
        if self._watcher is not None:
            self._watcher.cancel()

    async def _watch(self, proc: asyncio.subprocess.Process, peer: JsonRpcPeer) -> None:
        """Fail pending requests when the agent dies, even if a descendant holds its pipes."""
        await wait_exit(proc)
        kill_tree(proc.pid)
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout(_EXIT_GRACE_S):
                await peer.wait_closed()  # let buffered output be handled first
        await peer.close()

    def _require_peer(self) -> JsonRpcPeer:
        if self._peer is None:
            raise ProviderError("provider not started")
        return self._peer

    def _require_session(self) -> str:
        if self._session_id is None:
            raise ProviderError("no open session")
        return self._session_id

    async def _request(self, method: str, params: dict[str, Any], **kwargs: Any) -> Any:
        return await self._require_peer().request(
            method, params, timeout=_REQUEST_TIMEOUT_S, **kwargs
        )

    def _end_replay(self) -> None:
        self._replaying = False

    def _session_info(self, session_id: str, resumed: bool, result: dict[str, Any]) -> SessionInfo:
        modes = result.get("modes") or {}
        model, sees_images = _model_in_use(result.get("configOptions") or [])
        return SessionInfo(
            session_id=session_id,
            resumed=resumed,
            available_modes=tuple(m["id"] for m in modes.get("availableModes", [])),
            current_mode=modes.get("currentModeId"),
            model=model,
            # Without the capability no picture may be sent, whatever the model takes.
            sees_images=sees_images if self._image_prompts else False,
        )

    async def _on_update(self, params: dict[str, Any]) -> None:
        if params["sessionId"] != self._session_id:
            return
        event = _to_event(params["update"], self._replaying)
        if event.kind == "message" and not event.replay:
            self._chunks.append(event.data["text"])
        await self._handlers.on_event(event)

    async def _on_permission(self, params: dict[str, Any]) -> dict[str, Any]:
        if self._cancelled:
            return _CANCELLED
        request = _to_permission(params)
        task = asyncio.ensure_future(self._handlers.on_permission(request))
        self._permissions.add(task)
        try:
            await asyncio.wait({task})
        finally:
            self._permissions.discard(task)
            task.cancel()  # no-op unless the connection is going away
        if task.cancelled() or self._cancelled:
            return _CANCELLED
        # Only one-off options: an "always" answer would make Devin persist a rule.
        wanted = "allow_once" if task.result() is PermissionDecision.ALLOW else "reject_once"
        for option in request.options:
            if option.kind == wanted:
                return {"outcome": {"outcome": "selected", "optionId": option.option_id}}
        return _CANCELLED  # fail closed

    async def _on_read(self, params: dict[str, Any]) -> dict[str, str]:
        content = await self._handlers.read_text_file(
            params["path"], params.get("line"), params.get("limit")
        )
        return {"content": content}

    async def _on_write(self, params: dict[str, Any]) -> None:
        await self._handlers.write_text_file(params["path"], params["content"])


def _to_event(update: dict[str, Any], replay: bool) -> ProviderEvent:
    kind = update.get("sessionUpdate", "")
    content = update.get("content")
    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        if isinstance(content, dict) and content.get("type") == "text":
            name = "message" if kind == "agent_message_chunk" else "thought"
            return ProviderEvent(name, {"text": content["text"]}, replay)
    elif kind == "tool_call":
        raw = update.get("rawInput") or {}
        paths = _paths(update)
        data = {
            "tool_call_id": update["toolCallId"],
            "title": update.get("title", ""),
            "tool_kind": update.get("kind"),
            "command": raw.get("command"),
            "path": paths[0] if paths else None,
            "paths": paths,
            "raw_input": raw,
        }
        return ProviderEvent("tool_call", data, replay)
    elif kind == "tool_call_update":
        output = "\n".join(
            block["content"]["text"]
            for block in content or []
            if block.get("type") == "content" and block["content"].get("type") == "text"
        )
        # Image blocks are left out above, but an agent may spell a picture out as text.
        output = _BASE64_PNG.sub("[imagem PNG]", output)
        data = {
            "tool_call_id": update["toolCallId"],
            "status": update.get("status", ""),
            "output": output,
        }
        return ProviderEvent("tool_update", data, replay)
    elif kind == "current_mode_update":
        return ProviderEvent("mode", {"mode_id": update["currentModeId"]}, replay)
    elif kind == "usage_update":
        return ProviderEvent("usage", update, replay)
    return ProviderEvent("other", {"type": kind, "raw": update}, replay)


def _paths(call: dict[str, Any]) -> list[str]:
    """Every file a tool call names, each once."""
    raw = call.get("rawInput") or {}
    found = [raw.get("file_path"), *(place.get("path") for place in call.get("locations") or [])]
    return list(dict.fromkeys(path for path in found if path))


def _to_permission(params: dict[str, Any]) -> PermissionRequest:
    call = params["toolCall"]
    meta = call.get("_meta") or {}
    raw = call.get("rawInput") or {}
    return PermissionRequest(
        tool_call_id=call["toolCallId"],
        rule=meta.get("cognition.ai/permissionRule", ""),
        command=meta.get("cognition.ai/editableCommand") or raw.get("command"),
        title=call.get("title", ""),
        tool_kind=call.get("kind"),
        raw_input=raw,
        options=tuple(
            PermissionOption(o["optionId"], o.get("name", ""), o["kind"]) for o in params["options"]
        ),
        paths=tuple(_paths(call)),
    )
