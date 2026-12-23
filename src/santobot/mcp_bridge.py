"""Stdio MCP server that forwards ``tools/list`` and ``tools/call`` to the SantoBot core.

Deliberately dumb: the tool registry lives in the core, reached over HTTP on 127.0.0.1.
Run as ``python -m santobot.mcp_bridge``; stdout carries only JSON-RPC messages.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
import urllib.error
import urllib.request
from http.client import HTTPException, HTTPMessage
from typing import IO, Any, TextIO

from santobot import __version__

JsonDict = dict[str, Any]

_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
_BASE_URL = re.compile(r"http://127\.0\.0\.1(:[0-9]{1,5})?/?")
_TOOL_NAME = re.compile(r"[a-z0-9_]+")
_LIST_TIMEOUT = 10.0
_CALL_TIMEOUT = 3600.0  # a call may block while the human approves something
_UNAUTHORISED = "bridge not authorised"
_UNAVAILABLE = "santobot core unavailable"

_PARSE_ERROR = -32700
_INVALID_REQUEST = -32600
_METHOD_NOT_FOUND = -32601
_INVALID_PARAMS = -32602
_INTERNAL_ERROR = -32603


class _RpcError(Exception):
    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


class _CoreError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the bearer token to another address."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> None:
        return None


def _error(msg_id: Any, code: int, message: str) -> JsonDict:
    return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}


class Bridge:
    def __init__(
        self, url: str, token: str, opener: urllib.request.OpenerDirector | None = None
    ) -> None:
        if not _BASE_URL.fullmatch(url):
            raise ValueError("SANTOBOT_BRIDGE_URL must be http://127.0.0.1[:port]")
        self._url = url.rstrip("/")
        self._token = token
        # The empty ProxyHandler stops HTTP_PROXY & co. from seeing the token.
        self._opener = opener or urllib.request.build_opener(
            urllib.request.ProxyHandler({}), _NoRedirect()
        )

    def handle(self, message: JsonDict) -> JsonDict | None:
        """Answer one JSON-RPC message; ``None`` when no response is due."""
        method = message.get("method")
        if "id" not in message:
            return None  # notification
        msg_id = message["id"]
        if method is None and ("result" in message or "error" in message):
            return None  # a response; we never send requests
        if not isinstance(method, str):
            return _error(msg_id, _INVALID_REQUEST, "invalid request")
        try:
            result = self._dispatch(method, message.get("params"))
        except _RpcError as exc:
            return _error(msg_id, exc.code, str(exc))
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method: str, params: Any) -> JsonDict:
        if method == "initialize":
            requested = params.get("protocolVersion") if isinstance(params, dict) else None
            return {
                "protocolVersion": requested
                if requested in _PROTOCOL_VERSIONS
                else _PROTOCOL_VERSIONS[-1],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "santobot", "version": __version__},
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return self._list_tools()
        if method == "tools/call":
            return self._call_tool(params)
        raise _RpcError(_METHOD_NOT_FOUND, "method not found")

    def _list_tools(self) -> JsonDict:
        try:
            tools = self._request("/bridge/tools", None, _LIST_TIMEOUT).get("tools")
            if not isinstance(tools, list):
                raise _CoreError(_UNAVAILABLE)
        except _CoreError as exc:
            raise _RpcError(_INTERNAL_ERROR, str(exc)) from exc
        return {"tools": tools}

    def _call_tool(self, params: Any) -> JsonDict:
        if not isinstance(params, dict):
            raise _RpcError(_INVALID_PARAMS, "params must be an object")
        name = params.get("name")
        # The name goes into the URL path: nothing that could reach another endpoint.
        if not isinstance(name, str) or not _TOOL_NAME.fullmatch(name):
            raise _RpcError(_INVALID_PARAMS, "invalid tool name")
        arguments = params.get("arguments", {})
        if not isinstance(arguments, dict):
            raise _RpcError(_INVALID_PARAMS, "arguments must be an object")
        try:
            reply = self._request(f"/bridge/tools/{name}", {"arguments": arguments}, _CALL_TIMEOUT)
            text, is_error = reply.get("text"), reply.get("is_error")
            images = reply.get("images", [])  # base64 PNGs, only sent when there are any
            if not (
                isinstance(text, str)
                and isinstance(is_error, bool)
                and isinstance(images, list)
                and all(isinstance(data, str) for data in images)
            ):
                raise _CoreError(_UNAVAILABLE)
        except _CoreError as exc:
            text, is_error, images = str(exc), True, []
        pictures = [{"type": "image", "data": data, "mimeType": "image/png"} for data in images]
        return {"content": [{"type": "text", "text": text}, *pictures], "isError": is_error}

    def _request(self, path: str, body: JsonDict | None, timeout: float) -> JsonDict:
        """GET ``path``, or POST ``body`` to it, and return the JSON object answered."""
        headers = {"Authorization": f"Bearer {self._token}"}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode()
        request = urllib.request.Request(  # noqa: S310 - URL checked in __init__
            self._url + path, data=data, headers=headers
        )
        try:
            with self._opener.open(request, timeout=timeout) as response:
                reply = json.loads(response.read())
        except urllib.error.HTTPError as exc:
            raise _CoreError(_UNAUTHORISED if exc.code in (401, 403) else _UNAVAILABLE) from exc
        except (OSError, HTTPException, ValueError, RecursionError) as exc:
            # The message stays generic: the original may quote the Authorization header.
            raise _CoreError(_UNAVAILABLE) from exc
        if not isinstance(reply, dict):
            raise _CoreError(_UNAVAILABLE)
        return reply


def _serve(bridge: Bridge, lines: IO[bytes], out: TextIO) -> None:
    """Answer ``lines`` until EOF, running each ``tools/call`` on its own thread."""
    lock = threading.Lock()
    closed = False

    def write(response: JsonDict | None) -> None:
        if response is None:
            return
        # json.dumps escapes to ASCII, so the output is UTF-8 whatever the locale.
        data = json.dumps(response) + "\n"
        with lock:
            if not closed:
                out.write(data)
                out.flush()

    def answer(message: JsonDict) -> None:
        write(bridge.handle(message))

    for line in lines:
        if not line.strip():
            continue
        try:
            message = json.loads(line.decode("utf-8"))
        except (ValueError, RecursionError):
            write(_error(None, _PARSE_ERROR, "parse error"))
            continue
        if not isinstance(message, dict):
            write(_error(None, _INVALID_REQUEST, "invalid request"))
        elif message.get("method") == "tools/call":
            # May block for an hour. Daemon: a call in flight must not delay the exit.
            threading.Thread(target=answer, args=(message,), daemon=True).start()
        else:
            answer(message)
    # Results still to come are dropped, and no thread is cut off in the middle of a write.
    with lock:
        closed = True


def main() -> int:
    url = os.environ.get("SANTOBOT_BRIDGE_URL")
    token = os.environ.get("SANTOBOT_BRIDGE_TOKEN")
    if not url or not token:
        print(
            "santobot bridge: SANTOBOT_BRIDGE_URL and SANTOBOT_BRIDGE_TOKEN are required",
            file=sys.stderr,
        )
        return 2
    try:
        bridge = Bridge(url, token)
    except ValueError as exc:
        print(f"santobot bridge: {exc}", file=sys.stderr)
        return 2
    _serve(bridge, sys.stdin.buffer, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
