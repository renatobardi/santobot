"""Bidirectional newline-delimited JSON-RPC 2.0 over asyncio streams."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

from santobot.providers.base import FsDenied, ProviderCrashed, ProviderError, ProviderTimeout

Handler = Callable[[dict[str, Any]], Awaitable[Any]]

_log = logging.getLogger(__name__)


class JsonRpcPeer:
    """One end of a JSON-RPC connection.

    Notifications are handled one at a time, in arrival order, so their handlers must not
    await a `request` on this peer. Incoming requests run as tasks and may stay pending.
    """

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._reader = reader
        self._writer = writer
        self._ids = itertools.count(1)
        self._pending: dict[int, tuple[asyncio.Future[Any], Callable[[], None] | None]] = {}
        self._requests: dict[str, Handler] = {}
        self._notifications: dict[str, Handler] = {}
        self._tasks: set[asyncio.Task[None]] = set()
        self._read_task: asyncio.Task[None] | None = None
        self._drain_lock = asyncio.Lock()
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def start(self) -> None:
        self._read_task = asyncio.create_task(self._read_loop())

    def on_request(self, method: str, handler: Handler) -> None:
        self._requests[method] = handler

    def on_notification(self, method: str, handler: Handler) -> None:
        self._notifications[method] = handler

    async def request(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float | None = None,  # noqa: ASYNC109
        on_response: Callable[[], None] | None = None,
    ) -> Any:
        """Send a request and return its result.

        `on_response` runs as soon as the response is read, before any later message is
        handled, which a plain `await` cannot guarantee.
        """
        request_id = next(self._ids)
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = (future, on_response)
        try:
            async with asyncio.timeout(timeout):
                await self._send({"id": request_id, "method": method, "params": params})
                return await future
        except TimeoutError:
            raise ProviderTimeout(f"no answer to {method} within {timeout}s") from None
        finally:
            self._pending.pop(request_id, None)

    async def notify(self, method: str, params: dict[str, Any]) -> None:
        await self._send({"method": method, "params": params})

    async def wait_closed(self) -> None:
        """Wait until the incoming stream has been fully consumed."""
        if self._read_task is not None:
            await asyncio.wait({self._read_task})

    async def close(self) -> None:
        """Stop reading and fail everything still pending. Idempotent."""
        self._shutdown()
        if self._read_task is not None:
            self._read_task.cancel()
            await asyncio.wait({self._read_task})
        self._writer.close()

    def _shutdown(self) -> None:
        self._closed = True
        for future, _ in self._pending.values():
            if not future.done():
                future.set_exception(ProviderCrashed("connection closed"))
        for task in self._tasks:
            task.cancel()

    async def _send(self, message: dict[str, Any]) -> None:
        if self._closed:
            raise ProviderCrashed("connection closed")
        try:
            self._writer.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())
            async with self._drain_lock:
                await self._writer.drain()
        except OSError as exc:
            raise ProviderCrashed("connection closed") from exc

    async def _read_loop(self) -> None:
        try:
            while line := await self._reader.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue
                if isinstance(message, dict):
                    await self._dispatch(message)
        except (OSError, ValueError) as exc:  # ValueError: line over the reader limit
            _log.warning("JSON-RPC stream failed: %s", type(exc).__name__)
        finally:
            self._shutdown()

    async def _dispatch(self, message: dict[str, Any]) -> None:
        method = message.get("method")
        if method is None:
            self._resolve(message)
        elif "id" in message:
            task = asyncio.create_task(
                self._answer(message["id"], method, message.get("params") or {})
            )
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        elif handler := self._notifications.get(method):
            try:
                await handler(message.get("params") or {})
            except Exception as exc:  # a bad handler must not stop the stream
                _log.warning("handler for %s failed: %s", method, type(exc).__name__)

    def _resolve(self, message: dict[str, Any]) -> None:
        entry = self._pending.pop(message.get("id"), None)  # type: ignore[arg-type]
        if entry is None or entry[0].done():
            return
        future, on_response = entry
        if on_response is not None:
            on_response()
        if error := message.get("error"):
            future.set_exception(ProviderError(str(error.get("message", "unknown error"))))
        else:
            future.set_result(message.get("result"))

    async def _answer(self, request_id: Any, method: str, params: dict[str, Any]) -> None:
        reply: dict[str, Any] = {"id": request_id}
        if handler := self._requests.get(method):
            try:
                reply["result"] = await handler(params)
            except FsDenied as exc:
                reply["error"] = {"code": -32000, "message": str(exc)}
            except Exception as exc:
                _log.warning("handler for %s failed: %s", method, type(exc).__name__)
                reply["error"] = {"code": -32603, "message": "Internal error"}
        else:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        with contextlib.suppress(ProviderCrashed):
            await self._send(reply)
