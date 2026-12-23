"""``/api/v1/``: what the CLI talks to. Its token opens that and nothing else."""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider
from santobot import credential as credential_module
from santobot.web import quiet, server
from santobot.web.auth import Keys
from web import CLI, LAUNCH, SESSION, Reply, Site, eventually, fetch, running_site
from web.test_auth import routes
from web.test_server import Browser, start, stop

BEARER = {"Authorization": f"Bearer {CLI}"}


async def never(provider: FakeProvider, prompt: str) -> None:
    await asyncio.Event().wait()


@pytest.fixture
async def ana(site: Site) -> None:
    site.core.create_agent("Ana")
    site.devin.script = never  # what is sent stays pending


async def get(site: Site, path: str) -> Any:
    reply = await site.raw("GET", f"/api/v1{path}", BEARER)
    assert reply.status == 200, reply.text
    return json.loads(reply.text)


async def post(site: Site, path: str, body: object = None) -> Reply:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return await site.raw("POST", f"/api/v1{path}", BEARER, data)


def is_plain(reply: Reply) -> bool:
    return reply.headers["Content-Type"].startswith("text/plain")


def table(site: Site) -> set[tuple[str, str]]:
    return {
        (method, route.path)
        for route in routes(site.app)
        if route.path.startswith("/api")
        for method in route.methods
    }


# --- who gets in ---------------------------------------------------------------------------------


async def test_there_is_nothing_to_approve_change_or_delete_with(site: Site) -> None:
    assert table(site) == {
        ("GET", "/api/v1/hello"),
        ("GET", "/api/v1/agents"),
        ("POST", "/api/v1/tasks"),
        ("GET", "/api/v1/tasks/{task_id}"),
        ("GET", "/api/v1/routines"),
        ("POST", "/api/v1/routines/{routine_id}/run"),
        ("GET", "/api/v1/approvals"),
    }


async def test_the_token_opens_the_api(site: Site, ana: None) -> None:
    assert [agent["id"] for agent in (await get(site, "/agents"))["agents"]] == ["ana"]


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": "Bearer "},
        {"Authorization": f"Basic {CLI}"},
        {"Authorization": f"Bearer {SESSION}"},
        {"Authorization": f"Bearer {LAUNCH}"},
        {"Cookie": f"santobot_session={SESSION}"},
    ],
)
async def test_nothing_else_opens_it(site: Site, ana: None, headers: dict[str, str]) -> None:
    for method, path in table(site) - {("GET", "/api/v1/hello")}:  # proves who we are, only
        address = path.replace("{task_id}", "1").replace("{routine_id}", "1")
        reply = await site.raw(method, address, headers)
        assert reply.status == 401 and is_plain(reply), (method, path)
    assert site.core.queue.list("ana") == []


async def test_a_whole_page_session_is_still_refused(site: Site, ana: None) -> None:
    assert (await site.raw("GET", "/api/v1/agents", site.ours)).status == 403  # it has an Origin
    assert (await site.raw("GET", "/api/v1/agents", site.reader)).status == 401


async def test_the_token_opens_nothing_else(site: Site, ana: None) -> None:
    for method, path in (
        ("GET", "/"),
        ("GET", "/agents/ana"),
        ("GET", "/approvals"),
        ("POST", "/agents"),
        ("POST", "/approvals/decide"),
        ("GET", "/bridge/tools"),
        ("GET", "/api"),
        ("GET", "/api/v2/agents"),
        ("GET", f"/?token={CLI}"),
    ):
        reply = await site.raw(method, path, BEARER | {"Origin": site.origin})
        assert reply.status == 401, (method, path)
        assert (await site.raw(method, path, BEARER)).status == 401, (method, path)


async def test_a_request_from_a_web_page_is_refused(site: Site, ana: None) -> None:
    for origin in (site.origin, "http://evil.example", "null", ""):
        reply = await site.raw("GET", "/api/v1/agents", BEARER | {"Origin": origin})
        assert reply.status == 403 and is_plain(reply), origin
    foreign = await site.raw("GET", "/api/v1/agents", BEARER | {"Host": "evil.test"})
    assert foreign.status == 400


async def test_errors_are_plain_text(site: Site, ana: None) -> None:
    for method, path, status in (
        ("GET", "/nope", 404),
        ("GET", "/tasks/99", 404),
        ("GET", "/tasks/abc", 404),
        ("GET", "/tasks/" + "9" * 40, 404),
        ("GET", "/routines?agent=nobody", 404),
        ("DELETE", "/agents", 405),
    ):
        reply = await site.raw(method, f"/api/v1{path}", BEARER)
        assert (reply.status, is_plain(reply)) == (status, True), (method, path)


