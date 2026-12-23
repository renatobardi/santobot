from __future__ import annotations

import asyncio
import http.client
import inspect
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest

from fakes.fake_provider import FakeDevin, FakeProvider
from santobot import core as core_module
from santobot import credential as credential_module
from santobot.db import Database
from santobot.web import server
from santobot.web.auth import Keys
from santobot.web.server import PortUnavailable, Running, serve
from web import COOKIE, Reply, Site, eventually, fetch


async def start(home: Path, **options: Any) -> tuple[asyncio.Task[None], Running]:
    ready: asyncio.Future[Running] = asyncio.get_running_loop().create_future()
    options.setdefault("port", 0)  # never the real one: the owner's own serve may be up
    task = asyncio.create_task(serve(home, ready=ready.set_result, **options))
    await asyncio.wait({task, ready}, return_when=asyncio.FIRST_COMPLETED)
    if task.done():
        await task
    return task, ready.result()


async def stop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


class Browser:
    """Opens the link like a browser would and then uses what it was given."""

    def __init__(self, running: Running) -> None:
        self._port = running.port
        self._headers: dict[str, str] = {"Origin": f"http://127.0.0.1:{running.port}"}
        self.secrets: list[str] = []

    async def open(self, url: str) -> Reply:
        first = await self._fetch("GET", url.partition(str(self._port))[2])
        # The part after the # stays in the browser, out of reach of any server.
        page, _, csrf = first.headers["Location"].partition("#csrf=")
        assert (first.status, page) == (303, "/") and csrf
        cookie = first.headers["Set-Cookie"].split(";")[0]
        self._headers["Cookie"] = cookie
        self._headers["X-CSRF-Token"] = csrf
        self.secrets = [cookie.removeprefix(f"{COOKIE}="), csrf]
        return await self._fetch("GET", "/")

    async def get(self, path: str) -> Reply:
        return await self._fetch("GET", path)

    async def post(self, path: str, body: str) -> Reply:
        kind = {"Content-Type": "application/x-www-form-urlencoded"}
        return await self._fetch("POST", path, body.encode(), kind)

    async def _fetch(
        self, method: str, path: str, body: bytes | None = None, extra: Mapping[str, str] = {}
    ) -> Reply:
        headers = {**self._headers, **extra}
        return await asyncio.to_thread(fetch, self._port, method, path, body=body, headers=headers)


async def test_serve_gives_a_working_url_and_stops_cleanly(tmp_path: Path) -> None:
    devin = FakeDevin()
    task, running = await start(tmp_path / "home", provider_factory=devin.factory)
    assert running.url == f"http://127.0.0.1:{running.port}/?token={running.token}"
    browser = Browser(running)
    home = await browser.open(running.url)
    assert home.status == 200 and "Agentes" in home.text

    assert (await browser.post("/agents", "name=Ana&mode=ask")).status == 303
    assert (await browser.post("/agents/ana/messages", "prompt=oi")).status == 303
    await eventually(lambda: bool(devin.spawned and devin.last.prompts))
    # The agents reach the bridge where the server really listens.
    env = devin.last.mcp_servers[0].env
    assert env["SANTOBOT_BRIDGE_URL"] == f"http://127.0.0.1:{running.port}"

    await stop(task)
    assert devin.last.closed
    with pytest.raises(ConnectionError):
        await browser.get("/")


async def test_each_start_has_its_own_secrets_and_none_is_stored(tmp_path: Path) -> None:
    secrets: list[str] = []
    for _ in range(2):
        task, running = await start(tmp_path / "home", provider_factory=FakeDevin().factory)
        browser = Browser(running)
        await browser.open(running.url)
        secrets += [running.token, *browser.secrets]
        await stop(task)
    assert len(set(secrets)) == 6 and min(map(len, secrets)) >= 43
    for path in (tmp_path / "home").rglob("*"):
        if path.is_file():
            content = path.read_bytes()
            assert not [secret for secret in secrets if secret.encode() in content], path


