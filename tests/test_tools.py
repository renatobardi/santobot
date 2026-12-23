from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from santobot.audit import Audit
from santobot.db import Database
from santobot.tools import (
    MAX_IMAGE_BYTES,
    BridgeTokens,
    Image,
    Tool,
    ToolError,
    ToolRegistry,
    ToolResult,
)

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "s": {"type": "string", "minLength": 2, "maxLength": 4},
        "i": {"type": "integer", "minimum": 1, "maximum": 10},
        "n": {"type": "number", "minimum": 0.5},
        "b": {"type": "boolean"},
        "a": {"type": "array", "items": {"type": "string"}, "maxItems": 2},
        "o": {"type": "object"},
        "e": {"type": "string", "enum": ["x", "y"]},
    },
    "required": ["s"],
    "additionalProperties": False,
}


async def echo(agent_id: str, arguments: dict[str, Any]) -> str:
    return f"{agent_id}:{sorted(arguments)}"


def make_tool(name: str = "santo_echo", **kwargs: Any) -> Tool:
    fields: dict[str, Any] = {"description": "Echo.", "input_schema": SCHEMA, "handler": echo}
    return Tool(name=name, **(fields | kwargs))


def make_registry(*tools: Tool) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in tools or (make_tool(),):
        registry.register(tool)
    return registry


@pytest.mark.parametrize(
    "name", ["echo", "santo_", "santo_Echo", "santo_a-b", "santo_a/b", "santo_a\n", "xsanto_a"]
)
def test_register_rejects_bad_name(name: str) -> None:
    with pytest.raises(ValueError):
        ToolRegistry().register(make_tool(name))


def test_register_rejects_duplicate() -> None:
    registry = make_registry()
    with pytest.raises(ValueError):
        registry.register(make_tool())


def test_list_keeps_registration_order() -> None:
    registry = make_registry(make_tool("santo_b"), make_tool("santo_a_2"))
    assert [t.name for t in registry.list()] == ["santo_b", "santo_a_2"]


def test_describe_uses_mcp_shape() -> None:
    registry = make_registry(make_tool(), make_tool("santo_read", read_only=True))
    assert registry.describe() == [
        {
            "name": "santo_echo",
            "description": "Echo.",
            "inputSchema": SCHEMA,
            "annotations": {"readOnlyHint": False},
        },
        {
            "name": "santo_read",
            "description": "Echo.",
            "inputSchema": SCHEMA,
            "annotations": {"readOnlyHint": True},
        },
    ]


async def test_call_passes_agent_and_arguments() -> None:
    arguments = {
        "s": "ab",
        "i": 10,
        "n": 1,
        "b": False,
        "a": ["q", "r"],
        "o": {},
        "e": "y",
    }
    result = await make_registry().call("bob", "santo_echo", arguments)
    assert result == "bob:['a', 'b', 'e', 'i', 'n', 'o', 's']"


@pytest.mark.parametrize(
    ("arguments", "match"),
    [
        ({}, "missing.*'s'"),
        ({"s": "ab", "zz": 1}, "unexpected.*'zz'"),
        ({"s": 1}, "'s'.*string"),
        ({"s": None}, "'s'.*string"),
        ({"s": "a"}, "'s'.*at least 2"),
        ({"s": "abcde"}, "'s'.*at most 4"),
        ({"s": "ab", "i": True}, "'i'.*integer"),
        ({"s": "ab", "i": 1.5}, "'i'.*integer"),
        ({"s": "ab", "i": "1"}, "'i'.*integer"),
        ({"s": "ab", "i": 0}, "'i'.*>= 1"),
        ({"s": "ab", "i": 11}, "'i'.*<= 10"),
        ({"s": "ab", "n": True}, "'n'.*number"),
        ({"s": "ab", "n": "1"}, "'n'.*number"),
        ({"s": "ab", "n": 0.4}, "'n'.*>= 0.5"),
        ({"s": "ab", "b": 0}, "'b'.*boolean"),
        ({"s": "ab", "a": "q"}, "'a'.*array"),
        ({"s": "ab", "a": [1]}, "'a'.*string"),
        ({"s": "ab", "a": ["q", "r", "s"]}, "'a'.*at most 2"),
        ({"s": "ab", "o": []}, "'o'.*object"),
        ({"s": "ab", "e": "z"}, "'e'.*one of"),
    ],
)
async def test_call_rejects_invalid_arguments(arguments: dict[str, Any], match: str) -> None:
    with pytest.raises(ToolError, match=match):
        await make_registry().call("bob", "santo_echo", arguments)


async def test_call_rejects_non_object_arguments() -> None:
    with pytest.raises(ToolError, match="object"):
        await make_registry().call("bob", "santo_echo", [])  # type: ignore[arg-type]


async def test_extra_properties_allowed_unless_forbidden() -> None:
    registry = make_registry(make_tool(input_schema={"type": "object", "properties": {}}))
    assert await registry.call("bob", "santo_echo", {"zz": 1}) == "bob:['zz']"


async def test_call_unknown_tool() -> None:
    with pytest.raises(ToolError, match="unknown tool"):
        await make_registry().call("bob", "santo_nope", {})


async def test_tool_error_from_handler_propagates() -> None:
    error = ToolError("not found")

    async def fail(agent_id: str, arguments: dict[str, Any]) -> str:
        raise error

    with pytest.raises(ToolError) as info:
        await make_registry(make_tool(handler=fail)).call("bob", "santo_echo", {"s": "ab"})
    assert info.value is error


async def test_unexpected_error_is_wrapped_without_details() -> None:
    error = RuntimeError("secret path /etc/x")

    async def crash(agent_id: str, arguments: dict[str, Any]) -> str:
        raise error

    with pytest.raises(ToolError) as info:
        await make_registry(make_tool(handler=crash)).call("bob", "santo_echo", {"s": "ab"})
    assert str(info.value) == "internal error"
    assert info.value.__cause__ is error