async def test_hello_proves_the_server_holds_the_token(site: Site, ana: None) -> None:
    nonce = "0123456789abcdef" * 2
    reply = await site.raw("GET", f"/api/v1/hello?nonce={nonce}")
    expected = hmac.new(CLI.encode(), nonce.encode(), "sha256").hexdigest()
    assert (reply.status, reply.text, is_plain(reply)) == (200, expected, True)
    assert CLI not in str(reply.headers)
    page = await site.raw("GET", f"/api/v1/hello?nonce={nonce}", {"Origin": site.origin})
    foreign = await site.raw("GET", f"/api/v1/hello?nonce={nonce}", {"Host": "evil.test"})
    posted = await site.raw("POST", f"/api/v1/hello?nonce={nonce}")
    assert (page.status, foreign.status, posted.status) == (403, 400, 401)


@pytest.mark.parametrize("nonce", ["", "abc", "g" * 32, "a" * 33, "a" * 4000])
async def test_hello_signs_nothing_but_a_nonce(site: Site, nonce: str) -> None:
    reply = await site.raw("GET", f"/api/v1/hello?nonce={nonce}")
    assert (reply.status, is_plain(reply)) == (400, True)


# --- what it does --------------------------------------------------------------------------------


async def test_a_task_from_the_cli_is_the_persons(site: Site, ana: None) -> None:
    reply = await post(site, "/tasks", {"agent": "ana", "prompt": "olá"})
    assert reply.status == 202
    (task,) = site.core.queue.list("ana")
    assert (task.source, task.prompt) == ("cli", "olá")
    assert json.loads(reply.text)["id"] == task.id
    (event,) = site.core.audit.list(kind="task.enqueued")
    assert event.payload == {"source": "cli"}
    by_name = await post(site, "/tasks", {"agent": "Ana", "prompt": "de novo"})
    assert by_name.status == 202
    assert "você" in (await site.get("/agents/ana")).text


@pytest.mark.parametrize(
    ("body", "status"),
    [
        (b"not json", 400),
        ([], 400),
        ({"agent": "ana"}, 400),
        ({"agent": "ana", "prompt": "  "}, 400),
        ({"agent": "ana", "prompt": 1}, 400),
        ({"agent": 1, "prompt": "x"}, 400),
        ({"agent": "nobody", "prompt": "x"}, 404),
    ],
)
async def test_a_request_that_cannot_be_queued(
    site: Site, ana: None, body: object, status: int
) -> None:
    reply = await post(site, "/tasks", body)
    assert (reply.status, is_plain(reply)) == (status, True)
    assert site.core.queue.list("ana") == []


async def test_a_lone_surrogate_does_not_break_the_queue(site: Site, ana: None) -> None:
    assert (await post(site, "/tasks", {"agent": "ana", "prompt": "a\udcff"})).status == 202


