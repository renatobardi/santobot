from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import AsyncIterator
from typing import Any

import pytest

from santobot.providers.base import FsDenied, ProviderCrashed, ProviderError, ProviderTimeout
from santobot.providers.jsonrpc import JsonRpcPeer


class Wire:
    """The remote end of the peer, speaking raw lines."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    async def recv(self) -> Any:
        return json.loads(await asyncio.wait_for(self.reader.readline(), 2))

    def send(self, message: Any) -> None:
        self.writer.write((json.dumps(message) + "\n").encode())


@pytest.fixture
async def pair() -> AsyncIterator[tuple[JsonRpcPeer, Wire]]:
    ours, theirs = socket.socketpair()
    reader, writer = await asyncio.open_connection(sock=ours, limit=4096)
    wire = Wire(*await asyncio.open_connection(sock=theirs))
    peer = JsonRpcPeer(reader, writer)
    peer.start()
    yield peer, wire
    await peer.close()
    wire.writer.close()


Pair = tuple[JsonRpcPeer, Wire]


async def test_request_returns_result_with_int_ids(pair: Pair) -> None:
    peer, wire = pair
    task = asyncio.create_task(peer.request("ping", {"a": 1}))
    sent = await wire.recv()
    assert sent == {"jsonrpc": "2.0", "id": sent["id"], "method": "ping", "params": {"a": 1}}
    assert isinstance(sent["id"], int)
    wire.writer.write(b"not json\n[1]\n")
    wire.send({"jsonrpc": "2.0", "id": 999, "result": "stray"})
    wire.send({"jsonrpc": "2.0", "id": sent["id"], "result": "pong"})
    assert await task == "pong"


async def test_error_response_raises_provider_error(pair: Pair) -> None:
    peer, wire = pair
    task = asyncio.create_task(peer.request("ping", {}))
    sent = await wire.recv()
    wire.send({"id": sent["id"], "error": {"code": -1, "message": "nope"}})
    with pytest.raises(ProviderError, match="nope"):
        await task


async def test_eof_fails_all_pending_requests(pair: Pair) -> None:
    peer, wire = pair
    tasks = [asyncio.create_task(peer.request("ping", {})) for _ in range(3)]
    for _ in tasks:
        await wire.recv()
    wire.writer.close()
    results = await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), 2)
    assert [type(r) for r in results] == [ProviderCrashed] * 3
    assert peer.closed
    with pytest.raises(ProviderCrashed):
        await peer.request("ping", {})


async def test_oversized_line_fails_pending_instead_of_hanging(pair: Pair) -> None:
    peer, wire = pair
    task = asyncio.create_task(peer.request("ping", {}))
    await wire.recv()
    wire.writer.write(b"x" * 10_000 + b"\n")
    with pytest.raises(ProviderCrashed):
        await asyncio.wait_for(task, 2)


async def test_request_timeout(pair: Pair) -> None:
    peer, _ = pair
    with pytest.raises(ProviderTimeout):
        await peer.request("ping", {}, timeout=0.05)


async def test_request_timeout_covers_a_blocked_write(pair: Pair) -> None:
    peer, _ = pair  # the other end never reads
    async with asyncio.timeout(2):
        with pytest.raises(ProviderTimeout):
            await peer.request("ping", {"a": "x" * 20_000_000}, timeout=0.05)


async def test_notify_and_notifications_in_order(pair: Pair) -> None:
    peer, wire = pair
    seen: list[int] = []
    done = asyncio.Event()

    async def on_tick(params: dict[str, Any]) -> None:
        await asyncio.sleep(0.02 if params["n"] == 0 else 0)
        seen.append(params["n"])
        if len(seen) == 3:
            done.set()

    peer.on_notification("tick", on_tick)
    await peer.notify("hello", {"x": 1})
    assert await wire.recv() == {"jsonrpc": "2.0", "method": "hello", "params": {"x": 1}}
    wire.send({"method": "_vendor/unknown", "params": {}})
    for n in range(3):
        wire.send({"method": "tick", "params": {"n": n}})
    await asyncio.wait_for(done.wait(), 2)
    assert seen == [0, 1, 2]


async def test_on_response_runs_before_later_notifications(pair: Pair) -> None:
    peer, wire = pair
    log: list[str] = []
    done = asyncio.Event()

    async def on_note(params: dict[str, Any]) -> None:
        log.append("note")
        done.set()

    peer.on_notification("note", on_note)
    task = asyncio.create_task(peer.request("load", {}, on_response=lambda: log.append("resp")))
    sent = await wire.recv()
    wire.send({"id": sent["id"], "result": None})
    wire.send({"method": "note", "params": {}})
    await asyncio.wait_for(done.wait(), 2)
    await task
    assert log == ["resp", "note"]


async def test_slow_request_handler_does_not_block_reading(pair: Pair) -> None:
    peer, wire = pair
    release = asyncio.Event()

    async def slow(params: dict[str, Any]) -> str:
        await release.wait()
        return "slow"

    async def fast(params: dict[str, Any]) -> str:
        return "fast"

    peer.on_request("slow", slow)
    peer.on_request("fast", fast)
    wire.send({"id": "uuid-1", "method": "slow", "params": {}})
    wire.send({"id": "uuid-2", "method": "fast", "params": {}})
    assert await wire.recv() == {"jsonrpc": "2.0", "id": "uuid-2", "result": "fast"}
    release.set()
    assert await wire.recv() == {"jsonrpc": "2.0", "id": "uuid-1", "result": "slow"}


@pytest.mark.parametrize(
    ("method", "code", "message"),
    [
        ("missing", -32601, "Method not found"),
        ("denied", -32000, "outside workspace"),
        ("broken", -32603, "Internal error"),
    ],
)
async def test_incoming_request_errors(pair: Pair, method: str, code: int, message: str) -> None:
    peer, wire = pair

    async def denied(params: dict[str, Any]) -> None:
        raise FsDenied("outside workspace")

    async def broken(params: dict[str, Any]) -> None:
        raise ValueError("secret detail")

    peer.on_request("denied", denied)
    peer.on_request("broken", broken)
    wire.send({"id": "abc", "method": method, "params": {}})
    reply = await wire.recv()
    assert reply == {"jsonrpc": "2.0", "id": "abc", "error": {"code": code, "message": message}}
