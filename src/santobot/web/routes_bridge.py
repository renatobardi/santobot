"""The core side of the MCP bridge. ``auth.Guard`` has already mapped the token to its agent."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import PlainTextResponse, Response

from santobot.computer.capture import png_size
from santobot.core import Core
from santobot.redact import redact
from santobot.tools import Image, JsonDict, ToolError, ToolResult

router = APIRouter(prefix="/bridge")

_LOGGED_CHARS = 2000


@router.get("/tools")
async def list_tools(request: Request) -> Response:
    core: Core = request.app.state.core
    return _json({"tools": core.tools.describe()})


@router.post("/tools/{name}")
async def call_tool(request: Request, name: str) -> Response:
    arguments = _arguments(await request.body())
    if arguments is None:
        return PlainTextResponse("expected a JSON object with an object 'arguments'", 400)
    core: Core = request.app.state.core
    agent_id: str = request.state.agent_id
    core.audit.record(
        "tool.invoked", agent_id=agent_id, payload={"tool": name, "arguments": arguments}
    )
    result, is_error = await _call(core, agent_id, name, arguments, request.app.state.closing)
    text, images = (result.text, result.images) if isinstance(result, ToolResult) else (result, ())
    # Redacted before it is cut: half a secret would no longer be recognised.
    logged = {"tool": name, "is_error": is_error, "text": redact(text)[:_LOGGED_CHARS]}
    reply: JsonDict = {"text": text, "is_error": is_error}
    if images:
        logged["images"] = [_summary(image) for image in images]  # never the bytes
        reply["images"] = [base64.b64encode(image.png).decode() for image in images]
    core.audit.record("tool.returned", agent_id=agent_id, payload=logged)
    return _json(reply)


def _summary(image: Image) -> JsonDict:
    width, height = png_size(image.png)
    return {
        "path": image.path,
        "bytes": len(image.png),
        "sha256": hashlib.sha256(image.png).hexdigest(),
        "width": width,
        "height": height,
    }


async def _call(
    core: Core, agent_id: str, name: str, arguments: JsonDict, closing: asyncio.Event
) -> tuple[str | ToolResult, bool]:
    """Result and error flag. A tool may wait hours for the human, but not past the shutdown."""
    call = asyncio.create_task(core.tools.call(agent_id, name, arguments))
    shutdown = asyncio.create_task(closing.wait())
    try:
        await asyncio.wait({call, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        if call.done():
            return call.result(), False
        return "O SantoBot está encerrando.", True
    except ToolError as exc:
        return str(exc), True
    finally:
        shutdown.cancel()
        call.cancel()
        await asyncio.wait({call})


def _arguments(body: bytes) -> JsonDict | None:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return None
    arguments = data.get("arguments") if isinstance(data, dict) else None
    return arguments if isinstance(arguments, dict) else None


def _json(data: Any) -> Response:
    # Escaped to ASCII: a tool's text may hold lone surrogates, which UTF-8 cannot carry.
    return Response(json.dumps(data), media_type="application/json")
