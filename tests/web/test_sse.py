from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from santobot.web import sse
from web import Site, eventually, running_site


class Stream:
    def __init__(self, reader: asyncio.StreamReader, head: str) -> None:
        self.head = head
        self._reader = reader

    async def frame(self) -> str:
        async with asyncio.timeout(5):
            return (await self._reader.readuntil(b"\n\n")).decode()[:-2]

    async def event(self) -> tuple[str, dict[str, Any]]:
        """The next event, skipping comments."""
        while (frame := await self.frame()).startswith(":"):
            pass
        name, data = frame.split("\n")
        return name.removeprefix("event: "), json.loads(data.removeprefix("data: "))

    async def rest(self) -> bytes:
        async with asyncio.timeout(5):
            return await self._reader.read()


@contextlib.asynccontextmanager
async def stream(
    site: Site, path: str, headers: Mapping[str, str] | None = None
) -> AsyncIterator[Stream]:
    reader, writer = await asyncio.open_connection("127.0.0.1", site.port)
    head = f"GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{site.port}\r\n"  # 1.0: no chunk framing
    sent = site.reader if headers is None else headers
    lines = "".join(f"{name}: {value}\r\n" for name, value in sent.items())
    writer.write(f"{head}{lines}\r\n".encode())
    try:
        async with asyncio.timeout(5):
            answer = await reader.readuntil(b"\r\n\r\n")
        yield Stream(reader, answer.decode().lower())
    finally:
        writer.close()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def test_an_agent_answer_arrives_live(site: Site) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/agents/ana/events") as events:
        assert " 200 ok" in events.head
        assert "content-type: text/event-stream" in events.head
        assert "content-security-policy:" in events.head and "no-store" in events.head
        site.core.send("ana", "oi")
        seen = {}
        while "agent.message" not in seen:
            kind, data = await events.event()
            assert data["kind"] == kind
            seen[kind] = data
        assert seen["turn.started"]["payload"]["prompt"] == "oi"
        assert seen["stream.message"]["payload"] == {"text": "ok"}
        assert seen["agent.message"]["payload"] == {"text": "ok"}


async def test_agent_stream_is_filtered_and_the_global_one_is_not(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.create_agent("Bia")
    async with stream(site, "/agents/ana/events") as ana, stream(site, "/events") as everyone:
        site.core.audit.record("x.bia", agent_id="bia", payload={"text": "a\nb\n\ndata: c"})
        site.core.audit.record("x.ana", agent_id="ana")
        assert (await ana.event())[0] == "x.ana"
        kind, data = await everyone.event()
        assert (kind, data["payload"]["text"]) == ("x.bia", "a\nb\n\ndata: c")
        assert (await everyone.event())[0] == "x.ana"


async def test_closing_the_page_frees_the_subscription(site: Site) -> None:
    async with stream(site, "/events") as events:
        await events.frame()
        assert len(site.core.bus._subscribers) == 1
    await eventually(lambda: not site.core.bus._subscribers)


async def test_idle_streams_are_kept_alive(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sse, "PING_S", 0.02)
    async with stream(site, "/events") as events:
        assert (await events.frame()).startswith(":")
        assert await events.frame() == ": ping"
        assert await events.frame() == ": ping"


async def test_shutdown_ends_open_streams(tmp_path: Path) -> None:
    async with contextlib.AsyncExitStack() as stack:
        async with running_site(tmp_path / "home") as site:
            events = await stack.enter_async_context(stream(site, "/events"))
            await events.frame()
        assert await events.rest() == b""
        assert not site.core.bus._subscribers


async def test_the_cookie_alone_opens_no_stream(site: Site) -> None:
    site.core.create_agent("Ana")
    for path in ("/events", "/agents/ana/events"):
        async with stream(site, path, site.session) as events:
            assert "text/event-stream" not in events.head
            assert not site.core.bus._subscribers


async def test_unknown_agent_has_no_stream(site: Site) -> None:
    async with stream(site, "/agents/nope/events") as events:
        assert " 404 " in events.head
