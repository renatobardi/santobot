"""A local site for the tests that drive the installed browser, one page per entry."""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

REAL = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.environ.get("SANTOBOT_BROWSER_TESTS") != "1",
        reason="set SANTOBOT_BROWSER_TESTS=1 to drive the installed browser",
    ),
]


@dataclass
class Web:
    """One server reached under two names: 127.0.0.1 is approved, localhost is not."""

    port: int = 0
    # path -> an HTML page, or a status, headers and body; "{ok}" and "{other}" are the origins
    pages: dict[str, str | tuple[int, dict[str, str], bytes]] = field(default_factory=dict)
    hits: list[str] = field(default_factory=list)  # "<Host header><path>"
    stalled: set[str] = field(default_factory=set)  # paths whose body never ends
    # path -> how many more pieces of 64 KiB follow its body, one every so many seconds
    dripped: dict[str, tuple[int, float]] = field(default_factory=dict)
    released: threading.Event = field(default_factory=threading.Event)
    slow: set[str] = field(default_factory=set)  # paths not answered until ``released``

    def ok(self, path: str = "/") -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def other(self, path: str = "/") -> str:
        return f"http://localhost:{self.port}{path}"

    def filled(self, text: str) -> str:
        return text.replace("{ok}", self.ok("")).replace("{other}", self.other(""))


def serve() -> Iterator[Web]:
    web = Web()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            web.hits.append(f"{self.headers['Host']}{self.path}")
            if self.path in web.slow:
                web.released.wait(60)
            page = web.pages.get(self.path, "")
            if isinstance(page, str):
                page = (200, {"Content-Type": "text/html"}, web.filled(page).encode())
            status, headers, body = page
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, web.filled(value))
            if self.path in web.stalled:
                self.send_header("Content-Length", str(len(body) + 1000))
            pieces, apart = web.dripped.get(self.path, (0, 0.0))
            if pieces:
                self.send_header("Content-Length", str(len(body) + pieces * 65536))
            self.end_headers()
            self.wfile.write(body)
            for _ in range(pieces):
                if web.released.wait(apart):
                    return
                self.wfile.write(b"x" * 65536)
            if self.path in web.stalled:
                self.wfile.flush()
                web.released.wait(60)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    web.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield web
    finally:
        web.released.set()
        server.shutdown()
        server.server_close()


def attachment(
    body: bytes = b"hello", name: str = "report.txt"
) -> tuple[int, dict[str, str], bytes]:
    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Disposition": f'attachment; filename="{name}"',
    }
    return 200, headers, body


def redirect(to: str) -> tuple[int, dict[str, str], bytes]:
    return 302, {"Location": to}, b""
