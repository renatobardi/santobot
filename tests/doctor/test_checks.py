from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from doctor.support import COMMAND, Runner, completed, context, records, scenario_env
from santobot.computer import capture, linux, macos, windows
from santobot.doctor import Status, checks, environment, render, run_doctor

TIMEOUT = subprocess.TimeoutExpired(["devin"], 1)


async def test_run_check_turns_exceptions_into_fail(tmp_path: Path) -> None:
    async def broken() -> checks.Outcome:
        raise RuntimeError(f"boom in {Path.home()}/x\nsecond line" + "y" * 500)

    result = await checks.run_check("k", 3, "T", broken)
    assert (result.key, result.issue, result.title, result.status) == ("k", 3, "T", Status.FAIL)
    assert result.detail.startswith("RuntimeError: boom in ~/x")
    assert str(Path.home()) not in result.detail
    assert "\n" not in result.detail and len(result.detail) <= 220


async def test_run_check_times_out() -> None:
    async def slow() -> checks.Outcome:
        await asyncio.sleep(5)
        return Status.OK, ""

    result = await checks.run_check("k", None, "T", slow, timeout=0.05)
    assert (result.status, result.detail) == (Status.FAIL, "Tempo esgotado.")


async def test_subprocess_timeout_is_fail() -> None:
    async def slow() -> checks.Outcome:
        raise TIMEOUT

    result = await checks.run_check("k", None, "T", slow)
    assert (result.status, result.detail) == (Status.FAIL, "Tempo esgotado.")


async def test_devin_installed(tmp_path: Path) -> None:
    ctx = context(tmp_path, run=Runner({"--version": completed("devin 1.2.3 (abc)\nmore")}))
    status, detail = await checks.devin_installed(ctx)
    assert status is Status.OK
    assert "devin 1.2.3 (abc)" in detail and "more" not in detail


async def test_devin_missing(tmp_path: Path) -> None:
    status, detail = await checks.devin_installed(context(tmp_path, binary=None))
    assert status is Status.FAIL and "PATH" in detail


async def test_devin_version_error(tmp_path: Path) -> None:
    ctx = context(tmp_path, run=Runner({"--version": completed("", 2)}))
    assert (await checks.devin_installed(ctx))[0] is Status.FAIL


@pytest.mark.parametrize(
    ("reply", "status"),
    [
        (completed("Logged in (via browser)\nEmail: someone@corp.example"), Status.OK),
        (completed("Logged in (v)", 1), Status.FAIL),
        (completed("Not logged in. someone@corp.example"), Status.FAIL),
    ],
)
async def test_devin_auth(tmp_path: Path, reply: Any, status: Status) -> None:
    ctx = context(tmp_path, run=Runner({"auth status": reply}))
    got, detail = await checks.devin_auth(ctx)
    assert got is status
    assert "corp.example" not in detail
    assert ("devin auth login" in detail) is (status is Status.FAIL)


@pytest.mark.parametrize(
    "check",
    [checks.devin_auth, checks.acp_handshake, checks.permission_mode, checks.install_no_admin],
)
async def test_checks_skip_without_devin(tmp_path: Path, check: Any) -> None:
    assert (await check(context(tmp_path, binary=None)))[0] is Status.SKIP


@pytest.mark.parametrize(
    ("platform", "code", "status", "word"),
    [
        ("darwin", 0, Status.OK, "Seatbelt"),
        ("darwin", 1, Status.FAIL, "código 1"),
        ("linux", 0, Status.OK, "bwrap"),
        ("linux", 1, Status.WARN, "código 1"),
    ],
)
async def test_sandbox_unix(
    tmp_path: Path, platform: str, code: int, status: Status, word: str
) -> None:
    ctx = context(tmp_path, platform=platform, run=Runner({"sandbox setup": completed("", code)}))
    got, detail = await checks.sandbox(ctx)
    assert got is status and word in detail


