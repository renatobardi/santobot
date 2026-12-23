"""The core side of the MCP bridge. ``auth.Guard`` has already mapped the token to its agent."""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

from fastapi import APIRouter, Request
from starlette.responses import PlainTextResponse, Response

from santobot.core import Core
from santobot.tools import JsonDict, ToolError, ToolResult

router = APIRouter(prefix="/bridge")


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
    closing: asyncio.Event = request.app.state.closing
    result, is_error = await core.tools.invoke(
        agent_id, name, arguments, call=lambda: _call(core, agent_id, name, arguments, closing)
    )
    text, images = (result.text, result.images) if isinstance(result, ToolResult) else (result, ())
    reply: JsonDict = {"text": text, "is_error": is_error}
    if images:
        reply["images"] = [base64.b64encode(image.png).decode() for image in images]
    return _json(reply)


async def _call(
    core: Core, agent_id: str, name: str, arguments: JsonDict, closing: asyncio.Event
) -> str | ToolResult:
    """A tool may wait hours for the human, but not past the shutdown."""
    call = asyncio.create_task(core.tools.call(agent_id, name, arguments))
    shutdown = asyncio.create_task(closing.wait())
    try:
        await asyncio.wait({call, shutdown}, return_when=asyncio.FIRST_COMPLETED)
        if call.done():
            return call.result()
        raise ToolError("O SantoBot está encerrando.")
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
