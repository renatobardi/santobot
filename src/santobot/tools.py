"""Core-side registry of the ``santo_*`` tools exposed to agents, plus bridge tokens."""

from __future__ import annotations

import builtins
import hmac
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

JsonDict = dict[str, Any]
Guard = Callable[[str, str, JsonDict], Awaitable[None]]

_NAME = re.compile(r"santo_[a-z0-9_]+")
_TYPES: dict[str, type | tuple[type, ...]] = {
    "string": str,
    "integer": int,
    "number": (int, float),
    "boolean": bool,
    "array": list,
    "object": dict,
}


class ToolError(Exception):
    """Expected tool failure; the message is shown to the agent."""


MAX_IMAGES = 2
MAX_IMAGE_BYTES = 3 * 1024 * 1024  # a 1280x720 RGB screenshot of pure noise is under 2.8 MB


@dataclass(frozen=True)
class Image:
    png: bytes
    path: str  # the file that holds it: what gets recorded instead of the bytes


@dataclass(frozen=True)
class ToolResult:
    """Text plus pictures, for the few tools that have one; the others just return ``str``."""

    text: str
    images: tuple[Image, ...] = ()


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: JsonDict
    handler: Callable[[str, JsonDict], Awaitable[str | ToolResult]]  # (agent_id, arguments)
    read_only: bool = False


class ToolRegistry:
    def __init__(self, *, guard: Guard | None = None) -> None:
        """``guard(agent_id, tool_name, arguments)`` raises ``ToolError`` to refuse a call."""
        self._tools: dict[str, Tool] = {}
        self._guard = guard

    def register(self, tool: Tool) -> None:
        if not _NAME.fullmatch(tool.name):
            raise ValueError(f"invalid tool name: {tool.name!r}")
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self._tools[tool.name] = tool

    def list(self) -> builtins.list[Tool]:
        return builtins.list(self._tools.values())

    def describe(self) -> builtins.list[JsonDict]:
        """Tools in the shape of an MCP ``tools/list`` result."""
        return [
            {
                "name": tool.name,
                "description": tool.description,
                "inputSchema": tool.input_schema,
                "annotations": {"readOnlyHint": tool.read_only},
            }
            for tool in self._tools.values()
        ]

    async def call(self, agent_id: str, name: str, arguments: JsonDict) -> str | ToolResult:
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"unknown tool: {name}")
        if self._guard is not None:
            await self._guard(agent_id, name, arguments)
        _validate(tool.input_schema, arguments)
        try:
            result = await tool.handler(agent_id, arguments)
            return _limited(result) if isinstance(result, ToolResult) else result
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError("internal error") from exc


def _limited(result: ToolResult) -> ToolResult:
    """Without the pictures that are too many or too big: the text already says where they are."""
    kept = tuple(i for i in result.images if len(i.png) <= MAX_IMAGE_BYTES)[:MAX_IMAGES]
    omitted = len(result.images) - len(kept)
    if not omitted:
        return result
    note = (
        f"{omitted} image(s) not attached (at most {MAX_IMAGES} per result, "
        f"{MAX_IMAGE_BYTES} bytes each); the files are on disk."
    )
    return ToolResult(f"{result.text}\n{note}", kept)


def _validate(schema: JsonDict, arguments: JsonDict) -> None:
    """Check ``arguments`` against the subset of JSON Schema that our tools use."""
    if not isinstance(arguments, dict):
        raise ToolError("arguments must be an object")
    properties: JsonDict = schema.get("properties", {})
    for name in schema.get("required", []):
        if name not in arguments:
            raise ToolError(f"missing required argument '{name}'")
    for name, value in arguments.items():
        if name in properties:
            _validate_value(name, properties[name], value)
        elif schema.get("additionalProperties") is False:
            raise ToolError(f"unexpected argument '{name}'")


def _is_type(value: object, type_name: str) -> bool:
    # bool is a subclass of int, but JSON booleans are not numbers.
    if isinstance(value, bool) and type_name != "boolean":
        return False
    return isinstance(value, _TYPES[type_name])


def _validate_value(name: str, schema: JsonDict, value: Any) -> None:
    def fail(problem: str) -> ToolError:
        return ToolError(f"argument '{name}' {problem}")

    type_name = schema.get("type")
    if type_name is not None and not _is_type(value, type_name):
        raise fail(f"must be of type {type_name}")
    if "enum" in schema and value not in schema["enum"]:
        raise fail(f"must be one of {schema['enum']}")
    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            raise fail(f"must have at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            raise fail(f"must have at most {schema['maxLength']} characters")
    elif isinstance(value, list):
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise fail(f"must have at most {schema['maxItems']} items")
        item_type = schema.get("items", {}).get("type")
        if item_type is not None and not all(_is_type(item, item_type) for item in value):
            raise fail(f"items must be of type {item_type}")
    elif _is_type(value, "number"):
        if "minimum" in schema and value < schema["minimum"]:
            raise fail(f"must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise fail(f"must be <= {schema['maximum']}")


class BridgeTokens:
    """Per-agent bearer tokens for the MCP bridge; each one only identifies its agent."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}  # agent_id -> token

    def issue(self, agent_id: str) -> str:
        token = secrets.token_urlsafe(32)
        self._tokens[agent_id] = token
        return token

    def revoke(self, agent_id: str) -> None:
        self._tokens.pop(agent_id, None)

    def agent_for(self, token: str) -> str | None:
        # Compare as bytes (compare_digest rejects non-ASCII str) and never stop early.
        candidate = token.encode("utf-8", "replace")
        found: str | None = None
        for agent_id, issued in self._tokens.items():
            if hmac.compare_digest(issued.encode(), candidate):
                found = agent_id
        return found
