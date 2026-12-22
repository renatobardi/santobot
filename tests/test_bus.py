from __future__ import annotations

import asyncio

from santobot.bus import EventBus


async def test_fan_out_to_every_subscriber() -> None:
    bus = EventBus()
    async with bus.subscribe() as a, bus.subscribe() as b:
        bus.publish({"n": 1})
        assert await asyncio.wait_for(anext(a), 0.2) == {"n": 1}
        assert await asyncio.wait_for(anext(b), 0.2) == {"n": 1}


async def test_full_queue_drops_oldest() -> None:
    bus = EventBus()
    async with bus.subscribe() as sub:
        for n in range(1002):
            bus.publish({"n": n})
        assert (await asyncio.wait_for(anext(sub), 0.2)) == {"n": 2}


async def test_exit_unsubscribes_and_ends_iteration() -> None:
    bus = EventBus()
    async with bus.subscribe() as sub:
        bus.publish({"n": 1})
    bus.publish({"n": 2})
    assert [event async for event in sub] == [{"n": 1}]


async def test_publish_without_subscribers() -> None:
    EventBus().publish({})