async def test_guard_refuses_before_the_handler_runs() -> None:
    ran: list[str] = []

    async def handler(agent_id: str, arguments: dict[str, Any]) -> str:
        ran.append(agent_id)
        return "ok"

    seen: list[dict[str, Any]] = []

    async def guard(agent_id: str, name: str, arguments: dict[str, Any]) -> None:
        seen.append(arguments)
        if agent_id == "eve":
            raise ToolError(f"{name} bloqueada")

    registry = ToolRegistry(guard=guard)
    registry.register(make_tool(handler=handler))
    with pytest.raises(ToolError, match="santo_echo bloqueada"):
        await registry.call("eve", "santo_echo", {"s": "ab"})
    assert await registry.call("bob", "santo_echo", {"s": "ab"}) == "ok"
    assert ran == ["bob"]
    assert seen == [{"s": "ab"}, {"s": "ab"}]


def test_tokens_issue_and_lookup() -> None:
    tokens = BridgeTokens()
    a, b = tokens.issue("a"), tokens.issue("b")
    assert a != b
    assert len(a) >= 43
    assert tokens.agent_for(a) == "a"
    assert tokens.agent_for(b) == "b"


def test_tokens_issue_replaces_previous() -> None:
    tokens = BridgeTokens()
    old, new = tokens.issue("a"), tokens.issue("a")
    assert tokens.agent_for(old) is None
    assert tokens.agent_for(new) == "a"


def test_tokens_revoke() -> None:
    tokens = BridgeTokens()
    a, b = tokens.issue("a"), tokens.issue("b")
    tokens.revoke("a")
    tokens.revoke("never-issued")
    assert tokens.agent_for(a) is None
    assert tokens.agent_for(b) == "b"


@pytest.mark.parametrize("token", ["", "nope", "não-ascii", "\udcff"])
def test_tokens_unknown_or_empty(token: str) -> None:
    tokens = BridgeTokens()
    tokens.issue("a")
    assert tokens.agent_for(token) is None


# --- results with images -------------------------------------------------------------------


def returning(result: str | ToolResult) -> ToolRegistry:
    async def handler(agent_id: str, arguments: dict[str, Any]) -> str | ToolResult:
        return result

    return make_registry(make_tool(input_schema={"type": "object"}, handler=handler))


def picture(size: int, name: str = "a.png") -> Image:
    return Image(b"\x89PNG\r\n\x1a\n".ljust(size, b"\0"), name)


@pytest.mark.parametrize(
    "result",
    ["plain", ToolResult("shot"), ToolResult("shot", (picture(MAX_IMAGE_BYTES), picture(10)))],
)
async def test_call_returns_text_and_images_within_the_limits_untouched(
    result: str | ToolResult,
) -> None:
    assert await returning(result).call("ana", "santo_echo", {}) == result


async def test_an_image_over_the_limit_is_left_out_with_a_note() -> None:
    result = ToolResult("saved to a.png", (picture(MAX_IMAGE_BYTES + 1),))
    assert await returning(result).call("ana", "santo_echo", {}) == ToolResult(
        "saved to a.png\n1 image(s) not attached (at most 2 per result, 3145728 bytes each); "
        "the files are on disk."
    )


async def test_images_beyond_the_second_are_left_out_with_a_note() -> None:
    pictures = (picture(10, "a"), picture(11, "b"), picture(12, "c"))
    result = await returning(ToolResult("three", pictures)).call("ana", "santo_echo", {})
    assert isinstance(result, ToolResult)
    assert result.images == pictures[:2]
    assert result.text.startswith("three\n1 image(s) not attached")


async def _invoked(db: Database, tmp_path: Path) -> tuple[ToolRegistry, Audit]:
    audit = Audit(db, tmp_path)
    registry = ToolRegistry(audit=audit)

    async def echo(agent_id: str, arguments: dict[str, Any]) -> str:
        if arguments.get("s") == "no":
            raise ToolError("refused")
        if arguments.get("s") == "wait":
            await asyncio.sleep(60)
        return f"echo {arguments['s']}"

    registry.register(Tool("santo_echo", "", SCHEMA, echo))
    return registry, audit


def _trail(audit: Audit) -> list[tuple[str, dict[str, Any]]]:
    return [(event.kind, event.payload) for event in audit.list()]


async def test_invoke_records_the_call_and_its_outcome(db: Database, tmp_path: Path) -> None:
    registry, audit = await _invoked(db, tmp_path)
    assert await registry.invoke("ana", "santo_echo", {"s": "hi"}) == ("echo hi", False)
    place = {"step": 2, "of": 3}
    assert await registry.invoke("ana", "santo_echo", {"s": "no"}, batch=place) == ("refused", True)
    assert _trail(audit) == [
        ("tool.invoked", {"tool": "santo_echo", "arguments": {"s": "hi"}}),
        ("tool.returned", {"tool": "santo_echo", "is_error": False, "text": "echo hi"}),
        ("tool.invoked", {"tool": "santo_echo", "arguments": {"s": "no"}, "batch": place}),
        (
            "tool.returned",
            {"tool": "santo_echo", "is_error": True, "text": "refused", "batch": place},
        ),
    ]


async def test_invoke_records_the_outcome_of_a_cancelled_call(db: Database, tmp_path: Path) -> None:
    registry, audit = await _invoked(db, tmp_path)
    call = asyncio.create_task(registry.invoke("ana", "santo_echo", {"s": "wait"}))
    await asyncio.sleep(0.05)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert _trail(audit)[-1] == (
        "tool.returned",
        {"tool": "santo_echo", "is_error": True, "text": "cancelled"},
    )
