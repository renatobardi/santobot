from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from fakes import Handlers, wait_gone
from santobot.providers.acp import AcpProvider
from santobot.providers.base import (
    McpServerSpec,
    PermissionDecision,
    ProviderCrashed,
    ProviderError,
    ProviderEvent,
)

FAKE = str(Path(__file__).parent.parent / "fakes" / "fake_acp_agent.py")


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.record = tmp_path / "record.jsonl"
        self.handlers = Handlers()
        self.providers: list[AcpProvider] = []

    def provider(self, scenario: dict[str, Any] | None = None, **kwargs: Any) -> AcpProvider:
        path = self.tmp / "scenario.json"
        path.write_text(json.dumps({"record": str(self.record), **(scenario or {})}))
        env = {"FAKE_ACP_SCENARIO": str(path), **kwargs.pop("env", {})}
        kwargs.setdefault("command", (sys.executable, FAKE))
        provider = AcpProvider(self.handlers, env=env, **kwargs)
        self.providers.append(provider)
        return provider

    async def ready(self, scenario: dict[str, Any] | None = None) -> AcpProvider:
        provider = self.provider(scenario)
        await provider.start()
        await provider.open_session(cwd=self.tmp)
        return provider

    def entries(self, key: str) -> list[Any]:
        lines = self.record.read_text().splitlines()
        return [entry for entry in map(json.loads, lines) if key in entry]

    def received(self, method: str) -> list[Any]:
        return [e["recv"] for e in self.entries("recv") if e["recv"].get("method") == method]

    def reply(self, method: str) -> Any:
        return next(e["reply"] for e in self.entries("reply_to") if e["reply_to"] == method)

    async def until(self, condition: Callable[[], bool]) -> None:
        async with asyncio.timeout(3):
            while not condition():  # noqa: ASYNC110
                await asyncio.sleep(0.01)


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    rig = Rig(tmp_path)
    yield rig
    for provider in rig.providers:
        await provider.close()


