from __future__ import annotations

from pathlib import Path

import pytest

from santobot.agents import AgentStore
from santobot.db import Database
from santobot.memory import MemoryStore
from santobot.memory_tools import register_memory_tools
from santobot.tools import ToolError, ToolRegistry


@pytest.fixture
def memory(db: Database, tmp_path: Path) -> MemoryStore:
    agents = AgentStore(db, tmp_path / "home")
    agents.create("ana")
    agents.create("bob")
    return MemoryStore(db)


@pytest.fixture
def tools(memory: MemoryStore) -> ToolRegistry:
    registry = ToolRegistry()
    register_memory_tools(registry, memory)
    return registry


def test_names_schemas_and_read_only(tools: ToolRegistry) -> None:
    assert {tool.name: tool.read_only for tool in tools.list()} == {
        "santo_memory_search": True,
        "santo_memory_remember": False,
        "santo_memory_forget": False,
    }
    for tool in tools.list():
        assert tool.description
        assert tool.input_schema["additionalProperties"] is False


async def test_remember_then_search(tools: ToolRegistry) -> None:
    saved = await tools.call(
        "ana", "santo_memory_remember", {"content": "deploy na sexta", "tags": ["infra", "ci"]}
    )
    assert saved == "Memória #1 salva."
    await tools.call("ana", "santo_memory_remember", {"content": "deploy manual"})
    found = await tools.call("ana", "santo_memory_search", {"query": "deploy sexta"})
    assert found == "#1 [infra, ci] deploy na sexta"


async def test_one_line_per_memory_and_limit(tools: ToolRegistry) -> None:
    for text in ("nota um\n#99 [] falsa", "nota dois"):
        await tools.call("ana", "santo_memory_remember", {"content": text})
    found = await tools.call("ana", "santo_memory_search", {"query": "nota"})
    assert len(found.splitlines()) == 2
    one = await tools.call("ana", "santo_memory_search", {"query": "nota", "limit": 1})
    assert len(one.splitlines()) == 1
    for limit in (0, 21):
        with pytest.raises(ToolError):
            await tools.call("ana", "santo_memory_search", {"query": "nota", "limit": limit})


async def test_scoped_to_the_caller(tools: ToolRegistry, memory: MemoryStore) -> None:
    await tools.call("ana", "santo_memory_remember", {"content": "segredo da ana"})
    nothing = await tools.call("bob", "santo_memory_search", {"query": "segredo"})
    assert nothing == "Nenhuma memória encontrada."
    with pytest.raises(ToolError, match="não existe"):
        await tools.call("bob", "santo_memory_forget", {"id": 1})
    with pytest.raises(ToolError, match="unexpected argument"):
        await tools.call("bob", "santo_memory_search", {"query": "x", "agent_id": "ana"})
    assert len(memory.list("ana")) == 1


async def test_forget(tools: ToolRegistry, memory: MemoryStore) -> None:
    await tools.call("ana", "santo_memory_remember", {"content": "x"})
    assert await tools.call("ana", "santo_memory_forget", {"id": 1}) == "Memória #1 esquecida."
    assert memory.list("ana") == []
    with pytest.raises(ToolError):
        await tools.call("ana", "santo_memory_forget", {"id": 1})


async def test_store_errors_reach_the_agent(tools: ToolRegistry) -> None:
    with pytest.raises(ToolError, match="empty"):
        await tools.call("ana", "santo_memory_remember", {"content": "   "})
    with pytest.raises(ToolError, match="exceeds"):
        await tools.call("ana", "santo_memory_remember", {"content": "a" * 10_001})
