"""Headless run against the installed Chrome/Edge; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import os
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from santobot.browser.channels import detect_channel
from santobot.browser.driver import BrowserSession, NavigationBlocked, url_host

pytestmark = [
    pytest.mark.browser,
    pytest.mark.skipif(
        os.environ.get("SANTOBOT_BROWSER_TESTS") != "1",
        reason="set SANTOBOT_BROWSER_TESTS=1 to drive the installed browser",
    ),
]


@dataclass
class Site:
    """One server reached under two names: 127.0.0.1 is approved, localhost is not."""

    port: int = 0
    hits: list[str] = field(default_factory=list)  # "<Host header><path>"

    def ok(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def other(self, path: str) -> str:
        return f"http://localhost:{self.port}{path}"

    def off_scope_hits(self) -> list[str]:
        return [hit for hit in self.hits if hit.startswith("localhost")]


@pytest.fixture
def site() -> Iterator[Site]:
    state = Site()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            state.hits.append(f"{self.headers['Host']}{self.path}")
            redirects = {
                "/redirect": state.other("/landing"),
                "/chain": state.ok("/redirect"),
                "/moved": state.ok("/"),
            }
            if self.path in redirects:
                self.send_response(302)
                self.send_header("Location", redirects[self.path])
                self.end_headers()
                return
            pages = {
                "/": f"<title>Home</title><h1>Hello   SantoBot</h1>"
                f"<a id=out href='{state.other('/landing')}'>out</a>"
                f"<a id=blank target=_blank href='{state.ok('/popup')}'>new</a>"
                f"<button id=pop onclick=\"window.open('{state.other('/popup')}')\">p</button>"
                "<input id=q oninput='echo.textContent=this.value'><p id=echo></p>",
                "/meta": f"<meta http-equiv=refresh content='0;url={state.other('/landing')}'>meta",
            }
            body = pages.get(self.path, "<title>Other</title>other page").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.port = server.server_port
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
async def session(tmp_path: Path) -> AsyncIterator[BrowserSession]:
    channel = detect_channel()
    if channel is None:
        pytest.skip("no Chrome or Edge installed")
    browser = BrowserSession(
        tmp_path / "browser-profile",
        channel=channel,
        headless=True,  # never open a visible window
        is_allowed=lambda url: url_host(url) == "127.0.0.1",
    )
    yield browser
    await browser.close()


async def test_open_extracts_text_into_its_own_profile(
    site: Site, session: BrowserSession, tmp_path: Path
) -> None:
    page = await session.goto(site.ok("/moved"))  # an in-scope redirect is followed
    assert (page.url, page.title) == (site.ok("/"), "Home")
    assert "Hello SantoBot" in page.text
    assert (await session.snapshot("h1")).text == "Hello SantoBot"
    await session.type("#q", "typed text")
    assert (await session.snapshot("#echo")).text == "typed text"
    assert any((tmp_path / "browser-profile").iterdir())


@pytest.mark.parametrize("path", ["/redirect", "/chain", "/meta"])
async def test_leaving_scope_is_aborted_before_the_request(
    site: Site, session: BrowserSession, path: str
) -> None:
    with pytest.raises(NavigationBlocked) as blocked:
        await session.goto(site.ok(path))
    assert blocked.value.url == site.other("/landing")
    assert site.off_scope_hits() == []
    assert (await session.goto(site.ok("/"))).title == "Home"


async def test_direct_and_clicked_off_scope_navigation_is_aborted(
    site: Site, session: BrowserSession
) -> None:
    with pytest.raises(NavigationBlocked):
        await session.goto(site.other("/landing"))
    await session.goto(site.ok("/"))
    with pytest.raises(NavigationBlocked) as blocked:
        await session.click("#out")
    assert blocked.value.url == site.other("/landing")
    assert site.off_scope_hits() == []


@pytest.mark.parametrize("selector", ["#pop", "#blank"])
async def test_popups_load_nothing_and_are_closed(
    site: Site, session: BrowserSession, selector: str
) -> None:
    await session.goto(site.ok("/"))
    page = await session.click(selector)
    assert page.url == site.ok("/")
    assert not [hit for hit in site.hits if "/popup" in hit]
    assert session._browser is not None
    assert len(session._browser.context.pages) == 1
