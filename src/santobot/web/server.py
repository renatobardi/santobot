"""Runs the app on a random local port, from the first request to an orderly stop."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import webbrowser
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from santobot import credential
from santobot.core import build_core
from santobot.runtime import ProviderFactory
from santobot.web.app import create_app
from santobot.web.auth import Keys


class WebServer(uvicorn.Server):
    """uvicorn, minus its signal handling, plus an orderly end for the endless responses."""

    def __init__(self, app: FastAPI, *, on_started: Callable[[], None]) -> None:
        super().__init__(
            uvicorn.Config(
                app,
                http="h11",
                ws="none",
                lifespan="off",
                proxy_headers=False,
                server_header=False,
                log_level="warning",
                access_log=False,  # the first URL carries the token
                timeout_graceful_shutdown=3,
            )
        )
        self._closing = app.state.closing
        self._on_started = on_started

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        # uvicorn would re-raise SIGTERM before the Core is stopped; asyncio.run already
        # turns Ctrl-C into a cancellation, which `serve` handles.
        yield

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        self._on_started()

    async def shutdown(self, sockets: list[socket.socket] | None = None) -> None:
        self._closing.set()  # event streams and pending bridge calls end by themselves
        await super().shutdown(sockets)


@dataclass(frozen=True)
class Running:
    url: str  # opens the UI, once
    token: str
    port: int
    scripts: bool = False


async def serve(
    home: Path,
    *,
    command: Sequence[str] = ("devin",),
    open_browser: bool = False,
    scripts: bool = False,
    provider_factory: ProviderFactory | None = None,
    ready: Callable[[Running], None] | None = None,
) -> None:
    """Serve until cancelled. ``ready`` is called once the server is listening."""
    with socket.socket() as sock:
        # The port has to be known before the Core is built: agents call back to it.
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        core = build_core(
            home,
            bridge_url=f"http://127.0.0.1:{port}",
            command=command,
            provider_factory=provider_factory,
        )
        try:
            credential.discard(home)  # a crash leaves it, and this run may not write another
            keys = Keys()
            for secret in (keys.launch, keys.session, keys.csrf, keys.cli):
                core.audit.add_secret(secret)
            url = f"http://127.0.0.1:{port}/?token={keys.launch}"
            running = Running(url, keys.launch, port, scripts)

            def started() -> None:
                if scripts:
                    credential.write(home, url=f"http://127.0.0.1:{port}", token=keys.cli)
                if ready is not None:
                    ready(running)
                if open_browser:
                    webbrowser.open(running.url)

            server = WebServer(
                create_app(core, keys=keys, port=port, scripts=scripts), on_started=started
            )
            await core.start()
            serving = asyncio.create_task(server.serve(sockets=[sock]))
            try:
                await asyncio.shield(serving)
            except asyncio.CancelledError:
                server.should_exit = True
                await serving
                raise
            finally:
                credential.remove(home, keys.cli)
        finally:
            await core.stop()