def chunk(text: str, kind: str = "agent_message_chunk") -> dict[str, Any]:
    return {"update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}}}


OPTIONS = [
    {"optionId": "allow_session", "name": "session", "kind": "allow_always"},
    {"optionId": "allow_always", "name": "always", "kind": "allow_always"},
    {"optionId": "reject_always", "name": "never", "kind": "reject_always"},
    {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
    {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
]


def permission(options: list[dict[str, str]] = OPTIONS, **tool_call: Any) -> dict[str, Any]:
    call = {
        "toolCallId": "call-1",
        "_meta": {
            "cognition.ai/editableCommand": "touch c.txt",
            "cognition.ai/permissionRule": "Exec(touch)",
        },
        **tool_call,
    }
    return {
        "request": "session/request_permission",
        "params": {"toolCall": call, "options": options},
    }


async def test_handshake_declares_fs_and_reports_load_capability(rig: Rig) -> None:
    provider = rig.provider({"load_session": True, "stderr_lines": 20000})
    info = await provider.start()
    assert info.can_load_session is True
    assert info.raw["protocolVersion"] == 1
    assert provider.alive
    params = rig.received("initialize")[0]["params"]
    assert params["protocolVersion"] == 1
    assert params["clientCapabilities"] == {
        "fs": {"readTextFile": True, "writeTextFile": True},
        "terminal": False,
    }


SEES = {"cognition.ai/supportsImages": True}


def _models(current: str, *options: dict[str, Any]) -> dict[str, Any]:
    option = {"id": "model", "type": "select", "currentValue": current, "options": options}
    return {"session": {"configOptions": [{"id": "mode", "currentValue": "ask"}, option]}}


async def test_the_session_says_which_model_is_in_use(rig: Rig) -> None:
    images = "cognition.ai/supportsImages"
    fast = {"value": "fast", "name": "Fast", "_meta": {images: False}}
    slow = {"value": "slow", "name": "Slow", "_meta": {images: True}}
    provider = await rig.ready(_models("slow", fast, slow))
    session = await provider.open_session(cwd=rig.tmp)
    assert (session.model, session.sees_images) == ("slow", True)


@pytest.mark.parametrize("scenario", [{}, _models("x"), {"session": {"configOptions": None}}])
async def test_an_agent_that_says_less_about_its_model(rig: Rig, scenario: dict[str, Any]) -> None:
    session = await (await rig.ready(scenario)).open_session(cwd=rig.tmp)
    assert session.sees_images is None
    assert session.model == ("x" if scenario == _models("x") else None)


async def test_a_picture_goes_beside_the_text_as_an_image_block(rig: Rig) -> None:
    provider = await rig.ready()
    await provider.open_session(cwd=rig.tmp)
    await provider.prompt("o que é isto?", [b"\x89PNG-one"])
    (sent,) = rig.received("session/prompt")
    assert sent["params"]["prompt"] == [
        {"type": "text", "text": "o que é isto?"},
        {
            "type": "image",
            "mimeType": "image/png",
            "data": base64.b64encode(b"\x89PNG-one").decode(),
        },
    ]


@pytest.mark.parametrize("model", [{}, _models("x", {"value": "x", "_meta": SEES})])
async def test_an_agent_that_takes_no_image_prompts_sees_none(
    rig: Rig, model: dict[str, Any]
) -> None:
    provider = await rig.ready({"images": False, **model})
    assert (await provider.open_session(cwd=rig.tmp)).sees_images is False


async def test_new_session_modes_and_mcp_servers(rig: Rig) -> None:
    provider = rig.provider()
    await provider.start()
    server = McpServerSpec("mem", "py", ("-m", "x"), {"A": "1"})
    session = await provider.open_session(cwd=rig.tmp, mcp_servers=[server])
    assert (session.session_id, session.resumed) == ("steady-chips", False)
    assert session.available_modes == ("accept-edits", "ask", "plan")
    assert session.current_mode == "accept-edits"
    assert rig.received("session/new")[0]["params"] == {
        "cwd": str(rig.tmp),
        "mcpServers": [
            {
                "name": "mem",
                "command": "py",
                "args": ["-m", "x"],
                "env": [{"name": "A", "value": "1"}],
            }
        ],
    }


async def test_set_mode_emits_mode_event(rig: Rig) -> None:
    provider = await rig.ready()
    await provider.set_mode("plan")
    assert rig.received("session/set_mode")[0]["params"]["modeId"] == "plan"
    assert rig.handlers.events[-1] == ProviderEvent("mode", {"mode_id": "plan"})


async def test_message_chunks_concatenate_into_turn_result(rig: Rig) -> None:
    turn = [
        chunk("hmm", "agent_thought_chunk"),
        {"notify": "_cognition.ai/output"},
        {"raw": "garbage"},
        chunk("`a"),
        chunk(".txt`"),
        {"update": {"sessionUpdate": "usage_update", "used": 5, "size": 9}},
        {"update": {"sessionUpdate": "session_info_update", "title": "t"}},
    ]
    provider = await rig.ready({"turns": [turn, [chunk("second")]]})
    rig.handlers.events.clear()
    result = await provider.prompt("hi")
    assert (result.stop_reason, result.text) == ("end_turn", "`a.txt`")
    assert result.usage == {"totalTokens": 7}
    assert [e.kind for e in rig.handlers.events] == [
        "thought",
        "message",
        "message",
        "usage",
        "other",
    ]
    assert rig.handlers.events[0].data == {"text": "hmm"}
    assert rig.handlers.events[3].data["used"] == 5
    assert rig.handlers.events[4].data["type"] == "session_info_update"
    assert rig.handlers.events[4].data["raw"]["title"] == "t"
    assert rig.received("session/prompt")[0]["params"]["prompt"] == [{"type": "text", "text": "hi"}]
    assert (await provider.prompt("again")).text == "second"


async def test_tool_call_and_update_translation(rig: Rig) -> None:
    def text(value: str) -> dict[str, Any]:
        return {"type": "content", "content": {"type": "text", "text": value}}

    turn = [
        {
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "c1",
                "title": "Ran echo",
                "kind": "execute",
                "rawInput": {"command": "echo done"},
            }
        },
        {
            "update": {
                "sessionUpdate": "tool_call",
                "toolCallId": "c2",
                "title": "Read file",
                "kind": "read",
                "rawInput": {"file_path": "/w/a.txt"},
                "locations": [{"path": "/w/a.txt", "line": 3}, {"path": "/w/b.txt"}],
            }
        },
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "c1",
                "status": "completed",
                "content": [text("done"), {"type": "diff", "path": "b"}, text("more")],
            }
        },
        {
            "update": {
                "sessionUpdate": "tool_call_update",
                "toolCallId": "c2",
                "status": "in_progress",
            }
        },
    ]
    provider = await rig.ready({"turns": [turn]})
    rig.handlers.events.clear()
    await provider.prompt("go")
    assert [(e.kind, e.data) for e in rig.handlers.events] == [
        (
            "tool_call",
            {
                "tool_call_id": "c1",
                "title": "Ran echo",
                "tool_kind": "execute",
                "command": "echo done",
                "path": None,
                "paths": [],
                "raw_input": {"command": "echo done"},
            },
        ),
        (
            "tool_call",
            {
                "tool_call_id": "c2",
                "title": "Read file",
                "tool_kind": "read",
                "command": None,
                "path": "/w/a.txt",
                "paths": ["/w/a.txt", "/w/b.txt"],
                "raw_input": {"file_path": "/w/a.txt"},
            },
        ),
        ("tool_update", {"tool_call_id": "c1", "status": "completed", "output": "done\nmore"}),
        ("tool_update", {"tool_call_id": "c2", "status": "in_progress", "output": ""}),
    ]