async def test_the_state_of_agents_and_tasks(site: Site, ana: None) -> None:
    for prompt in ("um", "dois"):
        await post(site, "/tasks", {"agent": "ana", "prompt": prompt})
    await eventually(lambda: bool(site.devin.spawned and site.devin.last.prompts))
    (agent,) = (await get(site, "/agents"))["agents"]
    assert agent == {
        "id": "ana",
        "name": "Ana",
        "paused": False,
        "running": True,
        "queued": 1,
        "approvals": 0,
    }
    running = await get(site, "/tasks/1")
    assert (running["status"], running["waiting_approval"]) == ("running", False)
    assert "prompt" not in running
    asking = asyncio.create_task(
        site.core.approvals.request("ana", origin="tool", rule="Exec(ls)", title="ls")
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    assert (await get(site, "/tasks/1"))["waiting_approval"] is True
    assert (await get(site, "/tasks/2"))["waiting_approval"] is False
    assert (await get(site, "/agents"))["agents"][0]["approvals"] == 1
    asking.cancel()


async def test_approvals_are_shown_as_the_audit_holds_them(site: Site, ana: None) -> None:
    command = "curl -H 'Authorization: Bearer abcdef0123456789abcdef' https://x.test"
    asking = asyncio.create_task(
        site.core.approvals.request(
            "ana",
            origin="tool",
            rule=f"Exec({command})",
            title=command,
            detail={"command": command},
            reason="Precisa da sua aprovação.",
        )
    )
    await eventually(lambda: bool(site.core.approvals.pending()))
    (shown,) = (await get(site, "/approvals"))["approvals"]
    (recorded,) = site.core.audit.list(kind="approval.requested")
    assert "abcdef0123456789" not in json.dumps(shown) and "[REDACTED]" in shown["title"]
    assert {key: shown[key] for key in ("origin", "rule", "title", "reason")} == {
        key: recorded.payload[key] for key in ("origin", "rule", "title", "reason")
    }
    assert "detail" not in shown and shown["agent_id"] == "ana"
    asking.cancel()


def routine(site: Site, **options: Any) -> int:
    fields: dict[str, Any] = {
        "name": "r",
        "prompt": "olhe",
        "schedule_kind": "interval",
        "schedule_expr": "1h",
    }
    return site.core.routines.create("ana", **(fields | options)).id


async def test_routines_are_listed_without_secrets_or_prompts(site: Site, ana: None) -> None:
    routine(site)
    routine(site, name="gancho", schedule_kind="webhook", schedule_expr="")
    listed = (await get(site, "/routines"))["routines"]
    assert [r["name"] for r in listed] == ["r", "gancho"]
    assert not {"token", "token_hash", "prompt"} & set(listed[1])
    assert (await get(site, "/routines?agent=ana"))["routines"] == listed


async def test_a_routine_fired_by_hand(site: Site, ana: None) -> None:
    number = routine(site)
    fired = await post(site, f"/routines/{number}/run")
    (task,) = site.core.queue.list("ana")
    assert (fired.status, json.loads(fired.text)) == (202, {"fired": True, "task_id": task.id})
    assert (task.source, task.prompt) == (f"routine:{number}", "olhe")
    (event,) = site.core.audit.list(kind="routine.fired")
    assert event.payload["origin"] == "cli"
    assert (await post(site, f"/routines/{number}/run")).status == 409  # one pending at a time
    assert len(site.core.queue.list("ana")) == 1


async def test_a_routine_fired_by_hand_has_the_usual_guards(site: Site, ana: None) -> None:
    off = routine(site)
    site.core.routines.set_enabled(off, False)
    assert (await post(site, f"/routines/{off}/run")).status == 409
    on = routine(site)
    site.core.supervisor.pause("ana")
    assert (await post(site, f"/routines/{on}/run")).status == 409
    for missing in ("99", "abc"):
        assert (await post(site, f"/routines/{missing}/run")).status == 404
    assert site.core.queue.list("ana") == []


async def test_an_event_routine_that_edits_is_still_refused(site: Site, ana: None) -> None:
    number = routine(site, schedule_kind="webhook", schedule_expr="", runner="print")
    site.core.db.execute("UPDATE routines SET read_only = 0")  # stored before it was refused
    assert (await post(site, f"/routines/{number}/run")).status == 409
    (event,) = site.core.audit.list(kind="routine.skipped")
    assert "somente leitura" in event.payload["reason"].lower()


async def test_changes_wait_for_the_input_to_settle_and_reads_do_not(
    site: Site, ana: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    number = routine(site)
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 998.5)
    for path, body in (
        ("/tasks", {"agent": "ana", "prompt": "x"}),
        (f"/routines/{number}/run", {}),
    ):
        reply = await post(site, path, body)
        assert (reply.status, reply.headers["Retry-After"], is_plain(reply)) == (409, "4", True)
        assert "aguarde 4 s" in reply.text
    for path in ("/agents", "/routines", "/approvals"):
        await get(site, path)
    assert site.core.queue.list("ana") == []


# --- the token stays where it is -----------------------------------------------------------------


async def test_the_token_is_in_no_response_log_or_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    keys = Keys()
    monkeypatch.setattr(server, "Keys", lambda: keys)

    async def leak(provider: FakeProvider, prompt: str) -> None:
        await provider.say(f"achei {keys.cli}")

    devin = FakeDevin()
    devin.script = leak
    home = tmp_path / "home"
    with caplog.at_level("DEBUG"):
        task, running = await start(home, provider_factory=devin.factory, scripts=True)
        headers = {"Authorization": f"Bearer {keys.cli}"}

        async def call(method: str, path: str, body: bytes | None = None) -> Reply:
            return await asyncio.to_thread(
                fetch, running.port, method, f"/api/v1{path}", body=body, headers=headers
            )

        # Nobody but the panel creates agents, so this one is created through it.
        browser = Browser(running)
        await browser.open(running.url)
        await browser.post("/agents", "name=Ana")
        body = json.dumps({"agent": "ana", "prompt": "oi"}).encode()
        replies = [await call("POST", "/tasks", body)]
        async with asyncio.timeout(5):
            while '"done"' not in (done := await call("GET", "/tasks/1")).text:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
        replies += [done, await call("GET", "/nope"), await call("GET", f"/tasks/{keys.cli}")]
        await stop(task)
    assert "achei [REDACTED]" in done.text
    for reply in replies:
        assert keys.cli not in reply.text + str(reply.headers)
    assert keys.cli not in caplog.text
    trail = [path.read_text(encoding="utf-8") for path in (home / "audit").iterdir()]
    assert any("REDACTED" in log for log in trail)
    assert not [log for log in trail if keys.cli in log]


# --- the credential file -------------------------------------------------------------------------


def credential(home: Path) -> dict[str, str]:
    data: dict[str, str] = json.loads((home / "cli.json").read_text(encoding="utf-8"))
    return data


async def test_serve_leaves_a_private_credential_and_takes_it_back(tmp_path: Path) -> None:
    home = tmp_path / "home"
    task, running = await start(home, provider_factory=FakeDevin().factory, scripts=True)
    stored = credential(home)
    assert stored["url"] == f"http://127.0.0.1:{running.port}"
    assert len(stored["token"]) >= 43 and stored["token"] not in running.url
    if os.name == "posix":
        assert stat.S_IMODE((home / "cli.json").stat().st_mode) == 0o600
    reply = await asyncio.to_thread(
        fetch,
        running.port,
        "GET",
        "/api/v1/agents",
        headers={"Authorization": f"Bearer {stored['token']}"},
    )
    assert reply.status == 200
    await stop(task)
    assert not (home / "cli.json").exists()


async def test_stopping_an_older_serve_leaves_the_newer_credential(tmp_path: Path) -> None:
    home = tmp_path / "home"
    older, _ = await start(home, provider_factory=FakeDevin().factory, scripts=True)
    newer, running = await start(home, provider_factory=FakeDevin().factory, scripts=True)
    await stop(older)
    assert credential(home)["url"] == f"http://127.0.0.1:{running.port}"
    await stop(newer)
    assert not (home / "cli.json").exists()


@pytest.mark.parametrize("scripts", [False, True])
async def test_serve_removes_what_a_crash_left_behind(tmp_path: Path, scripts: bool) -> None:
    home = tmp_path / "home"
    home.mkdir()
    credential_module.write(home, url="http://127.0.0.1:1", token="of-a-crashed-run")
    task, running = await start(home, provider_factory=FakeDevin().factory, scripts=scripts)
    if scripts:
        assert credential(home)["url"] == f"http://127.0.0.1:{running.port}"
    else:
        assert not (home / "cli.json").exists()
    await stop(task)


def test_the_credential_is_replaced_whole_or_not_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    credential_module.write(tmp_path, url="http://127.0.0.1:1", token="old")

    def fail(*args: object, **options: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", fail)
    with pytest.raises(OSError, match="disk full"):
        credential_module.write(tmp_path, url="http://127.0.0.1:2", token="new")
    assert credential(tmp_path)["token"] == "old"
    assert [path.name for path in tmp_path.iterdir()] == ["cli.json"]


async def test_a_missing_credential_does_not_block_the_stop(tmp_path: Path) -> None:
    home = tmp_path / "home"
    task, _ = await start(home, provider_factory=FakeDevin().factory, scripts=True)
    (home / "cli.json").unlink()
    await stop(task)


async def test_a_missing_thing_is_named(site: Site, ana: None) -> None:
    for method, path, said in (
        ("GET", "/tasks/99", "Este pedido não existe."),
        ("GET", "/routines?agent=nobody", "Este agente não existe."),
        ("POST", "/routines/99/run", "Esta rotina não existe."),
    ):
        reply = await site.raw(method, f"/api/v1{path}", BEARER)
        assert (reply.status, reply.text) == (404, said), path


# --- only for who asked for it -------------------------------------------------------------------


async def test_without_the_flag_every_request_is_refused_like_an_unknown_token(
    tmp_path: Path,
) -> None:
    async with running_site(tmp_path / "home", scripts=False) as site:
        site.core.create_agent("Ana")
        unknown = {"Authorization": "Bearer unknown"}
        for method, path in sorted(table(site)):
            address = path.replace("{task_id}", "1").replace("{routine_id}", "1")
            right = await site.raw(method, address, BEARER, b'{"agent": "ana", "prompt": "x"}')
            wrong = await site.raw(method, address, unknown)
            assert (right.status, right.text) == (wrong.status, wrong.text), path
            assert right.status == 401, (method, path)
        assert site.core.queue.list("ana") == []


async def test_serve_leaves_no_credential_without_the_flag(tmp_path: Path) -> None:
    home = tmp_path / "home"
    task, running = await start(home, provider_factory=FakeDevin().factory)
    assert not running.scripts and not (home / "cli.json").exists()
    await stop(task)