@pytest.mark.parametrize("binary", [sys.executable, None])
async def test_sandbox_windows_is_expected_warning(tmp_path: Path, binary: str | None) -> None:
    run = Runner()
    status, detail = await checks.sandbox(
        context(tmp_path, platform="win32", binary=binary, run=run)
    )
    assert status is Status.WARN
    assert detail == "Devin não oferece sandbox no Windows; 'Total em sandbox' fica indisponível"
    assert run.calls == []


async def test_sandbox_skips_without_devin_on_unix(tmp_path: Path) -> None:
    assert (await checks.sandbox(context(tmp_path, binary=None)))[0] is Status.SKIP


async def test_install_inside_home_is_ok(tmp_path: Path) -> None:
    binary = tmp_path / "home" / ".local" / "bin" / "devin"
    binary.parent.mkdir(parents=True)
    binary.touch()
    ctx = context(tmp_path, binary=str(binary))
    status, detail = await checks.install_no_admin(ctx)
    assert status is Status.OK
    assert "~" in detail and str(tmp_path / "home") not in detail
    assert (tmp_path / "home" / ".santobot").is_dir()


async def test_system_wide_install_warns(tmp_path: Path) -> None:
    status, detail = await checks.install_no_admin(context(tmp_path, binary=sys.executable))
    assert status is Status.WARN and "admin" in detail


async def test_unwritable_santobot_home_fails(tmp_path: Path) -> None:
    (tmp_path / "blocker").touch()
    ctx = context(tmp_path, env={"SANTOBOT_HOME": str(tmp_path / "blocker")})
    assert (await checks.install_no_admin(ctx))[0] is Status.FAIL


@pytest.mark.parametrize(
    ("managed", "status", "word"),
    [
        (False, Status.OK, "não gerenciada"),
        (True, Status.WARN, "MDM"),
        (None, Status.SKIP, "motivo"),
    ],
)
async def test_mdm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed: bool | None,
    status: Status,
    word: str,
) -> None:
    monkeypatch.setattr(
        environment,
        "detect_management",
        lambda run, platform: environment.Management(managed, "motivo"),
    )
    got, detail = await checks.mdm(context(tmp_path))
    assert got is status and word in detail


async def test_org_policy_absent(tmp_path: Path) -> None:
    status, detail = await checks.org_policy(context(tmp_path, platform="linux"))
    assert status is Status.OK and "nenhuma política" in detail


async def test_org_policy_counts_rules(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"permissions": {"deny": ["Exec(rm)"], "ask": ["Exec(git)"]}}))
    ctx = context(tmp_path, env={"SANTOBOT_ORG_POLICY": str(policy)})
    status, detail = await checks.org_policy(ctx)
    assert status is Status.OK and "2 regra(s)" in detail and "policy.json" in detail