async def test_fs_requests_routed_to_handlers(rig: Rig) -> None:
    turn = [
        {"request": "fs/read_text_file", "params": {"path": "/w/a.txt", "limit": 20001}},
        {"request": "fs/write_text_file", "params": {"path": "/w/b.txt", "content": "hello"}},
    ]
    provider = await rig.ready({"turns": [turn]})
    await provider.prompt("go")
    assert rig.handlers.reads == [("/w/a.txt", None, 20001)]
    assert rig.handlers.writes == [("/w/b.txt", "hello")]
    assert rig.reply("fs/read_text_file")["result"] == {"content": "CLIENT-SIDE-CONTENT-42\n"}
    write = rig.reply("fs/write_text_file")
    assert write["result"] is None
    assert "error" not in write


async def test_large_messages_pass_both_ways(rig: Rig) -> None:
    big = "y" * 300_000
    turn = [{"request": "fs/write_text_file", "params": {"path": "/w/big", "content": big}}]
    provider = await rig.ready({"turns": [turn]})
    await provider.prompt("go")
    assert rig.handlers.writes == [("/w/big", big)]


async def test_fs_denied_becomes_jsonrpc_error(rig: Rig) -> None:
    turn = [
        {"request": "fs/read_text_file", "params": {"path": "/w/secret.txt"}},
        {"request": "fs/write_text_file", "params": {"path": "/w/secret.txt", "content": "x"}},
    ]
    provider = await rig.ready({"turns": [turn]})
    assert (await provider.prompt("go")).stop_reason == "end_turn"
    for method in ("fs/read_text_file", "fs/write_text_file"):
        assert rig.reply(method)["error"]["message"] == "access denied: secret"


async def test_permission_request_is_translated(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[permission()]]})
    await provider.prompt("go")
    request = rig.handlers.permissions[0]
    assert request.tool_call_id == "call-1"
    assert request.rule == "Exec(touch)"
    assert request.command == "touch c.txt"
    assert (request.title, request.tool_kind, request.raw_input) == ("", None, {})
    assert [o.option_id for o in request.options] == [o["optionId"] for o in OPTIONS]
    assert request.options[0].kind == "allow_always"


async def test_permission_command_falls_back_to_raw_input(rig: Rig) -> None:
    where = [{"path": "/a"}, {"path": "/b"}]
    step = permission(
        _meta={}, rawInput={"command": "ls"}, title="Run", kind="execute", locations=where
    )
    provider = await rig.ready({"turns": [[step]]})
    await provider.prompt("go")
    request = rig.handlers.permissions[0]
    assert (request.rule, request.command, request.title) == ("", "ls", "Run")
    assert request.tool_kind == "execute"
    assert request.paths == ("/a", "/b")