async def test_the_secrets_are_redacted_from_the_audit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    keys = Keys("launch-9f8e7d6c5b", "session-9f8e7d6c5b", "csrf-9f8e7d6c5b")
    monkeypatch.setattr(server, "Keys", lambda: keys)

    async def leak(provider: FakeProvider, prompt: str) -> None:
        await provider.say(f"achei {keys.launch}, {keys.session} e {keys.csrf}")

    devin = FakeDevin()
    devin.script = leak
    task, running = await start(tmp_path / "home", provider_factory=devin.factory)
    browser = Browser(running)
    await browser.open(running.url)
    await browser.post("/agents", "name=Ana")
    await browser.post("/agents/ana/messages", "prompt=oi")
    async with asyncio.timeout(5):
        while "achei" not in (page := await browser.get("/agents/ana")).text:
            pass
    assert "achei [REDACTED], [REDACTED] e [REDACTED]" in page.text
    await stop(task)


def free_port() -> int:
    """One to choose in a test, given back at once. Never the default."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
    return port


def test_nobody_can_tell_the_default_port_beforehand() -> None:
    """A page served on a known address before us could leave a service worker waiting there."""
    assert inspect.signature(serve).parameters["port"].default == 0


async def test_port_zero_asks_the_system_for_a_random_one(tmp_path: Path) -> None:
    first, one = await start(tmp_path / "a", provider_factory=FakeDevin().factory, port=0)
    second, other = await start(tmp_path / "b", provider_factory=FakeDevin().factory, port=0)
    assert one.port != other.port and 0 not in (one.port, other.port)
    await stop(first)
    await stop(second)


async def test_everything_follows_the_chosen_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    forbidden: list[tuple[int, ...]] = []
    manager = core_module.BrowserManager

    def spy(**options: Any) -> Any:
        forbidden.append(tuple(options["forbidden_ports"]))
        return manager(**options)

    monkeypatch.setattr(core_module, "BrowserManager", spy)
    port = free_port()
    devin = FakeDevin()
    home = tmp_path / "home"
    task, running = await start(home, provider_factory=devin.factory, scripts=True, port=port)
    assert running.port == port
    assert running.url == f"http://127.0.0.1:{port}/?token={running.token}"
    assert forbidden == [(port,)]  # agents' browsers stay away from the panel
    assert credential_module.read(home).port == port
    browser = Browser(running)
    await browser.open(running.url)
    await browser.post("/agents", "name=Ana")
    await browser.post("/agents/ana/messages", "prompt=oi")
    await eventually(lambda: bool(devin.spawned and devin.last.prompts))
    assert devin.last.mcp_servers[0].env["SANTOBOT_BRIDGE_URL"] == f"http://127.0.0.1:{port}"
    for host, status in ((f"localhost:{port}", 200), (f"127.0.0.1:{port - 1}", 400)):
        reply = await asyncio.to_thread(
            fetch, port, "GET", "/", headers={**browser._headers, "Host": host}
        )
        assert reply.status == status, host
    await stop(task)


async def test_the_next_serve_gets_the_same_port_at_once(tmp_path: Path) -> None:
    port = free_port()
    task, running = await start(tmp_path / "home", provider_factory=FakeDevin().factory, port=port)
    assert running.port == port
    # Left open, so that the server is who closes: the port stays in TIME_WAIT for a while.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)

    def ask() -> None:
        connection.request("GET", "/")
        connection.getresponse().read()

    await asyncio.to_thread(ask)
    await stop(task)
    connection.close()
    task, running = await start(tmp_path / "home", provider_factory=FakeDevin().factory, port=port)
    assert running.port == port
    assert (await Browser(running).open(running.url)).status == 200
    await stop(task)


async def test_a_port_held_by_another_program_stops_the_start(tmp_path: Path) -> None:
    home = tmp_path / "home"
    with socket.create_server(("127.0.0.1", 0)) as other:
        port = other.getsockname()[1]
        with pytest.raises(PortUnavailable, match=rf"porta {port}\b.*--port"):
            task, _ = await start(home, provider_factory=FakeDevin().factory, port=port)
            await stop(task)  # it started elsewhere: end it, the assertion is what fails
    assert not home.exists()  # nothing of the data was touched


async def test_a_second_serve_leaves_the_first_one_alone(tmp_path: Path) -> None:
    home = tmp_path / "home"
    port = free_port()
    task, running = await start(home, provider_factory=FakeDevin().factory, scripts=True, port=port)
    kept = credential_module.read(home)
    with pytest.raises(PortUnavailable, match=str(port)):
        second, _ = await start(home, provider_factory=FakeDevin().factory, port=port)
        await stop(second)
    assert credential_module.read(home) == kept
    assert (await Browser(running).open(running.url)).status == 200
    await stop(task)


async def test_nobody_else_can_take_the_port_while_it_serves(tmp_path: Path) -> None:
    port = free_port()
    task, running = await start(tmp_path / "home", provider_factory=FakeDevin().factory, port=port)
    assert running.port == port
    with socket.socket() as intruder:
        # On Windows this is what would let a second program share the port.
        intruder.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        with pytest.raises(OSError):
            intruder.bind(("127.0.0.1", port))
    await stop(task)


async def test_a_webhook_keeps_its_address_across_a_restart(tmp_path: Path) -> None:
    home = tmp_path / "home"
    port = free_port()
    task, running = await start(home, provider_factory=FakeDevin().factory, port=port)
    assert running.port == port
    browser = Browser(running)
    await browser.open(running.url)
    await browser.post("/agents", "name=Ana")
    created = await browser.post(
        "/routines",
        "agent_id=ana&name=gancho&prompt=olhe&schedule_kind=webhook&runner=queue&timeout_s=60",
    )
    address = re.search(r"POST (http://127\.0\.0\.1:\d+/hooks/\d+)", created.text)
    token = re.search(r'id="hook-token">([\w-]{40,})<', created.text)
    assert address is not None and token is not None, created.text
    await stop(task)

    task, _ = await start(home, provider_factory=FakeDevin().factory, port=port)
    url = urlsplit(address[1])
    assert url.port == port
    reply = await asyncio.to_thread(
        fetch, port, "POST", url.path, body=b"oi", headers={"X-SantoBot-Hook-Token": token[1]}
    )
    assert reply.status == 202
    await stop(task)


async def test_open_uses_the_browser_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[str] = []
    monkeypatch.setattr("webbrowser.open", opened.append)
    for wanted in (False, True):
        task, running = await start(
            tmp_path / "home", provider_factory=FakeDevin().factory, open_browser=wanted
        )
        await stop(task)
    assert opened == [running.url]


async def test_a_failed_start_releases_everything(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    closed: list[Database] = []
    close = Database.close

    def spy(db: Database) -> None:
        closed.append(db)
        close(db)

    def fail(*args: object, **options: object) -> None:
        raise RuntimeError("no app")

    monkeypatch.setattr(Database, "close", spy)
    monkeypatch.setattr(server, "create_app", fail)
    with pytest.raises(RuntimeError, match="no app"):
        await serve(tmp_path / "home", port=0, provider_factory=FakeDevin().factory)
    assert len(closed) == 1


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize(
    ("name", "background"),
    [("SIGINT", False), ("SIGTERM", False), ("SIGHUP", False), ("SIGTERM", True)],
)
def test_the_real_command_ends_well_on_signals(tmp_path: Path, name: str, background: bool) -> None:
    home = tmp_path / "home"
    command = [sys.executable, "-m", "santobot", "serve", "--port", "0", "--home", str(home)]
    if background:  # what a script's `santobot serve &` starts with
        command = ["/bin/sh", "-c", "trap '' INT; exec \"$@\"", "sh", *command]
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONUNBUFFERED": ""},
    )
    try:
        assert process.stdout is not None
        line = process.stdout.readline()
        found = re.fullmatch(r"SantoBot em http://127\.0\.0\.1:(\d+)/\?token=([\w-]{43})\n", line)
        assert found is not None, line
        assert "Ctrl-C" in process.stdout.readline()
        assert fetch(int(found[1]), "GET", f"/?token={found[2]}").status == 303
        process.send_signal(getattr(signal, name))
        out, err = process.communicate(timeout=20)
    finally:
        process.kill()
        process.wait()
    assert (process.returncode, out, err) == (0, "", "")
    assert not (home / "santobot.db-wal").exists()  # the database was closed, not abandoned
    assert not (home / "cli.json").exists()  # nor the CLI credential


async def test_the_test_site_cannot_start_the_real_devin(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A routine with the print runner starts a program: here it must never be the user's."""
    started: list[str] = []

    async def refuse(program: str, *args: object, **options: object) -> None:
        started.append(program)
        raise FileNotFoundError(program)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", refuse)
    site.core.create_agent("Ana")
    routine = site.core.routines.create(
        "ana", name="r", prompt="p", schedule_kind="interval", schedule_expr="1h", runner="print"
    )
    site.core.scheduler._fire(routine)
    await eventually(lambda: bool(started))
    assert [shutil.which(program) for program in started] == [None]
