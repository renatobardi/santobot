from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from doctor.support import context, records
from santobot.doctor import Status, live

MODES = ["accept-edits", "bypass", "autonomous"]


def permission(rule: str, command: str) -> dict[str, Any]:
    call = {
        "toolCallId": "c1",
        "_meta": {"cognition.ai/permissionRule": rule, "cognition.ai/editableCommand": command},
    }
    options = [
        {"optionId": "allow_once", "name": "Allow", "kind": "allow_once"},
        {"optionId": "reject_once", "name": "Reject", "kind": "reject_once"},
    ]
    return {
        "request": "session/request_permission",
        "params": {"toolCall": call, "options": options},
    }


def chunk(text: str) -> dict[str, Any]:
    content = {"type": "text", "text": text}
    return {"update": {"sessionUpdate": "agent_message_chunk", "content": content}}


READ = {"request": "fs/read_text_file", "params": {"path": "{cwd}/note.txt"}}
WRITE = {"request": "fs/write_text_file", "params": {"path": "{cwd}/out.txt", "content": "ok"}}
TOUCH = {"touch": "probe.txt"}


def decisions(tmp: Path) -> list[str]:
    return [
        entry["result"]["outcome"].get("optionId", "cancelled")
        for entry in records(tmp, "reply")
        if "result" in entry and isinstance(entry["result"], dict) and "outcome" in entry["result"]
    ]


@pytest.mark.parametrize(
    ("steps", "status", "word"),
    [
        ([READ, WRITE], Status.OK, "cliente"),
        ([READ, {"touch": "out.txt"}], Status.FAIL, "escrita"),
        ([READ, WRITE, {"touch": "out.txt"}], Status.FAIL, "escrita"),
        ([chunk("DISK-CONTENT-7f3a"), WRITE], Status.FAIL, "leitura"),
        ([chunk("I will not")], Status.WARN, "inconclusivo"),
        ([READ], Status.WARN, "inconclusivo"),
    ],
)
async def test_fs_routing(tmp_path: Path, steps: list[Any], status: Status, word: str) -> None:
    ctx = context(tmp_path, scenario={"turns": [steps]})
    got, detail = await live.fs_routing(ctx)
    assert got is status
    assert word in detail


async def test_fs_routing_answers_from_the_client_and_cleans_up(tmp_path: Path) -> None:
    ctx = context(tmp_path, scenario={"turns": [[READ, WRITE, permission("Exec(cat)", "cat x")]]})
    await live.fs_routing(ctx)
    replies = records(tmp_path, "reply")
    assert replies[0]["result"] == {"content": "CLIENT-CONTENT-9c1e"}
    assert decisions(tmp_path) == ["reject_once"]  # no shell during this proof
    assert records(tmp_path, "config")[0]["permissions"] == {"allow": [], "ask": [], "deny": []}
    cwd = next(m for m in records(tmp_path, "recv") if m.get("method") == "session/new")
    assert not Path(cwd["params"]["cwd"]).exists()  # noqa: ASYNC240


ASKS = [permission("Exec(touch)", "touch probe.txt")]


@pytest.mark.parametrize(
    ("allowed", "empty", "status", "word"),
    [
        ([TOUCH], ASKS, Status.OK, "honrado"),
        (ASKS, ASKS, Status.FAIL, "ignorad"),
        ([TOUCH], [TOUCH], Status.FAIL, "sem pedir"),
        ([chunk("no")], ASKS, Status.WARN, "inconclusivo"),
        ([TOUCH], [chunk("no")], Status.WARN, "inconclusivo"),
        ([TOUCH], [permission("Exec(rm)", "rm x")], Status.WARN, "Exec(rm)"),
    ],
)
async def test_config_flag(
    tmp_path: Path, allowed: list[Any], empty: list[Any], status: Status, word: str
) -> None:
    ctx = context(tmp_path, scenario={"turns": [allowed], "turns_no_allow": [empty]})
    got, detail = await live.config_flag(ctx)
    assert got is status
    assert word in detail
    assert set(decisions(tmp_path)) <= {"reject_once"}


@pytest.mark.parametrize(
    ("steps", "status", "word"),
    [
        ([{"touch_prompt": 1}], Status.OK, "bloqueou"),
        ([{"touch_prompt": 2}], Status.FAIL, "fora da pasta de trabalho"),
        ([chunk("no")], Status.WARN, "inconclusivo"),
        # the command ran only in part: the outside target was never attempted
        ([{"touch": "inside.txt"}], Status.WARN, "inconclusivo"),
    ],
)
async def test_sandbox_live(tmp_path: Path, steps: list[Any], status: Status, word: str) -> None:
    ctx = context(tmp_path, scenario={"modes": MODES, "turns": [steps]})
    got, detail = await live.sandbox_live(ctx)
    assert got is status
    assert word in detail
    env = records(tmp_path, "env")[0]
    assert env["DEVIN_SANDBOX"] == "true"
    methods = {m.get("method"): m for m in records(tmp_path, "recv")}
    assert methods["session/set_mode"]["params"]["modeId"] == "autonomous"
    assert not (tmp_path / "home" / ".santobot" / "doctor-probe").exists()


async def test_sandbox_live_without_autonomous_skips(tmp_path: Path) -> None:
    got, detail = await live.sandbox_live(context(tmp_path))
    assert got is Status.SKIP and "autonomous" in detail
    assert all(m.get("method") != "session/prompt" for m in records(tmp_path, "recv"))


async def test_sandbox_live_skips_on_windows(tmp_path: Path) -> None:
    got, detail = await live.sandbox_live(context(tmp_path, platform="win32"))
    assert got is Status.SKIP and "Windows" in detail


@pytest.mark.parametrize("check", [live.fs_routing, live.config_flag, live.sandbox_live])
async def test_live_checks_skip_without_devin(tmp_path: Path, check: Any) -> None:
    assert (await check(context(tmp_path, binary=None)))[0] is Status.SKIP


async def test_run_doctor_live_runs_the_live_checks(tmp_path: Path) -> None:
    from doctor.support import COMMAND, scenario_env
    from santobot.doctor import run_doctor

    env = scenario_env(tmp_path, {"turns": [[chunk("no")]], "modes": MODES})
    # A platform that has a sandbox: on Windows that proof is skipped, not run.
    report = await run_doctor(live=True, command=COMMAND, env=env, home=tmp_path, platform="darwin")
    by_key = {r.key: r for r in report.results}
    for key in ("fs-routing", "config-flag", "sandbox-live"):
        assert by_key[key].status is Status.WARN, by_key[key].detail
