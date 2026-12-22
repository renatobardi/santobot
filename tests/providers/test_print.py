from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from fakes import PRIVATE, Handlers, wait_gone
from santobot.providers.base import (
    ProviderError,
    ProviderEvent,
    ProviderTimeout,
    SessionInfo,
    TurnResult,
)
from santobot.providers.print import PrintProvider

FAKE = str(Path(__file__).parent.parent / "fakes" / "fake_devin_print.py")
PROMPT = "sensitive prompt: ção"


def removed(path: str) -> bool:
    return not Path(path).exists()


class Rig:
    def __init__(self, tmp_path: Path) -> None:
        self.record = tmp_path / "record.json"
        self.workspace = tmp_path / "ws"
        self.workspace.mkdir()
        self.handlers = Handlers()

    async def ready(self, mode: str = "ok", **kwargs: Any) -> PrintProvider:
        env = {
            "FAKE_PRINT_RECORD": str(self.record),
            "FAKE_PRINT_MODE": mode,
            "FAKE_EXTRA": "yes",
        }
        kwargs.setdefault("command", (sys.executable, FAKE))
        provider = PrintProvider(self.handlers, env=env, **kwargs)
        await provider.start()
        await provider.open_session(cwd=self.workspace)
        return provider

    def seen(self) -> Any:
        return json.loads(self.record.read_text())

    async def spawned(self) -> Any:
        async with asyncio.timeout(3):
            while not self.record.exists():  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        return self.seen()


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path)


@pytest.fixture
async def hanging(rig: Rig) -> AsyncIterator[tuple[PrintProvider, asyncio.Task[TurnResult]]]:
    provider = await rig.ready("hang")
    task = asyncio.create_task(provider.prompt(PROMPT))
    await rig.spawned()
    yield provider, task
    await provider.close()


Hanging = tuple[PrintProvider, "asyncio.Task[TurnResult]"]


async def test_lifecycle_and_synthetic_session(rig: Rig) -> None:
    provider = PrintProvider(rig.handlers)
    assert provider.name == "print"
    assert not provider.alive
    info = await provider.start()
    assert (info.can_load_session, info.raw) == (False, {})
    assert provider.alive
    session = await provider.open_session(cwd=rig.workspace, resume_session_id="x")
    assert session == SessionInfo("print", False, (), "auto")
    await provider.set_mode("plan")
    session = await provider.open_session(cwd=rig.workspace)
    assert session.current_mode == "plan"
    await provider.close()
    await provider.close()
    assert not provider.alive
    with pytest.raises(ProviderError):
        await provider.prompt("x")


async def test_prompt_success(rig: Rig) -> None:
    provider = await rig.ready()
    result = await provider.prompt(PROMPT)
    assert result == TurnResult("end_turn", "the answer: é", {})
    assert rig.handlers.events == [ProviderEvent("message", {"text": "  the answer: é\n\n"})]
    seen = rig.seen()
    assert seen["argv"] == [
        "-p",
        "--prompt-file",
        seen["prompt_file"],
        "--permission-mode",
        "auto",
        "--respect-workspace-trust",
        "false",
    ]
    assert seen["prompt"] == PROMPT
    assert PROMPT not in " ".join(seen["argv"])
    assert seen["file_mode"] == PRIVATE
    assert removed(seen["prompt_file"])
    assert Path(seen["cwd"]) == rig.workspace.resolve()
    assert seen["extra"] == "yes"


async def test_config_model_and_mode_flags(rig: Rig) -> None:
    config = rig.workspace.parent / "devin.json"
    provider = await rig.ready(config_path=config, model="opus")
    await provider.set_mode("ask")
    await provider.prompt("x")
    argv = rig.seen()["argv"]
    assert argv[argv.index("--permission-mode") + 1] == "ask"
    assert argv[argv.index("--config") + 1] == str(config.resolve())
    assert argv[argv.index("--model") + 1] == "opus"


async def test_the_prompt_is_kept_beside_the_config(rig: Rig, tmp_path: Path) -> None:
    # A sandboxed agent may write to the system's temporary directory.
    private = tmp_path / "agent"
    private.mkdir()
    provider = await rig.ready(config_path=private / "devin.json")
    await provider.prompt(PROMPT)
    seen = rig.seen()
    assert Path(seen["prompt_file"]).parent.samefile(private)
    assert seen["file_mode"] == PRIVATE
    assert list(private.iterdir()) == []


async def test_lingering_grandchild_does_not_block_success(rig: Rig) -> None:
    provider = await rig.ready("linger", timeout_s=3)
    result = await asyncio.wait_for(provider.prompt("x"), 2)
    assert result.text == "the answer: é"
    assert await wait_gone(rig.seen()["grandchild"])


async def test_non_zero_exit_raises_with_stderr_tail(rig: Rig) -> None:
    provider = await rig.ready("fail")
    with pytest.raises(ProviderError) as caught:
        await provider.prompt(PROMPT)
    message = str(caught.value)
    assert "boom: model unavailable" in message
    assert "3" in message
    assert len(message) < 2100
    assert PROMPT not in message
    assert removed(rig.seen()["prompt_file"])
    assert rig.handlers.events == []


async def test_timeout_kills_tree(rig: Rig) -> None:
    provider = await rig.ready("hang", timeout_s=0.2)
    with pytest.raises(ProviderTimeout):
        await asyncio.wait_for(provider.prompt(PROMPT), 3)
    seen = rig.seen()
    assert await wait_gone(seen["pid"], seen["grandchild"])
    assert removed(seen["prompt_file"])


async def test_cancel(rig: Rig, hanging: Hanging) -> None:
    provider, task = hanging
    await provider.cancel()
    result = await asyncio.wait_for(task, 3)
    assert result == TurnResult("cancelled", "", {})
    seen = rig.seen()
    assert await wait_gone(seen["pid"], seen["grandchild"])
    assert removed(seen["prompt_file"])


async def test_task_cancellation_cleans_up(rig: Rig, hanging: Hanging) -> None:
    _, task = hanging
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    seen = rig.seen()
    assert await wait_gone(seen["pid"], seen["grandchild"])
    assert removed(seen["prompt_file"])


async def test_concurrent_prompt_rejected(hanging: Hanging) -> None:
    provider, task = hanging
    with pytest.raises(ProviderError, match="in progress"):
        await provider.prompt("two")
    await provider.cancel()
    await asyncio.wait_for(task, 3)


async def test_spawn_failure_removes_prompt_file(
    rig: Rig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "tmpdir"
    scratch.mkdir()
    monkeypatch.setattr("tempfile.tempdir", str(scratch))
    provider = await rig.ready(command=("/nonexistent/devin",))
    with pytest.raises(ProviderError):
        await provider.prompt(PROMPT)
    assert list(scratch.iterdir()) == []


async def test_cancel_while_spawning(rig: Rig) -> None:
    provider = await rig.ready("hang")
    task = asyncio.create_task(provider.prompt("x"))
    await asyncio.sleep(0)  # the prompt has started but has no process yet
    await provider.cancel()
    assert (await asyncio.wait_for(task, 3)).stop_reason == "cancelled"