@pytest.mark.parametrize(
    ("decision", "option_id"),
    [(PermissionDecision.ALLOW, "allow_once"), (PermissionDecision.REJECT, "reject_once")],
)
async def test_permission_picks_the_once_option(
    rig: Rig, decision: PermissionDecision, option_id: str
) -> None:
    rig.handlers.decision = decision
    provider = await rig.ready({"turns": [[permission()]]})
    await provider.prompt("go")
    outcome = rig.reply("session/request_permission")["result"]["outcome"]
    assert outcome == {"outcome": "selected", "optionId": option_id}


@pytest.mark.parametrize("decision", [PermissionDecision.ALLOW, PermissionDecision.REJECT])
async def test_permission_never_picks_always_options(
    rig: Rig, decision: PermissionDecision
) -> None:
    rig.handlers.decision = decision
    only_always = [o for o in OPTIONS if o["kind"].endswith("_always")]
    provider = await rig.ready({"turns": [[permission(only_always)]]})
    await provider.prompt("go")
    outcome = rig.reply("session/request_permission")["result"]["outcome"]
    assert outcome == {"outcome": "cancelled"}


async def test_cancel_while_permission_pending(rig: Rig) -> None:
    rig.handlers.decision = None
    provider = await rig.ready({"turns": [[permission()], [permission()]]})
    turn = asyncio.create_task(provider.prompt("go"))
    await asyncio.wait_for(rig.handlers.asked.wait(), 3)
    await provider.cancel()
    result = await asyncio.wait_for(turn, 3)
    assert result.stop_reason == "cancelled"
    outcome = rig.reply("session/request_permission")["result"]["outcome"]
    assert outcome == {"outcome": "cancelled"}
    assert "id" not in rig.received("session/cancel")[0]
    await rig.until(lambda: rig.handlers.permission_cancelled)
    # the next turn is not poisoned by the previous cancel
    rig.handlers.decision = PermissionDecision.ALLOW
    assert (await provider.prompt("again")).stop_reason == "end_turn"
    last = rig.entries("reply_to")[-1]["reply"]["result"]["outcome"]
    assert last == {"outcome": "selected", "optionId": "allow_once"}


async def test_permission_arriving_after_cancel_is_cancelled(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[chunk("x"), {"hang": True}, permission()]]})
    rig.handlers.events.clear()
    turn = asyncio.create_task(provider.prompt("go"))
    await rig.until(lambda: bool(rig.handlers.events))
    await provider.cancel()
    assert (await asyncio.wait_for(turn, 3)).stop_reason == "cancelled"
    assert rig.handlers.permissions == []
    outcome = rig.reply("session/request_permission")["result"]["outcome"]
    assert outcome == {"outcome": "cancelled"}


async def test_load_session_replays_history_flagged(rig: Rig) -> None:
    scenario = {
        "replay": [
            chunk("old question", "user_message_chunk")["update"],
            chunk("old answer")["update"],
        ],
        "after_load": [{"sessionUpdate": "current_mode_update", "currentModeId": "ask"}],
        "turns": [[chunk("new")]],
    }
    provider = rig.provider(scenario)
    await provider.start()
    session = await provider.open_session(cwd=rig.tmp, resume_session_id="old-id")
    assert (session.session_id, session.resumed, session.current_mode) == (
        "old-id",
        True,
        "accept-edits",
    )
    result = await provider.prompt("go")
    assert result.text == "new"
    assert [(e.kind, e.replay) for e in rig.handlers.events] == [
        ("other", True),
        ("message", True),
        ("mode", False),
        ("message", False),
    ]
    assert rig.received("session/load")[0]["params"]["sessionId"] == "old-id"
    assert rig.received("session/prompt")[0]["params"]["sessionId"] == "old-id"
    assert rig.received("session/new") == []


async def test_load_failure_falls_back_to_new_session(rig: Rig) -> None:
    provider = rig.provider({"load_error": True})
    await provider.start()
    session = await provider.open_session(cwd=rig.tmp, resume_session_id="gone")
    assert (session.session_id, session.resumed) == ("steady-chips", False)
    assert rig.handlers.events == []  # what the failed load or an unknown session sent


async def test_resume_without_capability_uses_new_session(rig: Rig) -> None:
    provider = rig.provider({"load_session": False})
    assert (await provider.start()).can_load_session is False
    session = await provider.open_session(cwd=rig.tmp, resume_session_id="old-id")
    assert session.resumed is False
    assert rig.received("session/load") == []


