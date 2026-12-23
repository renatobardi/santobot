"""A picture returned by a tool reaches the agent and is recorded only as a summary of it."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import struct
import sys
from pathlib import Path
from typing import Any

import pytest

from santobot.providers.acp import AcpProvider
from santobot.providers.base import ClientHandlers
from santobot.tools import MAX_IMAGE_BYTES, Image, JsonDict, Tool, ToolResult
from web import running_site

MARKER = b"MARKER-OF-THE-PICTURE-0123456789"
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", 1280, 720) + MARKER * 100
ENCODED = base64.b64encode(PNG).decode()
AGENT = Path(__file__).parents[1] / "fakes" / "fake_acp_agent.py"


async def test_over_the_real_bridge_the_agent_gets_the_picture_and_no_record_keeps_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    home, scenario, record = tmp_path / "home", tmp_path / "s.json", tmp_path / "record.jsonl"
    path = str(tmp_path / "shot.png")

    async def picture(agent_id: str, arguments: JsonDict) -> ToolResult:
        return ToolResult(f"saved to {path}", (Image(PNG, path),))

    call = {"name": "santo_picture", "arguments": {}}
    step = {"mcp_call": call}
    scenario.write_text(json.dumps({"record": str(record), "turns": [[step]]}))

    def factory(handlers: ClientHandlers, **options: Any) -> AcpProvider:
        env = {"FAKE_ACP_SCENARIO": str(scenario)}
        return AcpProvider(handlers, command=(sys.executable, str(AGENT)), env=env, **options)

    async with running_site(home, factory=factory) as site:
        site.core.tools.register(Tool("santo_picture", "", {"type": "object"}, picture))
        agent = site.core.create_agent("Ana")
        site.core.add_rule(agent.id, "allow", "Mcp(mcp__santobot__*)")
        published: list[JsonDict] = []
        async with site.core.audit._bus.subscribe() as events:  # what SSE is fed from
            site.core.send(agent.id, "veja")
            async with asyncio.timeout(20):
                async for event in events:
                    published.append(event)
                    if event["kind"] in ("turn.finished", "turn.failed"):
                        break
        history = (await site.get(f"/agents/{agent.id}")).text
        audit_page = (await site.get("/audit")).text

    (result,) = [
        entry["mcp_result"]
        for line in record.read_text().splitlines()
        if "mcp_result" in (entry := json.loads(line))
    ]
    assert result == {
        "content": [
            {"type": "text", "text": f"saved to {path}"},
            {"type": "image", "data": ENCODED, "mimeType": "image/png"},
        ],
        "isError": False,
    }
    (returned,) = [e for e in published if e["kind"] == "tool.returned"]
    summary = {
        "path": path,
        "bytes": len(PNG),
        "sha256": hashlib.sha256(PNG).hexdigest(),
        "width": 1280,
        "height": 720,
    }
    assert returned["payload"]["images"] == [summary]
    (finished,) = [e for e in published if e["kind"] == "tool.result"]
    assert "[imagem PNG]" in finished["payload"]["output"]  # what the agent spelled out as text
    kept = b"".join(file.read_bytes() for file in home.rglob("*") if file.is_file())
    kept += json.dumps(published).encode() + history.encode() + audit_page.encode()
    kept += caplog.text.encode()
    assert "[imagem: 1280×720, 4 kB]" in history  # noqa: RUF001
    assert summary["sha256"].encode() in kept
    for leak in (MARKER, ENCODED[:40].encode(), ENCODED[80:120].encode()):
        assert leak not in kept


async def test_two_pictures_of_the_largest_size_go_through_the_route(tmp_path: Path) -> None:
    big = PNG.ljust(MAX_IMAGE_BYTES, b"\0")

    async def pictures(agent_id: str, arguments: JsonDict) -> ToolResult:
        return ToolResult("two", (Image(big, "a"), Image(big, "b")))

    async with running_site(tmp_path / "home") as site:

        async def busy(provider: object, prompt: str) -> None:
            await asyncio.Event().wait()

        site.devin.script = busy
        agent = site.core.create_agent("Ana")
        site.core.add_rule(agent.id, "allow", "Mcp(mcp__santobot__*)")
        site.core.tools.register(Tool("santo_pictures", "", {"type": "object"}, pictures))
        site.core.send(agent.id, "veja")
        async with asyncio.timeout(5):
            while not (site.devin.spawned and site.devin.last.prompts):  # noqa: ASYNC110
                await asyncio.sleep(0.005)
        token = site.devin.last.mcp_servers[0].env["SANTOBOT_BRIDGE_TOKEN"]
        reply = await site.raw(
            "POST",
            "/bridge/tools/santo_pictures",
            {"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
            b'{"arguments": {}}',
        )

    encoded = base64.b64encode(big).decode()
    assert reply.status == 200
    assert json.loads(reply.text) == {"text": "two", "is_error": False, "images": [encoded] * 2}
