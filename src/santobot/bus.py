"""In-process fan-out of events to live UI streams.

Not thread-safe: use it from the event loop thread only.
"""

from __future__ import annotations

import asyncio
from types import TracebackType
from typing import Any, Self

_MAX_PENDING = 1000


class Subscription:
    """One subscriber's bounded backlog. Receives events from the moment it is created."""

    def __init__(self, subscribers: set[Subscription]) -> None:
        self._subscribers = subscribers
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(_MAX_PENDING)
        subscribers.add(self)

    def _push(self, event: dict[str, Any]) -> None:
        if self._queue.full():
            self._queue.get_nowait()  # a slow reader loses the oldest, never blocks us
        self._queue.put_nowait(event)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._subscribers.discard(self)

    def __aiter__(self) -> Self:
        return self

    async def __anext__(self) -> dict[str, Any]:
        if self._queue.empty() and self not in self._subscribers:
            raise StopAsyncIteration
        return await self._queue.get()


class EventBus:
    def __init__(self) -> None:
        self._subscribers: set[Subscription] = set()

    def subscribe(self) -> Subscription:
        return Subscription(self._subscribers)

    def publish(self, event: dict[str, Any]) -> None:
        for subscriber in tuple(self._subscribers):
            subscriber._push(event)
