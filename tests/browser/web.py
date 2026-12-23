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
            page = web.pages.get(self.path, "")
            if isinstance(page, str):
                page = (200, {"Content-Type": "text/html"}, web.filled(page).encode())
            status, headers, body = page
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, web.filled(value))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    web.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield web
    finally:
        server.shutdown()
        server.server_close()