async def test_broken_org_policy_is_loud(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text("{nope")
    ctx = context(tmp_path, env={"SANTOBOT_ORG_POLICY": str(policy)})
    result = await checks.run_check("org-policy", 4, "T", lambda: checks.org_policy(ctx))
    assert result.status is Status.FAIL and "PolicyError" in result.detail


async def test_handshake_lists_modes_without_prompting(tmp_path: Path) -> None:
    ctx = context(tmp_path, scenario={"modes": ["accept-edits", "bypass"]})
    status, detail = await checks.acp_handshake(ctx)
    assert status is Status.OK
    assert "accept-edits, bypass" in detail and "session/load: sim" in detail
    methods = [m.get("method") for m in records(tmp_path, "recv")]
    assert "session/new" in methods and "session/prompt" not in methods
    cwd = next(m for m in records(tmp_path, "recv") if m.get("method") == "session/new")
    assert not Path(cwd["params"]["cwd"]).exists()  # noqa: ASYNC240


async def test_handshake_without_bypass_warns(tmp_path: Path) -> None:
    status, detail = await checks.acp_handshake(context(tmp_path, scenario={"load_session": False}))
    assert status is Status.WARN
    assert "modo total indisponível — possivelmente travado pela organização" in detail
    assert "session/load: não" in detail


async def test_handshake_with_dead_agent_fails(tmp_path: Path) -> None:
    ctx = context(tmp_path)
    Path(ctx.env["FAKE_ACP_SCENARIO"]).write_text("not json")  # noqa: ASYNC240
    result = await checks.run_check("acp", 2, "T", lambda: checks.acp_handshake(ctx))
    assert result.status is Status.FAIL


async def test_permission_mode_flag_ignored_and_set_mode_works(tmp_path: Path) -> None:
    ctx = context(tmp_path, scenario={"modes": ["accept-edits", "bypass"]})
    status, detail = await checks.permission_mode(ctx)
    assert status is Status.OK
    assert detail == (
        "--permission-mode é ignorado pelo acp; o SantoBot aplica o modo via session/set_mode"
    )
    assert records(tmp_path, "argv")[0] == ["--permission-mode", "dangerous", "acp"]
    modes = [m for m in records(tmp_path, "recv") if m.get("method") == "session/set_mode"]
    assert modes[0]["params"]["modeId"] == "bypass"
    assert all(m.get("method") != "session/prompt" for m in records(tmp_path, "recv"))


async def test_permission_mode_flag_now_honoured_warns(tmp_path: Path) -> None:
    scenario = {"modes": ["accept-edits", "bypass"], "current_mode": "bypass"}
    status, detail = await checks.permission_mode(context(tmp_path, scenario=scenario))
    assert status is Status.WARN and "bypass" in detail


async def test_permission_mode_without_bypass_warns(tmp_path: Path) -> None:
    status, detail = await checks.permission_mode(context(tmp_path))
    assert status is Status.WARN and "bypass" in detail


def doctor_env(tmp_path: Path, scenario: dict[str, Any]) -> dict[str, str]:
    return {**os.environ, **scenario_env(tmp_path, scenario)}


async def test_run_doctor_static_end_to_end(tmp_path: Path) -> None:
    scenario = {
        "modes": ["accept-edits", "bypass"],
        "auth_output": "Logged in\nName: Planted Person\nplanted@corp.example",
    }
    report = await run_doctor(
        command=COMMAND, env=doctor_env(tmp_path, scenario), home=tmp_path, probe_policy=True
    )
    status = {r.key: r.status for r in report.results}
    assert list(status) == [
        "devin-installed",
        "devin-auth",
        "acp-handshake",
        "fs-routing",
        "config-flag",
        "permission-mode",
        "org-policy",
        "sandbox",
        "sandbox-live",
        "screen-control",
        "install-no-admin",
        "mdm",
    ]
    assert {r.key: r.issue for r in report.results} == {
        "devin-installed": 6,
        "devin-auth": None,
        "acp-handshake": 2,
        "fs-routing": 2,
        "config-flag": 3,
        "permission-mode": 3,
        "org-policy": 4,
        "sandbox": 5,
        "sandbox-live": 5,
        "screen-control": 65,
        "install-no-admin": 6,
        "mdm": 6,
    }
    assert status["devin-auth"] is Status.OK and status["acp-handshake"] is Status.OK
    live = [r for r in report.results if r.key in ("fs-routing", "config-flag", "sandbox-live")]
    assert [r.status for r in live] == [Status.SKIP] * 3
    assert all("--live" in r.detail for r in live)
    assert report.policy_table and any(r.label == "Modo total" for r in report.policy_table)
    assert all(m.get("method") != "session/prompt" for m in records(tmp_path, "recv"))
    for color in (True, False):
        text = render(report, color=color)
        assert "planted@corp.example" not in text and "Planted Person" not in text


async def test_run_doctor_omits_table_when_policy_is_broken(tmp_path: Path) -> None:
    policy = tmp_path / "policy.json"
    policy.write_text("[]")
    env = {**doctor_env(tmp_path, {}), "SANTOBOT_ORG_POLICY": str(policy)}
    report = await run_doctor(command=COMMAND, env=env, probe_policy=True, home=tmp_path)
    assert report.policy_table is None
    assert next(r for r in report.results if r.key == "org-policy").status is Status.FAIL


async def test_run_doctor_without_devin(tmp_path: Path) -> None:
    report = await run_doctor(
        command=("devin-that-does-not-exist",), env=doctor_env(tmp_path, {}), home=tmp_path
    )
    status = {r.key: r.status for r in report.results}
    assert status["devin-installed"] is Status.FAIL
    assert status["devin-auth"] is status["acp-handshake"] is Status.SKIP
    assert status["org-policy"] is Status.OK
    assert report.policy_table is None


async def test_one_broken_check_does_not_hide_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(ctx: checks.Context) -> checks.Outcome:
        raise RuntimeError("boom")

    monkeypatch.setattr(checks, "mdm", boom)
    report = await run_doctor(command=COMMAND, env=doctor_env(tmp_path, {}), home=tmp_path)
    assert len(report.results) == 12
    assert report.results[-1].status is Status.FAIL


# --- screen control, over fake backends: no display is opened -----------------------------------


class Trusted:
    def __init__(self, trusted: bool) -> None:
        self.trusted = trusted

    def is_trusted(self) -> bool:
        return self.trusted


@pytest.mark.parametrize(
    ("accessibility", "recording", "status"),
    [(True, True, Status.OK), (False, True, Status.WARN), (True, False, Status.WARN)],
)
async def test_screen_control_on_macos(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    accessibility: bool,
    recording: bool,
    status: Status,
) -> None:
    monkeypatch.setattr(macos, "PyObjCNative", lambda: Trusted(accessibility))
    monkeypatch.setattr(capture, "screen_access_granted", lambda: recording)
    got, detail = await checks.screen_control(context(tmp_path, platform="darwin"))
    assert got is status
    assert "macOS" in detail
    words = {True: "concedida", False: "NÃO concedida"}
    assert f"Acessibilidade: {words[accessibility]}" in detail
    assert f"Gravação de Tela: {words[recording]}" in detail


async def test_screen_control_on_windows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "WindowsNative", object)
    status, detail = await checks.screen_control(context(tmp_path, platform="win32"))
    assert status is Status.OK
    assert "Windows" in detail and "pywinauto" in detail


