"""Headless run against the installed Chrome/Edge; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import os
import re
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from santobot.browser.channels import detect_channel
from santobot.browser.driver import BrowserError, BrowserSession, NavigationBlocked, url_host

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
            pages["/form"] = (
                "<title>Form</title><h1>Sign up</h1><form id=f onsubmit='return false'>"
                "<label>Name <input id=name required></label>"
                "<label>Secret <input type=password value=hunter2></label>"
                "<label><input type=checkbox checked> News</label>"
                "<button disabled>Off</button>"
                "<button type=button onclick=\"out.textContent='sent '+name_.value\">Send</button>"
                "</form><div style=height:3000px></div>"
                "<div contenteditable role=textbox aria-label=Notes>old</div>"
                "<div id=host></div><p id=out></p>"
                "<script>const name_=document.getElementById('name');"
                "host.attachShadow({mode:'open'}).innerHTML="
                "'<button onclick=\"this.textContent=1+1\">Shadow</button>'</script>"
            )
            pages["/frames"] = (
                "<title>Frames</title><iframe src='/inner'></iframe>"
                f"<iframe src='{state.other('/inner?away')}'></iframe>"
                "<iframe src='/private'></iframe><iframe sandbox src='/private?box'></iframe>"
                "<iframe srcdoc='<button>Inline</button>'></iframe>"
            )
            pages["/inner"] = pages["/inner?away"] = (
                "<input aria-label=Inner oninput='echo.textContent=this.value'><p id=echo></p>"
                "<button onclick=\"this.textContent='pressed'\">Press</button>"
            )
            pages["/private"] = pages["/private?box"] = "<button>TOPSECRET</button>"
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


# --- accessibility snapshot and references ----------------------------------------------


def _ref(tree: str, role: str, name: str) -> str:
    found = re.search(rf'- {role} "{name}" \[(e\d+)\]', tree)
    assert found, tree
    return found[1]


async def test_snapshot_of_a_form(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/form"))
    page = await session.accessibility_tree()
    assert (page.url, page.title) == (site.ok("/form"), "Form")
    tree = page.text
    assert '- heading "Sign up" (level=1)' in tree
    assert re.search(r'- textbox "Name" \[e\d+\] \(.*required', tree)
    assert re.search(r'- checkbox "News" \[e\d+\] \(.*checked=true', tree)
    assert re.search(r'- button "Off" \[e\d+\] \(.*disabled', tree)
    assert "hunter2" not in tree


async def test_snapshot_part_of_the_page_and_truncation(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    part = (await session.accessibility_tree("#f")).text
    assert '"Send"' in part and "Sign up" not in part and "Notes" not in part
    with pytest.raises(BrowserError, match="no element matches"):
        await session.accessibility_tree("#nope")

    assert session._page is not None
    await session._page.evaluate("document.body.innerHTML = '<button>item</button>'.repeat(3000)")
    text = (await session.accessibility_tree()).text
    assert len(text) < 20_200
    assert text.splitlines()[-1].startswith("…[truncated")


async def test_frames_outside_the_scope_leak_nothing(site: Site, session: BrowserSession) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    tree = (await session.accessibility_tree()).text
    assert "TOPSECRET" not in tree
    assert tree.count("- iframe [out of scope]") == 3  # other host, denied URL, sandboxed
    assert tree.count('"Press"') == 1  # only the in-scope /inner
    assert '- button "Inline"' in tree


async def test_cross_site_frame_inside_the_scope_is_included(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: "/private" not in url
    await session.goto(site.ok("/frames"))
    assert (await session.accessibility_tree()).text.count('"Press"') == 2