async def test_unknown_agent_request_gets_method_not_found(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[{"request": "terminal/create"}]]})
    await provider.prompt("go")
    assert rig.reply("terminal/create")["error"]["code"] == -32601


async def test_crash_mid_prompt(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[chunk("x"), {"exit": 9}]]})
    with pytest.raises(ProviderCrashed):
        await asyncio.wait_for(provider.prompt("go"), 3)
    assert not provider.alive
    with pytest.raises(ProviderCrashed):
        await provider.prompt("again")
    await provider.cancel()  # harmless on a dead agent


async def test_crash_is_detected_when_grandchild_keeps_stdout_open(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[{"grandchild": True}, {"exit": 9}]]})
    with pytest.raises(ProviderCrashed):
        await asyncio.wait_for(provider.prompt("go"), 3)
    assert await wait_gone(rig.entries("grandchild")[0]["grandchild"])


async def test_argv_and_env_with_all_options(rig: Rig) -> None:
    provider = rig.provider(
        config_path=Path("/cfg/devin.json"),
        model="opus",
        sandbox=True,
        env={"FAKE_EXTRA": "1"},
    )
    await provider.start()
    entry = rig.entries("argv")[0]
    assert entry["argv"] == ["--config", str(Path("/cfg/devin.json")), "acp", "--model", "opus"]
    assert entry["env"] == {
        "DEVIN_SANDBOX": "true",
        "FAKE_EXTRA": "1",
        "HOME": os.environ.get("HOME"),
    }


async def test_argv_and_env_defaults(rig: Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEVIN_SANDBOX", raising=False)
    await rig.provider().start()
    entry = rig.entries("argv")[0]
    assert entry["argv"] == ["acp"]
    assert entry["env"]["DEVIN_SANDBOX"] is None


async def test_concurrent_prompt_rejected(rig: Rig) -> None:
    provider = await rig.ready({"turns": [[{"hang": True}]]})
    first = asyncio.create_task(provider.prompt("one"))
    await asyncio.sleep(0)
    with pytest.raises(ProviderError, match="in progress"):
        await provider.prompt("two")
    await rig.until(lambda: bool(rig.received("session/prompt")))
    await provider.cancel()
    assert (await asyncio.wait_for(first, 3)).stop_reason == "cancelled"


async def test_missing_binary_and_not_started(rig: Rig) -> None:
    provider = rig.provider(command=("/nonexistent/devin",))
    with pytest.raises(ProviderError):
        await provider.start()
    assert not provider.alive
    with pytest.raises(ProviderError):
        await provider.prompt("x")


async def test_close_is_idempotent_and_kills_stubborn_agent(rig: Rig) -> None:
    provider = rig.provider({"ignore_eof": True})
    await provider.start()
    pid = rig.entries("argv")[0]["pid"]
    await asyncio.wait_for(provider.close(), 5)
    await provider.close()
    assert not provider.alive
    grandchild = rig.entries("grandchild")[0]["grandchild"]
    assert await wait_gone(pid, grandchild)


async def test_cancelled_close_still_kills_the_agent(rig: Rig) -> None:
    provider = rig.provider({"ignore_eof": True})
    await provider.start()
    pid = rig.entries("argv")[0]["pid"]
    closing = asyncio.create_task(provider.close())
    await rig.until(lambda: bool(rig.entries("grandchild")))
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert await wait_gone(pid, rig.entries("grandchild")[0]["grandchild"])


async def test_updates_of_another_session_are_ignored(rig: Rig) -> None:
    turn = [{**chunk("de outra sessão"), "session": "old-id"}, chunk("desta")]
    provider = rig.provider({"load_error": True, "turns": [turn]})
    await provider.start()
    await provider.open_session(cwd=rig.tmp, resume_session_id="old-id")
    rig.handlers.events.clear()
    assert (await provider.prompt("go")).text == "desta"
    assert [e.data for e in rig.handlers.events] == [{"text": "desta"}]


async def test_agent_dying_during_initialize(rig: Rig) -> None:
    provider = rig.provider(command=(sys.executable, "-c", "pass"))
    with pytest.raises(ProviderCrashed):
        await asyncio.wait_for(provider.start(), 3)
    assert not provider.alive
