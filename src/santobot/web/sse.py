"""Live events over Server-Sent Events. There is no replay: pages reload their history."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from santobot.bus import EventBus
from santobot.core import Core

PING_S = 15.0


class EventStream(Response):
    """Bus events until the client leaves or the server shuts down.

    It watches for both itself, instead of relying on how the framework happens to finish a
    generator, so that no subscription outlives its page.
    """

    media_type = "text/event-stream"

    def __init__(
        self,
        bus: EventBus,
        closing: asyncio.Event,
        agent_id: str | None,
        notice: Callable[[dict[str, Any]], dict[str, Any] | None],
    ) -> None:
        super().__init__()
        del self.headers["content-length"]
        self._bus = bus
        self._closing = closing
        self._agent_id = agent_id
        self._notice = notice

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def body(text: str, *, more: bool = True) -> None:
            await send({"type": "http.response.body", "body": text.encode(), "more_body": more})

        # Before the headers: whatever happens once the page sees the stream open is delivered.
        async with self._bus.subscribe() as events:
            over = {
                asyncio.ensure_future(_disconnected(receive)),
                asyncio.ensure_future(self._closing.wait()),
            }
            upcoming = asyncio.ensure_future(anext(events))
            try:
                await send(
                    {
                        "type": "http.response.start",
                        "status": self.status_code,
                        "headers": self.raw_headers,
                    }
                )
                await body(": conectado\n\n")
                while True:
                    done, _ = await asyncio.wait(
                        {upcoming, *over}, timeout=PING_S, return_when=asyncio.FIRST_COMPLETED
                    )
                    if done & over:
                        break
                    if not done:
                        await body(": ping\n\n")
                        continue
                    event = upcoming.result()
                    upcoming = asyncio.ensure_future(anext(events))
                    if self._agent_id in (None, event["agent_id"]):
                        # Only the stream every page follows. A copy: the event is shared.
                        if self._agent_id is None and (told := self._notice(event)):
                            event = {**event, "notice": told}
                        # json.dumps leaves no raw newline, so the data is always one line.
                        await body(f"event: {event['kind']}\ndata: {json.dumps(event)}\n\n")
                await body("", more=False)
            finally:
                for task in (upcoming, *over):
                    task.cancel()


def event_stream(request: Request, agent_id: str | None = None) -> Response:
    core: Core = request.app.state.core
    return EventStream(core.bus, request.app.state.closing, agent_id, core.notices.about)


async def _disconnected(receive: Receive) -> None:
    while (await receive())["type"] != "http.disconnect":
        pass
