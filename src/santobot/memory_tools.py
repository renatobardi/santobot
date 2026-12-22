"""The ``santo_memory_*`` tools: each agent reads and writes only its own memory."""

from __future__ import annotations

from santobot.memory import Memory, MemoryStore
from santobot.tools import JsonDict, Tool, ToolError, ToolRegistry


def _line(memory: Memory) -> str:
    # One memory per line: a multi-line content could otherwise pass for other entries.
    content = " ⏎ ".join(memory.content.splitlines())
    return f"#{memory.id} [{', '.join(memory.tags)}] {content}"


def _schema(properties: JsonDict, *required: str) -> JsonDict:
    return {
        "type": "object",
        "properties": properties,
        "required": list(required),
        "additionalProperties": False,
    }


def register_memory_tools(registry: ToolRegistry, memory: MemoryStore) -> None:
    async def search(agent_id: str, arguments: JsonDict) -> str:
        found = memory.search(agent_id, arguments["query"], arguments.get("limit", 10))
        return "\n".join(map(_line, found)) or "Nenhuma memória encontrada."

    async def remember(agent_id: str, arguments: JsonDict) -> str:
        try:
            saved = memory.remember(agent_id, arguments["content"], arguments.get("tags", []))
        except ValueError as exc:
            raise ToolError(str(exc)) from exc
        return f"Memória #{saved.id} salva."

    async def forget(agent_id: str, arguments: JsonDict) -> str:
        memory_id = arguments["id"]
        if not memory.forget(agent_id, memory_id):
            raise ToolError(f"memória #{memory_id} não existe")
        return f"Memória #{memory_id} esquecida."

    registry.register(
        Tool(
            "santo_memory_search",
            "Search your own long-term memory by keywords. Returns one '#id [tags] content' "
            "line per match.",
            _schema(
                {
                    "query": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                },
                "query",
            ),
            search,
            read_only=True,
        )
    )
    registry.register(
        Tool(
            "santo_memory_remember",
            "Save a fact to your own long-term memory, to be found in later conversations. "
            "Tags are optional single words (letters, digits, '-' or '_').",
            _schema(
                {
                    "content": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "content",
            ),
            remember,
        )
    )
    registry.register(
        Tool(
            "santo_memory_forget",
            "Delete one of your own memories by its id, as shown by santo_memory_search.",
            _schema({"id": {"type": "integer"}}, "id"),
            forget,
        )
    )
