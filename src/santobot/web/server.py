"""Runs the app on a local port, from the first request to an orderly stop."""

from __future__ import annotations

import asyncio
import contextlib
import socket
import sys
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

# Fixed, so that a webhook keeps its address across restarts. In a range that IANA lists as
# unassigned (28590-28999), below the ports any system hands out by itself (32768 and up).
DEFAULT_PORT = 28657


class PortUnavailable(Exception):
    """The port to serve on could not be had."""


def _listen(port: int) -> socket.socket:
    """Listen on 127.0.0.1:``port`` (0: any free one) or raise: never on another port instead."""
    sock = socket.socket()
    try:
        if sys.platform == "win32":
            # There, SO_REUSEADDR lets a second program share the port; this forbids it.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        else:
            # Skips the wait after an earlier serve: a listener on 127.0.0.1 still keeps the port.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        sock.listen()  # now, not after the Core starts: two starts cannot both get this far
    except OSError as exc:
        sock.close()
        raise PortUnavailable(
            f"Não foi possível usar a porta {port}: outro SantoBot aberto ou outro programa pode "
            f"estar com ela ({exc.strerror}). Feche-o ou escolha outra com `--port <n>`."
        ) from exc
    return sock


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
    port: int = DEFAULT_PORT,
    open_browser: bool = False,
    scripts: bool = False,
    provider_factory: ProviderFactory | None = None,
    ready: Callable[[Running], None] | None = None,
) -> None:
    """Serve until cancelled. ``ready`` is called once the server is listening."""
    # The port has to be had before the Core is built: agents call back to it, and a start that
    # cannot serve must not touch the data of the one that does.
    with _listen(port) as sock:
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
