"""The real app on a real port, over the scripted provider, and a tiny HTTP client."""

from __future__ import annotations

import asyncio
import contextlib
import http.client
import socket
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from email.message import Message
from pathlib import Path
from urllib.parse import urlencode

from fastapi import FastAPI

from fakes.fake_provider import FakeDevin
from santobot.core import Core, build_core
from santobot.runtime import ProviderFactory
from santobot.web.app import create_app
from santobot.web.auth import Keys
from santobot.web.server import WebServer

LAUNCH = "launch-token-for-tests-0123456789"
SESSION = "session-secret-for-tests-0123456789"
CSRF = "csrf-token-for-tests-0123456789"
CLI = "cli-token-for-tests-0123456789"
COOKIE = "santobot_session"
Form = Mapping[str, str | int | list[str] | list[int]]


@dataclass(frozen=True)
class Reply:
    status: int
    headers: Message
    text: str
    content: bytes = b""


def fetch(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: Mapping[str, str] | None = None,
) -> Reply:
    """One request; redirects are returned, never followed."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    with contextlib.closing(connection):
        connection.request(method, path, body=body, headers=dict(headers or {}))
        response = connection.getresponse()
        content = response.read()
        text = content.decode(errors="replace")
        return Reply(response.status, response.headers, text, content)


@dataclass
class Site:
    app: FastAPI
    core: Core
    devin: FakeDevin
    port: int
    origin: str = field(init=False)

    def __post_init__(self) -> None:
        self.origin = f"http://127.0.0.1:{self.port}"

    async def raw(
        self,
        method: str,
        path: str,
        headers: Mapping[str, str] | None = None,
        body: bytes | None = None,
    ) -> Reply:
        return await asyncio.to_thread(
            fetch, self.port, method, path, body=body, headers=headers or {}
        )

    @property
    def session(self) -> dict[str, str]:
        """The cookie alone: browsers also send it to every other port of this machine."""
        return {"Cookie": f"{COOKIE}={SESSION}"}

    @property
    def reader(self) -> dict[str, str]:
        """What a read made by one of our own pages carries."""
        return self.session | {"X-CSRF-Token": CSRF}

    @property
    def ours(self) -> dict[str, str]:
        """What a request made by one of our own pages carries."""
        return self.reader | {"Origin": self.origin}

    async def get(self, path: str, *, hx: bool = False) -> Reply:
        return await self.raw("GET", path, self.reader | ({"HX-Request": "true"} if hx else {}))

    async def post(self, path: str, form: Form | None = None, *, hx: bool = False) -> Reply:
        headers = self.ours | {"Content-Type": "application/x-www-form-urlencoded"}
        if hx:
            headers["HX-Request"] = "true"
        return await self.raw("POST", path, headers, urlencode(form or {}, doseq=True).encode())


@contextlib.asynccontextmanager
async def running_site(
    home: Path,
    env: Mapping[str, str] | None = None,
    *,
    scripts: bool = True,
    factory: ProviderFactory | None = None,  # instead of the in-process scripted Devin
) -> AsyncIterator[Site]:
    devin = FakeDevin()
    sock = socket.create_server(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    core = build_core(
        home,
        bridge_url=f"http://127.0.0.1:{port}",
        provider_factory=factory or devin.factory,
        command=("devin-is-not-installed-in-tests",),  # what a print routine would start
        env=env or {},
    )
    await core.start()
    app = create_app(core, keys=Keys(LAUNCH, SESSION, CSRF, CLI), port=port, scripts=scripts)
    started = asyncio.Event()
    server = WebServer(app, on_started=started.set)
    serving = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        await started.wait()
        yield Site(app, core, devin, port)
    finally:
        server.should_exit = True
        await serving
        await core.stop()


async def eventually(condition: Callable[[], bool]) -> None:
    """Let the loop run until ``condition`` holds."""
    async with asyncio.timeout(5):
        while not condition():  # noqa: ASYNC110 - any state, not just an event
            await asyncio.sleep(0.005)