async def test_screen_control_on_linux_x11(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[Any] = []
    threads: list[int] = []

    class Connection:
        def __init__(self, *, env: Any) -> None:
            seen.append(env)
            threads.append(threading.get_ident())

        def close(self) -> None:
            seen.append("closed")

    monkeypatch.setattr(linux, "X11Native", Connection)
    ctx = context(tmp_path, platform="linux", env={"DISPLAY": ":7"})
    status, detail = await checks.screen_control(ctx)
    assert status is Status.OK
    assert "X11" in detail and "libX11" in detail and "libXtst" in detail
    assert seen[0]["DISPLAY"] == ":7"
    assert seen[1:] == ["closed"]  # one connection per report, and it does not stay open
    assert threads != [threading.get_ident()]  # a held server grab would freeze the server


async def test_screen_control_on_wayland(tmp_path: Path) -> None:
    ctx = context(tmp_path, platform="linux", env={"XDG_SESSION_TYPE": "wayland"})
    status, detail = await checks.screen_control(ctx)
    assert status is Status.WARN
    assert detail.startswith("Wayland: não suportado")


async def test_screen_control_without_the_extra(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(linux, "X11Native", lambda *, env: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(checks, "find_spec", lambda name: None)
    status, detail = await checks.screen_control(context(tmp_path, platform="linux"))
    assert status is Status.WARN
    assert "santobot[computer]" in detail


async def test_screen_control_elsewhere(tmp_path: Path) -> None:
    status, _ = await checks.screen_control(context(tmp_path, platform="freebsd14"))
    assert status is Status.SKIP
