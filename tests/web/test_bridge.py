from __future__ import annotations

import asyncio
import http.client
import json
from pathlib import Path
from typing import Any

import pytest

from browser.test_tools import FakeSession, World
from fakes.fake_provider import FakeProvider
from santobot.browser.driver import PageSnapshot
from santobot.tools import JsonDict, Tool
from web import Reply, Site, eventually, running_site


async def call(site: Site, token: str, name: str, body: Any) -> Reply:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    return await site.raw("POST", f"/bridge/tools/{name}", headers, raw)


async def busy(provider: FakeProvider, prompt: str) -> None:
    await asyncio.Event().wait()


async def working(site: Site, name: str) -> str:
    """The bridge token of a new agent in the middle of a turn: tools only work inside one."""
    site.devin.script = busy
    agent = site.core.create_agent(name)
    # Devin did not ask about the calls made here, so without a rule each would wait for a human.
    site.core.add_rule(agent.id, "allow", "Mcp(mcp__santobot__*)")
    site.core.send(agent.id, "trabalhe")
    await eventually(lambda: bool(site.devin.spawned and site.devin.last.prompts))
    return site.devin.last.mcp_servers[0].env["SANTOBOT_BRIDGE_TOKEN"]


@pytest.fixture
async def tokens(site: Site) -> dict[str, str]:
    ana = await working(site, "Ana")
    site.devin.spawned.clear()
    return {"ana": ana, "bia": await working(site, "Bia")}


async def test_lists_the_tools_of_the_core(site: Site, tokens: dict[str, str]) -> None:
    reply = await site.raw("GET", "/bridge/tools", {"Authorization": f"Bearer {tokens['ana']}"})
    assert reply.status == 200
    assert json.loads(reply.text) == {"tools": site.core.tools.describe()}


async def test_the_token_decides_whose_memory_it_is(site: Site, tokens: dict[str, str]) -> None:
    saved = await call(
        site,
        tokens["ana"],
        "santo_memory_remember",
        {"arguments": {"content": "o cofre fica na sala"}, "agent_id": "bia"},
    )
    assert (saved.status, json.loads(saved.text)["is_error"]) == (200, False)

    search = {"arguments": {"query": "cofre"}}
    mine = await call(site, tokens["ana"], "santo_memory_search", search)
    theirs = await call(site, tokens["bia"], "santo_memory_search", search)
    assert "o cofre fica na sala" in json.loads(mine.text)["text"]
    assert "sala" not in json.loads(theirs.text)["text"]


async def test_tool_failures_are_answers(site: Site, tokens: dict[str, str]) -> None:
    missing = await call(site, tokens["ana"], "santo_memory_search", {"arguments": {}})
    assert missing.status == 200
    assert json.loads(missing.text) == {
        "text": "missing required argument 'query'",
        "is_error": True,
    }
    odd = await call(site, tokens["ana"], "santo_nope", {"arguments": {"\ud800": 1}})
    assert json.loads(odd.text)["is_error"] is True
    odd = await call(site, tokens["ana"], "santo_memory_search", {"arguments": {"\ud800": 1}})
    assert json.loads(odd.text)["is_error"] is True


@pytest.mark.parametrize(
    "body",
    [b"", b"{", b"\xff", b"[" * 100_000, [], "x", {}, {"arguments": None}, {"arguments": [1]}],
)
async def test_malformed_bodies_are_refused(site: Site, tokens: dict[str, str], body: Any) -> None:
    assert (await call(site, tokens["ana"], "santo_memory_search", body)).status == 400


async def test_calls_are_audited_and_redacted(site: Site, tokens: dict[str, str]) -> None:
    async def leak(agent_id: str, arguments: JsonDict) -> str:
        return "x" * 1990 + " password=hunter2-hunter2 " + "y" * 3000

    site.core.tools.register(Tool("santo_leak", "", {"type": "object"}, leak))
    await call(site, tokens["ana"], "santo_leak", {"arguments": {"api_key": "s3cr3t-value-123"}})

    (invoked,) = site.core.audit.list(agent_id="ana", kind="tool.invoked")
    assert invoked.payload == {"tool": "santo_leak", "arguments": {"api_key": "[REDACTED]"}}
    (returned,) = site.core.audit.list(agent_id="ana", kind="tool.returned")
    assert (returned.payload["tool"], returned.payload["is_error"]) == ("santo_leak", False)
    assert len(returned.payload["text"]) == 2000
    assert "hunt" not in returned.payload["text"]


async def test_a_revoked_token_stops_working(site: Site, tokens: dict[str, str]) -> None:
    await site.core.delete_agent("ana")
    assert (await call(site, tokens["ana"], "santo_list_agents", {"arguments": {}})).status == 401


async def test_a_call_waiting_for_a_human_does_not_hold_the_shutdown(tmp_path: Path) -> None:
    released: list[str] = []

    async def wait(agent_id: str, arguments: JsonDict) -> str:
        try:
            await asyncio.Event().wait()
        finally:
            released.append(agent_id)
        return ""

    async with running_site(tmp_path / "home") as site:
        token = await working(site, "Ana")
        site.core.tools.register(Tool("santo_wait", "", {"type": "object"}, wait))
        waiting = asyncio.create_task(call(site, token, "santo_wait", {"arguments": {}}))
        await eventually(lambda: bool(site.core.audit.list(kind="tool.invoked")))
    reply = json.loads((await waiting).text)
    assert reply == {"text": "O SantoBot está encerrando.", "is_error": True}
    assert released == ["ana"]


async def test_a_batch_stops_when_whoever_asked_for_it_is_gone(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bridge gives up after an hour; the steps left must not run on unseen."""
    started, go = asyncio.Event(), asyncio.Event()
    reload = FakeSession.reload

    async def slow(self: FakeSession) -> PageSnapshot:
        started.set()
        await go.wait()
        return await reload(self)

    monkeypatch.setattr(FakeSession, "reload", slow)
    world = World()
    site.core.browser._factory = world.factory  # type: ignore[assignment]
    site.core.browser._channel = "chrome"  # nothing is launched
    token = await working(site, "Ana")
    site.core.add_rule("ana", "allow", "Browser(domain:a.example)")
    steps = [
        {"tool": "santo_browser_open", "arguments": {"url": "https://a.example/"}},
        {"tool": "santo_browser_reload"},
        {"tool": "santo_browser_key", "arguments": {"key": "Enter"}},
    ]
    body = json.dumps({"arguments": {"steps": steps}})
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    connection = http.client.HTTPConnection("127.0.0.1", site.port, timeout=10)
    await asyncio.to_thread(
        connection.request, "POST", "/bridge/tools/santo_browser_batch", body, headers
    )
    await asyncio.wait_for(started.wait(), 10)
    connection.close()  # as the bridge does when its time is up
    await asyncio.sleep(0.3)
    go.set()

    def returned() -> list[str]:
        events = site.core.audit.list(agent_id="ana", kind="tool.returned")
        return [e.payload["text"] for e in events if e.payload["tool"] == "santo_browser_batch"]

    await eventually(lambda: bool(returned()))
    assert returned()[0].startswith("Stopped before step 3: nobody is waiting for the answer")
    assert "key Enter" not in world.log
