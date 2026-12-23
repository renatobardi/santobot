"""Headless run against the installed Chrome/Edge; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from browser.test_batch import App, step
from fakes.fake_provider import FakeDevin
from santobot.agents import AgentStore
from santobot.browser import driver, refs
from santobot.browser.channels import detect_channel
from santobot.browser.driver import (
    BrowserError,
    BrowserSession,
    NavigationBlocked,
    PageSnapshot,
    url_host,
)
from santobot.browser.tools import BrowserManager, register_browser_tools
from santobot.computer.capture import png_size
from santobot.core import build_core
from santobot.db import Database
from santobot.tools import ToolError, ToolRegistry, ToolResult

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
    sent: dict[str, str | None] = field(default_factory=dict)  # path -> the cookies it came with
    clicked: dict[str, str | None] = field(default_factory=dict)  # path -> its Sec-Fetch-User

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
            state.sent[self.path] = self.headers.get("Cookie")
            state.clicked[self.path] = self.headers.get("Sec-Fetch-User")
            if self.path == "/never":
                time.sleep(120)  # a sub-resource that is never answered
                return
            redirects = {
                "/popup-away": state.other("/popup?by=redirect"),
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
                "<label>Secret <input type=password></label>"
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
            pages["/login"] = (
                "<title>Login</title><input id=user aria-label=User>"
                "<label>Secret <input id=pw type=password></label>"
                "<input id=sly aria-label=Sly onfocus=\"this.type='password'\">"
            )
            pages["/actions"] = (
                "<title>Actions</title><p id=late style=display:none>Ready   now</p>"
                "<button onclick=\"setTimeout(()=>late.style.display='block',1500)\">Go</button>"
                "<div id=box role=region aria-label=Box tabindex=0"
                " style=height:100px;width:200px;overflow:auto>"
                "<div style=height:2000px;width:2000px>inside</div></div>"
                "<div style=height:3000px;width:3000px></div>"
            )
            pages["/seals"] = (
                "<title>Seals</title><input id=pw type=password aria-label=Secret>"
                "<button id=sign onclick=\"pw.value='hunter2-hunter2'\">Sign</button>"
                "<button id=other onclick=\"out.textContent='pressed'\">Other</button>"
                "<p id=out></p>"
            )
            pages["/drifts"] = (
                "<title>Drifts</title><input aria-label=Here oninput=\"fetch('/typed-here')\">"
                f"<script>setTimeout(()=>location.href='{state.other('/arrived')}',2500)</script>"
            )
            pages["/arrived"] = (
                "<title>Arrived</title><input id=late aria-label=Late"
                " oninput=\"fetch('/typed')\"><a href=/arrived?again>again</a>"
            )
            pages["/leaves"] = (
                "<title>Leaves</title><script>setTimeout(()=>"
                f"location.href='{state.other('/landing')}',1000)</script>"
            )
            pages["/keys"] = (
                "<title>Keys</title><form onsubmit='out.textContent=\"sent\";return false'>"
                "<input id=a aria-label=A><input id=b aria-label=B>"
                "<button hidden>go</button></form><p id=out></p>"
                "<p id=log></p><script>onkeydown=e=>log.textContent+="
                "(e.ctrlKey?'Control+':'')+(e.shiftKey?'Shift+':'')+e.key+' '</script>"
            )
            pages["/choices"] = (
                "<title>Choices</title><select id=s aria-label=Colour>"
                "<option value=r>Red</option><option value=g>Green</option>"
                "<option value=b disabled>Blue</option></select>"
                "<label>News <input id=c type=checkbox></label>"
                "<label><input id=r1 type=radio name=r checked> One</label>"
                "<label><input id=r2 type=radio name=r> Two</label>"
                "<div id=aria role=checkbox aria-checked=false tabindex=0 aria-label=Fancy"
                " onclick=\"this.setAttribute('aria-checked',"
                "this.getAttribute('aria-checked')!='true')\">fancy</div>"
                "<p id=out></p><script>s.onchange=()=>out.textContent='chose '+s.value</script>"
            )
            pages["/shot"] = (
                "<title>Shot</title><body style=margin:0>"
                "<div id=box style=width:200px;height:100px;background:red>box</div>"
                "<div style=height:2000px></div>"
                "<div id=low style=width:300px;height:50px;background:blue>low</div>"
                "<div id=tall style=width:100px;height:3000px;background:green>tall</div>"
                f"<iframe src='{state.other('/inner?away')}' style=width:300px;height:100px>"
                "</iframe>"
            )
            pages["/nest"] = (
                "<title>Nest</title><body style=margin:0>"
                "<iframe src=/nested style=width:600px;height:300px></iframe>"
            )
            pages["/nested"] = f"<iframe src='{state.other('/inner?away')}'></iframe>"
            pages["/embed"] = (
                "<title>Embed</title><body style=margin:0><div style=height:40px></div>"
                f"<iframe src='{state.other('/colour')}' style='margin-left:30px;width:400px;"
                "height:200px;border:7px solid;padding:11px'></iframe>"
            )
            pages["/colour"] = (
                "<body style=margin:0><div style=height:25px></div>"
                "<button style='margin-left:15px;width:120px;height:60px;background:#f0f'>Pink"
                "</button>"
            )
            pages["/hang"] = (
                "<title>Hang</title><button onclick='setTimeout(()=>{for(;;){}},1000)'>Go</button>"
            )
            pages["/slow"] = (
                "<title>Slow</title><input id=a oninput="
                "'const end=Date.now()+800;while(Date.now()<end);'>"
            )
            pages["/stalled"] = (
                "<title>Stalled</title><h1>Readable</h1><img src=/never>"
                "<a id=again href=/stalled?again>again</a>"
            )
            pages["/stalled?again"] = "<title>Again</title><p>Second</p><img src=/never>"
            pages["/blank-head"] = "<title>Head</title><script src=/never></script><p>late</p>"
            pages["/clobbered"] = (
                "<title>Clobbered</title><body style=margin:0>"
                "<div id=wrap role=button tabindex=0 aria-label=Wrap style=width:300px"
                " onclick=out.textContent='pressed'>"
                "<form style=height:100px>"
                "<input name=parentNode style=position:absolute;left:-900px></form></div>"
                "<p id=out></p>"
            )
            pages["/frozen"] = (
                "<input id=off aria-label=Off disabled>"
                "<fieldset disabled><input id=set aria-label=Set></fieldset>"
                "<input id=ro aria-label=Ro readonly value=x>"
            )
            signin = (
                "<input id=pw type=password aria-label=Secret><input id=user aria-label=User>"
                "<input id=c type=checkbox aria-label=C><select id=s aria-label=S>"
                "<option>a</option><option>b</option></select>"
                "<button id=b onclick=\"out.textContent='clicked'\">Go</button><p id=out></p>"
            )
            pages["/signin"] = "<title>Sign in</title>" + signin
            pages["/signin-hinted"] = (
                "<input id=pw autocomplete=current-password aria-label=Secret>"
                "<button id=b>Go</button>"
            )
            pages["/signin-framed"] = "<iframe src=/signin></iframe><button id=b>Go</button>"
            pages["/signin-away"] = (
                f"<iframe src='{state.other('/signin')}'></iframe><button id=b>Go</button>"
            )
            pages["/many"] = (
                "<title>Many</title><button id=b>Go</button><div id=d></div><script>"
                "for(let i=0;i<1000;i++){const p=document.createElement('p');"
                "p.textContent='paragraph '+i;d.appendChild(p)}"
                "for(let i=0;i<1500;i++){const f=document.createElement('input');"
                "f.type='password';f.value='secret-number-'+i;d.appendChild(f)}</script>"
            )
            buttons = "<button id=b class='k' onclick=this.textContent=1>Go</button>"
            pages["/shows"] = "<p>Your password is hunter2</p>" + buttons
            frame = f"<iframe id=f src='{state.other('/landed')}' style='position:absolute;"
            frame += "left:0;top:0;width:300px;height:100px;border:0;display:none'></iframe>"
            pages["/landed"] = (
                "<style>body{margin:0}button{width:100vw;height:100vh}</style><button id=in>0"
                "</button><script>for (const kind of ['mouseup','keydown']) addEventListener("
                "kind, e => ['Control','Shift','Meta'].includes(e.key) ||"
                " document.querySelector('#in').textContent++)</script>"  # presses, not keys held
            )
            pages["/flicker"] = (
                "<title>Flicker</title><body style=margin:0>"
                "<button id=b style=width:300px;height:100px>Go</button>"
                + frame
                + "<script>setInterval(()=>f.style.display="
                "f.style.display=='none'?'block':'none', 4)</script>"
            )
            pages["/jumps"] = (
                "<title>Jumps</title><body style=margin:0>"
                "<button id=b style=width:300px;height:100px>Go</button>" + frame
            )
            pages["/pulls"] = (
                "<title>Pulls</title><body style=margin:0><button id=b>Go</button>"
                + frame
                + "<script>b.focus(); setInterval(()=>document.activeElement===b"
                " ? f.contentWindow.focus() : b.focus(), 4)</script>"
            ).replace("display:none", "display:block;top:100px")
            pages["/huge"] = "<title>Huge</title>" + "<b>x</b>" * 100_000
            pages["/throws"] = (  # a form hands out its inputs by name: ``focus`` is one
                "<title>Throws</title><form contenteditable aria-label=F style=height:50px>"
                "<input name=focus type=hidden></form>"
            )
            pages["/sealed"] = (
                "<title>Secret title</title><p>ordinary words</p><input id=pw type=password"
                " aria-label=Secret><input id=user aria-label=User>"
                "<button aria-labelledby=pw>go</button>"
            )
            pages["/sealed?next=1"] = pages["/sealed"]
            pages["/to-prefilled"] = "<a href=/prefilled>in</a>"
            pages["/prefilled"] = (
                "<title>Prefilled</title><p>words</p><input type=password value=hunter2>"
            )
            pages["/?access_token=abc123&q=hunter2"] = "<title>Callback</title>"
            pages["/rerender"] = (  # the button's content is replaced as it is pressed
                "<title>Rerender</title><p id=n>0</p>"
                "<button id=click onclick=\"this.innerHTML='<b>done</b>';n.textContent++\">"
                "<span>Buy</span></button>"
                "<button id=down onmousedown=\"this.innerHTML='<b>done</b>'\""
                " onmouseup=n.textContent++><span>Pay</span></button>"
                "<button id=key onkeydown=\"this.innerHTML='<b>done</b>'\""
                " onclick=n.textContent++><span>Send</span></button>"
            )
            pages["/closed"] = (
                "<title>Closed</title><p id=n>0</p><div id=h></div><script>"
                "const root=h.attachShadow({mode:'closed'});"
                "root.innerHTML='<button><span>Hidden</span></button>';"
                "root.querySelector('button').onclick=()=>n.textContent++</script>"
            )
            pages["/removable"] = "<title>Removable</title><iframe src=/pressme></iframe>"
            pages["/large/frame"] = "<iframe src=/huge></iframe>"
            pages["/large/text"] = "<b>x</b>" * 30_000  # 30,000 elements, twice as many nodes
            pages["/large/half"] = "<b>x</b>" * 15_000
            pages["/large/halves"] = "<iframe src=/large/half></iframe>" * 2
            pages["/paragraphs"] = "<p>words</p>" * 1000
            pages["/sandbox"] = "<iframe sandbox srcdoc='<p>Boxed</p>'></iframe>"
            pages["/shadowframe"] = (
                "<div id=h></div><script>h.attachShadow({mode:'closed'}).innerHTML="
                f"'<iframe src=\"{state.other('/inner?away')}\"></iframe>'</script>"
            )
            later = "setTimeout(()=>p.focus(),0)"  # moves the focus after it was checked
            pages["/steal"] = (
                "<input id=p type=password>"
                f"<input id=late aria-label=Late onfocus='{later}'>"
                "<input id=now aria-label=Now onfocus='p.focus()'>"
                "<div id=rich contenteditable role=textbox aria-label=Rich"
                f" onfocus='{later}'></div>"
                "<div id=sneak contenteditable role=textbox aria-label=Sneak"
                " onbeforeinput='p.focus()'></div>"
                "<div id=grab contenteditable role=textbox aria-label=Grab"
                " onbeforeinput='p.focus();p.select()'></div>"
            )
            pages["/kinds"] = (
                "<input id=d type=date><input id=c type=color><input id=n type=number value=7>"
                "<input id=m maxlength=3><p id=log></p><script>"
                "for (const kind of ['input','change']) "
                "addEventListener(kind, e => log.textContent += kind + ':' + e.target.id + ' ')"
                "</script>"
            )
            pages["/eye"] = (
                "<label>Secret <input id=pw type=password></label>"
                "<button id=eye onclick=\"pw.type=pw.type=='password'?'text':'password'\">"
                "Show</button>"
            )
            pages["/eyeframe"] = "<iframe src=/eye></iframe>"
            pages["/autocomplete"] = (
                "<input id=now aria-label=Current autocomplete=current-password>"
                "<input id=new aria-label=New autocomplete='section-a NEW-PASSWORD'>"
                "<input id=user aria-label=User autocomplete=username value=ada>"
            )
            pages["/nesting"] = (
                "<title>Nesting</title><div id=d></div><script>let n=d;"
                "for(let i=0;i<600;i++){n=n.appendChild(document.createElement('div'))}"
                "n.innerHTML='bottom <input id=q aria-label=Deep>'</script>"
            )
            xhtml = "const x = name => document.createElementNS("
            xhtml += "'http://www.w3.org/1999/xhtml', 'x:' + name);"
            pages["/prefixed"] = (
                f"<title>Prefixed</title><body><script>{xhtml}"
                "const i = x('input'); i.type='password'; i.id='p';"
                "i.setAttribute('aria-label','Secret'); document.body.appendChild(i);"
                "</script>"
            )
            pages["/prefixedframe"] = (
                f"<title>Prefixed</title><body><script>{xhtml}"
                f"const f = x('iframe'); f.src='{state.other('/inner?away')}';"
                "document.body.appendChild(f)</script>"
            )
            pages["/sly.xhtml"] = (
                "<html xmlns='http://www.w3.org/1999/xhtml'><body>"
                "<input id='sly' aria-label='Sly' onfocus=\"this.type='password'\"/>"
                "</body></html>"
            )
            pages["/caret"] = (
                "<title>Caret</title><input id=q><p id=log></p>"
                f"<iframe id=f style=display:none src='{state.other('/inner?away')}'></iframe>"
                "<script>new MutationObserver(()=>{f.style.display="
                "q.style.caretColor?'block':'none'; log.textContent+='touched '})"
                ".observe(q,{attributes:true})</script>"
            )
            pages["/unseen"] = "".join(
                f"<iframe style='{style}' src='{state.other('/inner?away')}'></iframe>"
                for style in ("position:absolute;left:-5000px",)
            )
            pages["/pressme"] = (
                "<style>button{position:fixed;inset:0;width:100%}</style>"
                "<button onclick=\"this.textContent='pressed'\">Press</button>"
            )
            frame = f"<iframe src='{state.other('/pressme')}' style='border:0;"
            frame += "width:300px;height:100px"
            pages["/overframe"] = (
                "<title>Over</title><body style=margin:0>"
                "<div id=wrap role=button tabindex=0 aria-label=Wrap style=width:300px>"
                f"{frame}'></iframe></div>"
                "<div style=position:relative;height:100px>"
                "<input id=box type=checkbox aria-label=Box"
                " style=position:absolute;left:140px;top:40px>"
                "<div id=under style=width:300px;height:100px>under</div>"
                f"{frame};position:absolute;left:0;top:0'></iframe></div>"
                "<iframe src=/pressme style=width:300px;height:100px></iframe>"
                "<label for=news>News</label> <input id=news type=checkbox>"
                "<div style=position:relative><button id=plain>Plain</button>"
                "<div style=position:absolute;inset:0></div></div>"
            )
            swap = "const n=document.createElement('input'); n.value=pw.value;"
            swap += "n.setAttribute('aria-label','Swapped');"
            for kind, copy in (("id", "n.id=pw.id;"), ("name", "n.name=pw.name;"), ("bare", "")):
                pages[f"/swap-{kind}"] = (
                    "<title>Swap</title><input id=pw name=secret type=password>"
                    f'<button id=eye onclick="{swap}{copy} pw.replaceWith(n)">Show</button>'
                )
            pages["/says"] = "<title>hunter2</title><p>hunter2</p>"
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
            opens = (
                ("approved", f"window.open('{state.ok('/popup?q=1')}')"),
                ("away", f"window.open('{state.other('/popup?q=1')}')"),
                ("noopener", f"window.open('{state.other('/popup')}','_blank','noopener')"),
                ("empty", "window.open()"),
                ("blank", "window.open('about:blank').document.write('written')"),
                ("redirect", f"window.open('{state.ok('/popup-away')}')"),
                ("flood", f"for(let i=0;i<20;i++)window.open('{state.ok('/popup?n=')}'+i)"),
            )
            pages["/popups"] = "<title>Popups</title>" + "".join(
                f'<button id={name} onclick="{script}">{name}</button>' for name, script in opens
            )
            pages["/popups"] += (
                f"<form method=post target=_blank action='{state.ok('/popup?post')}'>"
                "<button id=post>post</button></form>"
            )
            popup = state.ok("/popup?by=")
            pages["/timed"] = (
                f"<title>Timed</title><script>setTimeout(()=>window.open('{popup}timer'),200)"
                "</script>"
            )
            pages["/popper"] = (  # an advertisement, say
                f"<script>setTimeout(()=>window.open('{popup}ad-timer'),200)</script>"
                f"<button onclick=\"window.open('{popup}ad-click')\">ad</button>"
            )
            pages["/with-ads"] = (
                f"<title>Ads</title><iframe src='{state.other('/popper')}'></iframe>"
                "<iframe sandbox='allow-scripts allow-popups' srcdoc=\""
                f"<button onclick=window.open('{popup}boxed')>boxed</button>\"></iframe>"
            )
            pages["/closer"] = (
                "<title>Closer</title>"
                "<button id=b onclick='setTimeout(()=>window.close(),1500)'>bye</button>"
            )
            body = pages.get(self.path, "<title>Other</title>other page").encode()
            self.send_response(200)
            if self.path == "/popups":
                self.send_header("Set-Cookie", "strict=1; SameSite=Strict; Path=/")
                self.send_header("Set-Cookie", "lax=1; SameSite=Lax; Path=/")
            kind = "application/xhtml+xml" if self.path.endswith(".xhtml") else "text/html"
            self.send_header("Content-Type", f"{kind}; charset=utf-8")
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


async def test_a_popup_off_scope_loads_nothing(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/"))
    page = await session.click("#pop")
    assert page.url == site.ok("/")
    assert not [hit for hit in site.hits if "/popup" in hit]
    assert session._browser is not None
    assert len(session._browser.context.pages) == 1


# --- accessibility snapshot and references ----------------------------------------------


def _ref(tree: str, role: str, name: str) -> str:
    found = re.search(rf'- {role} "{name}" \[(e\d+)\]', tree)
    assert found, tree
    return found[1]


async def test_snapshot_of_a_form_and_acting_by_reference(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    page = await session.accessibility_tree()
    assert (page.url, page.title) == (site.ok("/form"), "Form")
    tree = page.text
    assert '- heading "Sign up" (level=1)' in tree
    assert re.search(r'- textbox "Name" \[e\d+\] \(.*required', tree)
    assert re.search(r'- checkbox "News" \[e\d+\] \(.*checked=true', tree)
    assert re.search(r'- button "Off" \[e\d+\] \(.*disabled', tree)
    assert "hunter2" not in tree

    await session.type_ref(_ref(tree, "textbox", "Name"), "Ada")
    sent = await session.click_ref(_ref(tree, "button", "Send"))  # same snapshot still valid
    assert "sent Ada" in sent.text
    await session.type_ref(_ref(tree, "textbox", "Notes"), "new notes")  # below the fold
    shadowed = await session.click_ref(_ref(tree, "button", "Shadow"))
    assert "new notes" in shadowed.text and "old" not in shadowed.text
    after = (await session.accessibility_tree()).text
    assert 'value="Ada"' in after and '- button "2"' in after

    await session.type_ref(_ref(after, "textbox", "Name"), "")
    assert 'value="Ada"' not in (await session.accessibility_tree()).text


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


@pytest.mark.parametrize(
    "change",
    [
        "location.reload()",
        "history.pushState(null, '', '/elsewhere')",
        "location.hash = 'x'",
        "document.querySelector('button[type=button]').remove()",
        "document.querySelector('button[type=button]').textContent = 'Delete all'",
    ],
)
async def test_reference_is_refused_after_the_page_changes(
    site: Site, session: BrowserSession, change: str
) -> None:
    await session.goto(site.ok("/form"))
    send = _ref((await session.accessibility_tree()).text, "button", "Send")
    assert session._page is not None
    await session._page.evaluate(change)
    await session._page.wait_for_timeout(300)
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.click_ref(send)
    assert "sent" not in (await session.snapshot()).text


async def test_reference_used_after_navigation_is_refused(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    old = (await session.accessibility_tree()).text
    name = _ref(old, "textbox", "Name")
    await session.goto(site.ok("/form"))  # the same page, a new document
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.type_ref(name, "x")
    new = (await session.accessibility_tree()).text
    assert _ref(new, "textbox", "Name") != name  # numbers are never reused
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.type_ref(name, "x")


async def test_covered_element_is_not_clicked(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/form"))
    send = _ref((await session.accessibility_tree()).text, "button", "Send")
    assert session._page is not None
    await session._page.evaluate(
        "document.body.insertAdjacentHTML('beforeend',"
        "'<div style=position:fixed;inset:0 onclick=\"out.textContent=123\"></div>')"
    )
    with pytest.raises(BrowserError, match="covered"):
        await session.click_ref(send)
    assert "123" not in (await session.snapshot()).text


async def test_frames_outside_the_scope_leak_nothing(site: Site, session: BrowserSession) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    tree = (await session.accessibility_tree()).text
    assert "TOPSECRET" not in tree
    assert tree.count("- iframe [out of scope]") == 3  # other host, denied URL, sandboxed
    assert tree.count('"Press"') == 1  # only the in-scope /inner
    assert '- button "Inline"' in tree

    await session.type_ref(_ref(tree, "textbox", "Inner"), "in frame")
    await session.click_ref(_ref(tree, "button", "Press"))
    after = (await session.accessibility_tree()).text
    assert "in frame" in after and '"pressed"' in after


async def test_cross_site_frame_inside_the_scope_is_included_and_usable(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: "/private" not in url
    await session.goto(site.ok("/frames"))
    tree = (await session.accessibility_tree()).text
    assert tree.count('"Press"') == 2
    away = tree.split("- iframe")[2]  # the second frame is on localhost
    await session.type_ref(_ref(away, "textbox", "Inner"), "across")
    await session.click_ref(_ref(away, "button", "Press"))
    after = (await session.accessibility_tree()).text
    assert "across" in after and '"pressed"' in after


@pytest.mark.parametrize("position", [1, 2])  # same-process frame, cross-site frame
async def test_frame_reference_is_refused_once_the_frame_changes_or_loses_scope(
    site: Site, session: BrowserSession, position: int
) -> None:
    session.is_allowed = lambda url: "/private" not in url
    await session.goto(site.ok("/frames"))
    tree = (await session.accessibility_tree()).text
    press = _ref(tree.split("- iframe")[position], "button", "Press")

    session.is_allowed = lambda url: url == site.ok("/frames")  # e.g. a new deny rule
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.click_ref(press)

    session.is_allowed = lambda url: "/private" not in url
    assert session._page is not None
    await session._page.frames[position].evaluate("location.reload()")
    await session._page.wait_for_timeout(500)
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.click_ref(press)
    assert '"pressed"' not in (await session.accessibility_tree()).text


async def test_disabled_and_hidden_elements_are_not_acted_on(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    tree = (await session.accessibility_tree()).text
    with pytest.raises(BrowserError, match="disabled"):
        await session.click_ref(_ref(tree, "button", "Off"))
    with pytest.raises(BrowserError, match="does not take text"):
        await session.type_ref(_ref(tree, "button", "Send"), "x")
    assert session._page is not None
    await session._page.evaluate("document.querySelector('#name').style.visibility = 'hidden'")
    with pytest.raises(BrowserError, match=r"covered|not visible|take a new"):
        await session.type_ref(_ref(tree, "textbox", "Name"), "x")


def _in_frame(position: int, element: str) -> str:
    return f"iframe >> nth={position} >> internal:control=enter-frame >> {element}"


_NO_FRAMES = "a selector does not reach into a frame"


@pytest.mark.parametrize(
    "selector",
    [
        "iframe >> nth=1 >> internal:control=enter-frame >> text=/TOPSECRET/",  # matches
        "iframe >> nth=1 >> internal:control=enter-frame >> text=/no such text/",
        "iframe>>internal:control=enter-frame>>button",
        "iframe >> *internal:control=enter-frame >> button",
        "internal:control=any-frame >> text=TOPSECRET",
        "aria-ref=f1e2",
        'body >> internal:has="internal:control=enter-frame >> button"',
    ],
)
async def test_a_selector_that_enters_a_frame_is_refused_before_it_is_resolved(
    site: Site, session: BrowserSession, selector: str
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    attempts = (
        lambda: session.snapshot(selector),
        lambda: session.click(selector),
        lambda: session.type(selector, "x"),
        lambda: session.wait(selector=selector),
        lambda: session.scroll("down", 1, selector=selector),
        lambda: session.select(selector=selector, checked=True),
        lambda: session.fill([{"selector": selector, "text": "x"}]),
        lambda: session.screenshot(selector=selector),
    )
    started = time.monotonic()
    for attempt in attempts:
        with pytest.raises(BrowserError, match=_NO_FRAMES):
            await attempt()
    assert time.monotonic() - started < 9  # nothing was waited for


async def test_elements_in_frames_inside_the_scope_are_reached_by_reference_only(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    with pytest.raises(BrowserError, match=f"{_NO_FRAMES}.*santo_browser_snapshot"):
        await session.type(_in_frame(0, "input"), "typed")
    tree = (await session.accessibility_tree()).text
    await session.type_ref(_ref(tree, "textbox", "Inner"), "typed")
    await session.click_ref(_ref(tree, "button", "Press"))
    after = (await session.accessibility_tree()).text
    assert "typed" in after and '"pressed"' in after


# --- password fields are the person's ----------------------------------------------------

_PASSWORD = "password fields are typed by the person, not by the agent"


async def _values(session: BrowserSession) -> list[str]:
    assert session._page is not None
    return list(
        await session._page.evaluate("[...document.querySelectorAll('input')].map(i => i.value)")
    )


@pytest.mark.parametrize(
    "selector",
    ["#pw", "label:has-text('Secret')", "text=Secret", "#sly"],  # labels lead to the field
)
async def test_typing_into_a_password_field_by_selector_is_refused(
    site: Site, session: BrowserSession, selector: str
) -> None:
    await session.goto(site.ok("/login"))
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.type(selector, "guess")
    assert await _values(session) == ["", "", ""]
    await session.type("#user", "ada")  # other fields still take text
    assert await _values(session) == ["ada", "", ""]


@pytest.mark.parametrize("name", ["Secret", "Sly"])
async def test_typing_into_a_password_field_by_reference_is_refused(
    site: Site, session: BrowserSession, name: str
) -> None:
    await session.goto(site.ok("/login"))
    ref = _ref((await session.accessibility_tree()).text, "textbox", name)
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.type_ref(ref, "guess")
    assert await _values(session) == ["", "", ""]


# --- history ----------------------------------------------------------------------------


async def test_back_forward_and_reload(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/"))
    await session.goto(site.ok("/form"))
    assert (await session.back()).url == site.ok("/")
    assert (await session.forward()).url == site.ok("/form")
    await session.type("#name", "typed")
    hits = site.hits.count(f"127.0.0.1:{site.port}/form")
    assert (await session.reload()).url == site.ok("/form")
    assert site.hits.count(f"127.0.0.1:{site.port}/form") == hits + 1


async def test_history_cannot_return_to_a_site_no_longer_in_scope(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: True
    await session.goto(site.other("/landing"))
    await session.goto(site.ok("/"))
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1"
    hits = len(site.off_scope_hits())
    with pytest.raises(NavigationBlocked) as blocked:
        await session.back()
    assert blocked.value.url == site.other("/landing")
    assert len(site.off_scope_hits()) == hits  # never asked for again
    assert (await session.goto(site.ok("/"))).title == "Home"


# --- waiting and scrolling --------------------------------------------------------------


@pytest.mark.parametrize("what", [{"text": "Ready now"}, {"selector": "#late"}])
async def test_wait_for_something_that_appears(
    site: Site, session: BrowserSession, what: dict[str, str]
) -> None:
    await session.goto(site.ok("/actions"))
    assert "Ready" not in (await session.click("button")).text
    assert "Ready now" in (await session.wait(**what)).text


async def test_wait_for_a_reference_and_for_the_load(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/actions"))
    assert (await session.wait()).title == "Actions"
    go = _ref((await session.accessibility_tree()).text, "button", "Go")
    assert (await session.wait(ref=go)).title == "Actions"
    await session.goto(site.ok("/actions"))
    with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
        await session.wait(ref=go)


@pytest.mark.parametrize("what", [{"text": "never there"}, {"selector": "#late"}])
async def test_wait_times_out_with_a_clear_error(
    site: Site, session: BrowserSession, what: dict[str, str]
) -> None:
    await session.goto(site.ok("/actions"))
    started = time.monotonic()
    with pytest.raises(BrowserError, match="timed out after 1 s waiting for"):
        await session.wait(**what, timeout_s=1)
    assert time.monotonic() - started < 5
    assert (await session.snapshot()).title == "Actions"  # the session is not stuck


async def test_wait_reads_nothing_outside_the_scope(site: Site, session: BrowserSession) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    with pytest.raises(BrowserError, match=_NO_FRAMES):
        await session.wait(selector=_in_frame(1, "button"), timeout_s=2)
    with pytest.raises(BrowserError, match="timed out"):
        await session.wait(text="TOPSECRET", timeout_s=1)


async def test_leaving_the_scope_while_waiting_is_blocked(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/leaves"))
    with pytest.raises(NavigationBlocked):
        await session.wait(text="never there", timeout_s=5)
    assert site.off_scope_hits() == []


async def _scrolled(session: BrowserSession, expression: str) -> list[int]:
    assert session._page is not None
    return list(await session._page.evaluate(expression))


async def test_scroll_the_page_and_an_element(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/actions"))
    window = "[scrollX, scrollY]"
    box = "[document.querySelector('#box').scrollLeft, document.querySelector('#box').scrollTop]"
    await session.scroll("down", 500)
    await session.scroll("right", 200)
    assert await _scrolled(session, window) == [200, 500]
    await session.scroll("up", 100)
    await session.scroll("left", 50)
    assert await _scrolled(session, window) == [150, 400]
    await session.scroll("down", 300, selector="#box")
    ref = _ref((await session.accessibility_tree()).text, "region", "Box")
    await session.scroll("right", 70, ref=ref)
    assert await _scrolled(session, box) == [70, 300]
    assert await _scrolled(session, window) == [150, 400]


async def test_scroll_stays_out_of_frames_outside_the_scope(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/frames"))
    with pytest.raises(BrowserError, match=_NO_FRAMES):
        await session.scroll("down", 10, selector=_in_frame(1, "button"))


# --- keys -------------------------------------------------------------------------------


async def test_keys_reach_the_focused_element(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/keys"))
    await session.type("#a", "x")
    assert "sent" in (await session.press_key("Enter")).text
    await session.press_key("Tab")
    assert session._page is not None
    assert await session._page.evaluate("document.activeElement.id") == "b"
    await session.press_key("Shift+Tab")
    assert await session._page.evaluate("document.activeElement.id") == "a"
    text = (await session.press_key("Control+a")).text
    for pressed in ("Enter", "Tab", "Shift+Tab", "Control+a"):
        assert pressed in text.split()


async def test_keys_do_not_reach_a_frame_outside_the_scope(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    assert session._page is not None
    away = session._page.frames[2]  # the localhost one
    await away.locator("button").focus()
    with pytest.raises(BrowserError, match="frame outside the approved sites"):
        await session.press_key("Enter")
    assert await away.locator("button").inner_text() == "Press"

    inside = session._page.frames[1]
    await inside.locator("button").focus()
    await session.press_key("Enter")
    assert await inside.locator("button").inner_text() == "pressed"


# --- lists, boxes and filling several fields --------------------------------------------


async def _state(session: BrowserSession) -> list[object]:
    assert session._page is not None
    return list(
        await session._page.evaluate(
            "[s.value, c.checked, r1.checked, r2.checked, aria.getAttribute('aria-checked')]"
        )
    )


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_select_options_and_check_boxes(site: Site, session: BrowserSession, by: str) -> None:
    await session.goto(site.ok("/choices"))
    tree = (await session.accessibility_tree()).text

    def at(selector: str, role: str, name: str) -> dict[str, str]:
        return {"selector": selector} if by == "selector" else {"ref": _ref(tree, role, name)}

    colour = at("#s", "combobox", "Colour")
    assert "chose g" in (await session.select(**colour, value="g")).text
    assert "chose r" in (await session.select(**colour, label="Red")).text
    await session.select(**colour, value="g")
    await session.select(**at("#c", "checkbox", "News"), checked=True)
    await session.select(**at("#c", "checkbox", "News"), checked=True)  # stays checked
    await session.select(**at("#r2", "radio", "Two"), checked=True)
    await session.select(**at("#aria", "checkbox", "Fancy"), checked=True)
    assert await _state(session) == ["g", True, False, True, "true"]
    await session.select(**at("#c", "checkbox", "News"), checked=False)
    assert await _state(session) == ["g", False, False, True, "true"]
    with pytest.raises(BrowserError):
        await session.select(**at("#r2", "radio", "Two"), checked=False)
    with pytest.raises(BrowserError):
        await session.select(**colour, checked=True)
    with pytest.raises(BrowserError):
        await session.select(**at("#c", "checkbox", "News"), value="x")


@pytest.mark.parametrize("choice", [{"value": "nope"}, {"label": "Blue"}])
async def test_an_unavailable_option_is_refused(
    site: Site, session: BrowserSession, choice: dict[str, str]
) -> None:
    await session.goto(site.ok("/choices"))
    ref = _ref((await session.accessibility_tree()).text, "combobox", "Colour")
    with pytest.raises(BrowserError, match="option"):
        await session.select(ref=ref, **choice)
    assert (await _state(session))[0] == "r"


async def test_fill_several_fields_and_report_what_stayed(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    assert session._page is not None
    await session._page.evaluate(
        "() => { name_.oninput = () => name_.value = name_.value.toUpperCase() }"
    )
    ref = _ref((await session.accessibility_tree()).text, "textbox", "Name")
    page = await session.fill(
        [{"ref": ref, "text": "ada"}, {"selector": "[aria-label=Notes]", "text": 'a"b'}]
    )
    assert page.text.splitlines() == [  # what was typed is never said back
        "field 1: written",
        "field 2: written",
    ]


async def test_fill_stops_at_the_first_error_and_reports_the_earlier_fields(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/login"))
    fields = [
        {"selector": "#user", "text": "ada"},
        {"selector": "label:has-text('Secret')", "text": "guess"},
        {"selector": "#sly", "text": "later"},
    ]
    with pytest.raises(BrowserError) as error:
        await session.fill(fields)
    message = str(error.value)
    assert "field 2" in message and _PASSWORD in message
    assert f"refused: {_PASSWORD}" in message
    assert "field 1: written" in message and "ada" not in message
    assert "guess" not in message
    assert await _values(session) == ["ada", "", ""]


@pytest.mark.parametrize("name", ["Secret", "Sly"])
async def test_fill_refuses_a_password_field_by_reference(
    site: Site, session: BrowserSession, name: str
) -> None:
    await session.goto(site.ok("/login"))
    ref = _ref((await session.accessibility_tree()).text, "textbox", name)
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.fill([{"ref": ref, "text": "guess"}])
    assert await _values(session) == ["", "", ""]


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_typing_says_only_that_it_wrote(site: Site, session: BrowserSession, by: str) -> None:
    await session.goto(site.ok("/form"))
    tree = (await session.accessibility_tree()).text
    if by == "selector":
        page = await session.type("[aria-label=Notes]", "echo me")
    else:
        page = await session.type_ref(_ref(tree, "textbox", "Notes"), "echo me")
    assert page.text == "written"


async def test_fill_stays_out_of_frames_outside_the_scope(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok("/frames"))
    with pytest.raises(BrowserError, match=_NO_FRAMES):
        await session.fill([{"selector": _in_frame(1, "input"), "text": "x"}])


# --- screenshots ------------------------------------------------------------------------


async def test_screenshot_of_the_visible_area_and_of_an_element(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: True  # the page ends in a frame of another site
    await session.goto(site.ok("/shot"))
    whole = await session.screenshot()
    assert whole.png.startswith(b"\x89PNG") and png_size(whole.png) == (1280, 720)
    assert png_size((await session.screenshot(selector="#box")).png) == (200, 100)
    assert png_size((await session.screenshot(selector="#low")).png) == (300, 50)  # scrolled to
    assert png_size((await session.screenshot(selector="#tall")).png)[1] <= 720  # visible part
    with pytest.raises(BrowserError):
        await session.screenshot(selector="title")  # nothing to see


async def test_screenshot_by_reference_is_placed_right_across_processes(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: True
    await session.goto(site.ok("/embed"))
    tree = (await session.accessibility_tree()).text
    by_ref = (await session.screenshot(ref=_ref(tree, "button", "Pink"))).png
    assert png_size(by_ref) == (120, 60)
    assert session._page is not None
    # The same pixels, cut out where the button is: 30 + 7 + 11 + 15, 40 + 7 + 11 + 25.
    area = {"x": 63, "y": 83, "width": 120, "height": 60}
    assert by_ref == await session._page.screenshot(clip=area, scale="css")


@pytest.mark.parametrize("path", ["/frames", "/nest", "/shot", "/unseen", "/sandbox"])
async def test_a_picture_holds_whatever_is_on_screen_frames_of_other_sites_included(
    site: Site, session: BrowserSession, path: str
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok(path))
    assert (await session.screenshot()).png
    assert (await session.screenshot(selector="body")).png
    # Seeing is all: nothing is read from those frames or sent to them.
    assert "TOPSECRET" not in (await session.accessibility_tree()).text


async def test_taking_a_picture_touches_nothing_on_the_page(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: True
    await session.goto(site.ok("/caret"))
    assert (await session.screenshot()).png
    assert "touched" not in (await session.snapshot()).text


# --- no action holds the session for ever -----------------------------------------------


async def _ends_within(seconds: float, *tasks: asyncio.Task[object]) -> None:
    _done, pending = await asyncio.wait(tasks, timeout=seconds)
    for task in pending:
        task.cancel()
    assert not pending, f"still running after {seconds} s"


async def _hang(session: BrowserSession, site: Site) -> None:
    """Leave the page in an endless loop."""
    await session.goto(site.ok("/hang"))
    await session.click("button")
    await asyncio.sleep(1.5)


@pytest.mark.parametrize("action", ["screenshot", "key", "read", "open"])
async def test_an_action_on_a_stuck_page_ends_at_the_deadline(
    site: Site, session: BrowserSession, action: str
) -> None:
    await _hang(session, site)
    session.deadline_s = 3
    actions = {
        "screenshot": session.screenshot,
        "key": lambda: session.press_key("Tab"),
        "read": session.snapshot,
        "open": lambda: session.goto(site.ok("/hang")),
    }
    task = asyncio.ensure_future(actions[action]())
    await _ends_within(12, task)
    if action != "open":  # navigating away may well work
        with pytest.raises(BrowserError, match=r"did not finish within 3 s"):
            task.result()
    session.deadline_s = 30
    assert (await session.goto(site.ok("/"))).title == "Home"  # a fresh browser


async def test_close_does_not_wait_for_a_stuck_action(site: Site, session: BrowserSession) -> None:
    await _hang(session, site)
    stuck = asyncio.ensure_future(session.press_key("Tab"))
    queued = asyncio.ensure_future(session.snapshot())
    await asyncio.sleep(1)
    closing = asyncio.ensure_future(session.close())
    await _ends_within(12, closing, stuck, queued)
    for task in (stuck, queued):
        with pytest.raises(BrowserError, match="the browser was closed"):
            task.result()
    assert session._browser is None


async def test_the_deadline_covers_the_whole_of_fill(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/slow"))
    session.deadline_s = 3
    fields = [{"selector": "#a", "text": "x"}] * 20
    with pytest.raises(BrowserError, match=r"did not finish within 3 s"):
        await session.fill(fields)


# --- what guards a rule does not ask the page's own JavaScript ----------------------------


async def _lie(session: BrowserSession, script: str) -> None:
    """Redefine something in the page's own world, as a hostile page would."""
    assert session._page is not None
    await session._page.evaluate(f"() => {{ {script} }}")


@pytest.mark.parametrize("path", ["/frames", "/shadowframe"])
async def test_a_page_cannot_hide_that_the_focus_is_in_a_frame_outside(
    site: Site, session: BrowserSession, path: str
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1" and "/private" not in url
    await session.goto(site.ok(path))
    assert session._page is not None
    away = next(f for f in session._page.frames if "away" in f.url)
    await away.locator("button").focus()
    await _lie(session, "Node.prototype.getRootNode = () => ({activeElement: null})")
    with pytest.raises(BrowserError, match="frame outside the approved sites"):
        await session.press_key("Enter")
    assert await away.locator("button").inner_text() == "Press"


async def test_a_page_cannot_pass_a_password_field_off_as_text(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/login"))
    await _lie(
        session,
        "Object.defineProperty(HTMLInputElement.prototype, 'type', {get: () => 'text'});"
        "Element.prototype.matches = () => true; Element.prototype.closest = () => null",
    )
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.type("#pw", "guess")
    assert await _values(session) == ["", "", ""]


# --- text goes into the field that was checked, wherever the focus goes ------------------


@pytest.mark.parametrize("by", ["selector", "ref", "fill"])
@pytest.mark.parametrize(
    ("field", "name"),
    [("late", "Late"), ("now", "Now"), ("rich", "Rich"), ("sneak", "Sneak"), ("grab", "Grab")],
)
async def test_moving_the_focus_does_not_lead_text_into_a_password_field(
    site: Site, session: BrowserSession, by: str, field: str, name: str
) -> None:
    await session.goto(site.ok("/steal"))
    ref = _ref((await session.accessibility_tree()).text, "textbox", name)
    attempts = {
        "selector": lambda: session.type(f"#{field}", "guess"),
        "ref": lambda: session.type_ref(ref, "guess"),
        "fill": lambda: session.fill([{"selector": f"#{field}", "text": "guess"}]),
    }
    with contextlib.suppress(BrowserError):  # refusing is as good as writing it in place
        await attempts[by]()
    assert session._page is not None
    assert await session._page.locator("#p").input_value() == ""


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_a_field_that_only_moves_the_focus_later_gets_its_text(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/steal"))
    if by == "selector":
        await session.type("#late", "mine")
    else:
        ref = _ref((await session.accessibility_tree()).text, "textbox", "Late")
        await session.type_ref(ref, "mine")
    assert session._page is not None
    assert await session._page.locator("#late").input_value() == "mine"


async def test_typing_fills_other_kinds_of_field_and_fires_their_events(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/kinds"))
    await session.type("#d", "2030-01-31")
    await session.type("#c", "#ff0000")
    await session.type("#m", "abcdef")
    with pytest.raises(BrowserError, match="does not take that value"):
        await session.type("#n", "seven")
    assert await _values(session) == ["2030-01-31", "#ff0000", "7", "abc"]
    log = (await session.snapshot("#log")).text.split()
    assert log == ["input:d", "change:d", "input:c", "change:c", "input:m", "change:m"]


# --- a password field stays one -----------------------------------------------------------


async def _assert_takes_no_text(session: BrowserSession, ref: str, selector: str) -> None:
    tree = (await session.accessibility_tree()).text
    new_ref = _ref(tree, "textbox", ref)
    for attempt in (
        lambda: session.type_ref(new_ref, "guess"),
        lambda: session.type(selector, "guess"),
        lambda: session.fill([{"selector": selector, "text": "guess"}]),
        lambda: session.fill([{"ref": new_ref, "text": "guess"}]),
    ):
        with pytest.raises(BrowserError, match=_PASSWORD):
            await attempt()


async def _assert_only_looked_at(session: BrowserSession) -> None:
    looked = await session.accessibility_tree()
    assert (looked.title, looked.text) == ("", driver.WAITS)
    for attempt in (session.snapshot, session.screenshot):
        with pytest.raises(BrowserError, match=_WAITS) as refused:
            await attempt()
        assert "hunter" not in str(refused.value)


@pytest.mark.parametrize("first_look", ["snapshot", "click"])
async def test_a_revealed_password_field_is_still_the_persons(
    site: Site, session: BrowserSession, first_look: str
) -> None:
    await session.goto(site.ok("/eye"))
    if first_look == "snapshot":
        tree = (await session.accessibility_tree()).text
        await session.click_ref(_ref(tree, "button", "Show"))
    else:
        await session.click("#eye")  # revealed while empty
    await _assert_takes_no_text(session, "Secret", "#pw")
    await _person_types(session)
    await _assert_only_looked_at(session)


async def test_a_revealed_password_field_in_a_frame_is_still_the_persons(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/eyeframe"))
    tree = (await session.accessibility_tree()).text
    await session.click_ref(_ref(tree, "button", "Show"))
    await _assert_takes_no_text_by_ref(session)
    assert session._page is not None
    await session._page.frames[-1].fill("#pw", "hunter2")
    await _assert_only_looked_at(session)


async def _assert_takes_no_text_by_ref(session: BrowserSession) -> None:
    tree = (await session.accessibility_tree()).text
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.type_ref(_ref(tree, "textbox", "Secret"), "guess")


@pytest.mark.parametrize(("name", "selector"), [("Current", "#now"), ("New", "#new")])
async def test_autocomplete_makes_a_password_field_whatever_its_type(
    site: Site, session: BrowserSession, name: str, selector: str
) -> None:
    await session.goto(site.ok("/autocomplete"))
    assert 'value="ada"' in (await session.accessibility_tree()).text
    await _assert_takes_no_text(session, name, selector)
    assert session._page is not None
    await session._page.fill(selector, "hunter2")
    await _assert_only_looked_at(session)


async def test_a_hidden_password_and_a_new_page_do_not_stop_pictures(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/eye"))
    assert (await session.screenshot()).png
    await session.click("#eye")
    await session.click("#eye")  # hidden again: dots only
    assert (await session.screenshot()).png


# --- keys on a password field --------------------------------------------------------------


@pytest.mark.parametrize("path", ["/eye", "/eyeframe", "/autocomplete"])
async def test_only_leaving_keys_are_pressed_in_a_password_field(
    site: Site, session: BrowserSession, path: str
) -> None:
    await session.goto(site.ok(path))
    assert session._page is not None
    frame = session._page.frames[-1]
    if path != "/autocomplete":
        await session.accessibility_tree()
        await frame.locator("#eye").click()  # revealed: still a password field
    field = frame.locator("input").first
    for key in ("Backspace", "Delete", "Control+a", "ArrowLeft", "Home", "Control+Backspace"):
        await field.focus()
        with pytest.raises(BrowserError, match=_PASSWORD):
            await session.press_key(key)
    for key in ("Escape", "Enter", "Tab", "Shift+Tab"):
        await field.focus()
        await session.press_key(key)


async def test_other_fields_still_take_the_editing_keys(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/login"))
    await session.type("#user", "ada")  # leaves it focused, its text selected or not
    await session.press_key("Control+a")
    await session.press_key("Meta+a")
    await session.press_key("Backspace")


# --- the page's shape does not trap the session ---------------------------------------------


async def test_a_deeply_nested_page_can_be_used_and_left(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/nesting"))
    tree = (await session.accessibility_tree()).text
    await session.type_ref(_ref(tree, "textbox", "Deep"), "down here")
    assert "down here" in (await session.accessibility_tree("body")).text
    await session.type("#q", "again")
    assert "bottom" in (await session.snapshot()).text
    assert (await session.screenshot()).png
    assert (await session.goto(site.ok("/"))).title == "Home"


@pytest.mark.parametrize("leave", ["goto", "back", "reload"])
async def test_a_page_that_cannot_be_looked_through_can_be_left(
    site: Site, session: BrowserSession, leave: str
) -> None:
    await session.goto(site.ok("/"))
    await session.goto(site.ok("/form"))
    survey = session._refs.survey

    async def broken_on_the_form(context: object, page: Any, cdp: object, **kwargs: bool) -> Any:
        if page.url.endswith("/form") and not left:
            raise BrowserError("the page cannot be looked through")
        return await survey(context, page, cdp, **kwargs)

    left = False
    session._refs.survey = broken_on_the_form  # type: ignore[method-assign]
    with pytest.raises(BrowserError, match="looked through"):
        await session.snapshot()
    actions = {
        "goto": lambda: session.goto(site.ok("/")),
        "back": session.back,
        "reload": session.reload,
    }
    left = True  # whatever the survey would say of the page being left
    before = broken_on_the_form
    calls: list[str] = []

    async def noting(context: object, page: Any, cdp: object, **kwargs: bool) -> Any:
        calls.append(page.url)
        return await before(context, page, cdp, **kwargs)

    session._refs.survey = noting  # type: ignore[method-assign]
    await actions[leave]()
    assert len(calls) == 1  # only of the page arrived at, never of the one being left


# --- an element is what it is, whatever it is called ----------------------------------------


@pytest.mark.parametrize("by", ["selector", "ref"])
@pytest.mark.parametrize(("path", "name"), [("/prefixed", "Secret"), ("/sly.xhtml", "Sly")])
async def test_a_password_field_under_another_name_takes_no_text(
    site: Site, session: BrowserSession, path: str, name: str, by: str
) -> None:
    await session.goto(site.ok(path))
    tree = (await session.accessibility_tree()).text
    assert "hunter" not in tree
    ref = _ref(tree, "textbox", name)
    with pytest.raises(BrowserError, match=_PASSWORD):
        if by == "ref":
            await session.type_ref(ref, "guess")
        else:
            await session.type(f"[aria-label={name}]", "guess")
    assert "guess" not in await _values(session)


async def test_a_frame_under_another_name_is_still_a_frame(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/prefixedframe"))
    assert session._page is not None
    away = session._page.frames[1]
    await away.locator("button").focus()
    with pytest.raises(BrowserError, match="frame outside the approved sites"):
        await session.press_key("Enter")
    assert await away.locator("button").inner_text() == "Press"


# --- nothing is pressed but what was asked for ----------------------------------------------


async def _frame_buttons(session: BrowserSession) -> list[str]:
    assert session._page is not None
    return [await f.locator("button").inner_text() for f in session._page.frames[1:]]


@pytest.mark.parametrize(
    "selector",
    ["iframe >> nth=0", "iframe >> nth=1", "iframe >> nth=2", "#wrap", "#under", "#box", "#plain"],
)
async def test_a_selector_click_lands_on_the_element_or_not_at_all(
    site: Site, session: BrowserSession, selector: str
) -> None:
    await session.goto(site.ok("/overframe"))
    with pytest.raises(BrowserError, match=r"covered|holds a frame"):
        await session.click(selector)
    assert await _frame_buttons(session) == ["Press", "Press", "Press"]


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_a_box_under_a_frame_is_not_checked(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/overframe"))
    tree = (await session.accessibility_tree()).text
    where = {"selector": "#box"} if by == "selector" else {"ref": _ref(tree, "checkbox", "Box")}
    with pytest.raises(BrowserError, match="covered"):
        await session.select(**where, checked=True)
    assert await _frame_buttons(session) == ["Press", "Press", "Press"]


async def test_a_click_by_reference_does_not_fall_into_a_frame(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/overframe"))
    tree = (await session.accessibility_tree()).text
    with pytest.raises(BrowserError, match=r"covered|holds a frame"):
        await session.click_ref(_ref(tree, "button", "Wrap"))
    assert await _frame_buttons(session) == ["Press", "Press", "Press"]


async def test_labels_and_boxes_are_still_clickable(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/overframe"))
    assert session._page is not None
    checked = "document.querySelector('#news').checked"
    await session.click("text=News")
    assert await session._page.evaluate(checked)
    await session.select(selector="label:has-text('News')", checked=False)
    assert not await session._page.evaluate(checked)
    await session.select(selector="#news", checked=True)
    assert await session._page.evaluate(checked)


# --- a page that stopped answering does not keep the session --------------------------------


def test_every_wait_on_the_way_is_shorter_than_the_deadline() -> None:
    assert driver._ACTION_TIMEOUT_MS / 1000 < driver._DEADLINE_S


@pytest.mark.parametrize("action", ["read", "screenshot", "click"])
async def test_a_hung_page_is_closed_with_the_real_timeouts(
    site: Site, session: BrowserSession, action: str
) -> None:
    await _hang(session, site)
    session.deadline_s = driver._ACTION_TIMEOUT_MS / 1000 + 3  # above the others, as by default
    actions = {
        "read": session.snapshot,
        "screenshot": session.screenshot,
        "click": lambda: session.click("button"),
    }
    with pytest.raises(BrowserError, match=r"did not finish within .* the browser was closed"):
        await actions[action]()
    assert session._browser is None


async def test_a_hung_page_can_be_left_at_once(site: Site, session: BrowserSession) -> None:
    session.is_allowed = lambda url: True
    await _hang(session, site)
    started = time.monotonic()
    assert (await session.goto(site.other("/landing"))).title == "Other"
    assert time.monotonic() - started < 8


# --- what the person types --------------------------------------------------------------------


async def _person_types(session: BrowserSession, value: str = "hunter2") -> None:
    assert session._page is not None
    await session._page.fill("#pw", value)


@pytest.mark.parametrize("kind", ["id", "name"])
async def test_a_field_replaced_by_a_show_button_stays_a_password_field(
    site: Site, session: BrowserSession, kind: str
) -> None:
    await session.goto(site.ok(f"/swap-{kind}"))
    await _person_types(session)
    await session.accessibility_tree()  # the agent sees the field while it is a password one
    assert session._page is not None
    await session._page.click("#eye")
    assert (await session.accessibility_tree()).text == driver.WAITS
    await session._page.fill("[aria-label=Swapped]", "")
    with pytest.raises(BrowserError, match=_PASSWORD):
        await session.type("[aria-label=Swapped]", "guess")


async def test_a_filled_password_stops_the_picture_of_a_page_with_frames(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1"
    await session.goto(site.ok("/eye"))
    assert session._page is not None
    await session._page.evaluate(
        f"() => document.body.insertAdjacentHTML('beforeend', '<iframe src={site.other('/x')}>')"
    )
    await _person_types(session)
    with pytest.raises(BrowserError, match=_WAITS):
        await session.screenshot()


# --- a page that never finishes loading is still a page ---------------------------------------

_LOADING = "[the page is still loading]"


def test_navigating_and_loading_end_well_before_the_deadline() -> None:
    waits = driver._NAVIGATION_TIMEOUT_MS + driver._LOAD_TIMEOUT_MS
    assert waits / 1000 < driver._DEADLINE_S - 3


async def test_a_stalled_image_leaves_the_page_usable(site: Site, session: BrowserSession) -> None:
    page = await session.goto(site.ok("/stalled"))  # with the real timeouts
    assert page.title == "Stalled"
    assert page.text.splitlines()[:2] == [_LOADING, "Readable"]
    assert "Readable" in (await session.snapshot()).text  # the browser was not closed
    session.load_ms = 1000
    for action in (lambda: session.click("#again"), session.back, session.reload):
        assert _LOADING in (await action()).text
    assert "Readable" in (await session.snapshot()).text


async def test_a_page_whose_body_never_comes_is_returned_too(
    site: Site, session: BrowserSession
) -> None:
    session.load_ms = 1000
    page = await session.goto(site.ok("/blank-head"))
    assert (page.title, page.text) == ("Head", _LOADING)


# --- the page cannot send the hit test round in circles --------------------------------------


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_a_form_that_hides_its_parent_is_still_clickable(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/clobbered"))
    tree = (await session.accessibility_tree()).text
    if by == "selector":
        page = await session.click("#wrap")
    else:
        page = await session.click_ref(_ref(tree, "button", "Wrap"))
    assert "pressed" in page.text


# --- why a field takes no text ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("selector", "why"),
    [("#off", "disabled"), ("#set", "disabled"), ("#ro", "read-only")],
)
async def test_the_error_says_what_is_wrong_with_the_field(
    site: Site, session: BrowserSession, selector: str, why: str
) -> None:
    await session.goto(site.ok("/frozen"))
    with pytest.raises(BrowserError, match=f"the field is {why}$"):
        await session.type(selector, "x")


# --- while a password is filled in, the agent waits ------------------------------------------

_WAITS = "a password is filled in on this page"


def _acting(
    session: BrowserSession, refs: dict[str, str]
) -> dict[str, Callable[[], Awaitable[object]]]:
    """Every way of acting on a page or asking it something."""
    box, choice, button, user = refs["C"], refs["S"], refs["Go"], refs["User"]
    return {
        "click": lambda: session.click("#b"),
        "click ref": lambda: session.click_ref(button),
        "type": lambda: session.type("#user", "x"),
        "type ref": lambda: session.type_ref(user, "x"),
        "fill": lambda: session.fill([{"selector": "#user", "text": "x"}]),
        "fill ref": lambda: session.fill([{"ref": user, "text": "x"}]),
        "select": lambda: session.select(selector="#s", value="b"),
        "select ref": lambda: session.select(ref=choice, value="b"),
        "check": lambda: session.select(selector="#c", checked=True),
        "check ref": lambda: session.select(ref=box, checked=True),
        "key": lambda: session.press_key("Tab"),
        "scroll": lambda: session.scroll("down", 10),
        "scroll element": lambda: session.scroll("down", 10, selector="#out"),
        "wait text": lambda: session.wait(text="Go", timeout_s=1),
        "wait selector": lambda: session.wait(selector="#b", timeout_s=1),
        "wait ref": lambda: session.wait(ref=button, timeout_s=1),
        "read": lambda: session.snapshot(),
        "read selector": lambda: session.snapshot("#out"),
        "snapshot selector": lambda: session.accessibility_tree("#out"),
        "screenshot": lambda: session.screenshot(),
        "screenshot selector": lambda: session.screenshot(selector="#b"),
        "screenshot ref": lambda: session.screenshot(ref=button),
    }


async def _signin(site: Site, session: BrowserSession) -> dict[str, str]:
    await session.goto(site.ok("/signin"))
    tree = (await session.accessibility_tree()).text
    roles = {"C": "checkbox", "S": "combobox", "Go": "button", "User": "textbox"}
    return {name: _ref(tree, role, name) for name, role in roles.items()}


async def test_a_filled_password_stops_everything_but_looking_and_leaving(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/"))
    refs = await _signin(site, session)
    await _person_types(session)
    for name, attempt in _acting(session, refs).items():
        with pytest.raises(BrowserError, match=_WAITS) as refused:
            await attempt()
        assert "santo_browser_open" in str(refused.value), name
    assert session._page is not None
    untouched = "[out.textContent, user.value, s.value, c.checked, scrollY]"
    assert await session._page.evaluate(untouched) == ["", "", "a", False, 0]
    assert (await session.accessibility_tree()).text == driver.WAITS
    assert (await session.wait()).text == driver.WAITS
    assert (await session.reload()).title == "Sign in"
    await _person_types(session)
    assert (await session.back()).title == "Home"
    assert (await session.forward()).title == "Sign in"
    await _person_types(session)
    assert (await session.goto(site.ok("/"))).title == "Home"
    assert (await session.snapshot()).title == "Home"  # usable again


async def test_an_empty_password_field_freezes_nothing(site: Site, session: BrowserSession) -> None:
    names = list(_acting(session, dict.fromkeys(("C", "S", "Go", "User"), "")))
    for name in names:
        refs = await _signin(site, session)  # fresh, as some of them change the page
        await _acting(session, refs)[name]()
    await _person_types(session)
    with pytest.raises(BrowserError, match=_WAITS):
        await session.click("#b")
    await _person_types(session, "")  # the person clears it
    await session.click("#b")


@pytest.mark.parametrize("path", ["/signin-hinted", "/signin-framed"])
async def test_a_filled_password_counts_wherever_the_page_keeps_it(
    site: Site, session: BrowserSession, path: str
) -> None:
    await session.goto(site.ok(path))
    await session.snapshot()
    assert session._page is not None
    await session._page.frames[-1].fill("#pw", "hunter2")
    with pytest.raises(BrowserError, match=_WAITS):
        await session.click("#b")


async def test_a_field_in_a_frame_outside_the_scope_is_not_looked_at(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/signin-away"))
    assert session._page is not None
    await session._page.frames[-1].fill("#pw", "hunter2")
    await session.click("#b")


# --- a page cannot keep the program busy with its passwords -----------------------------------


async def _longest_stall(task: asyncio.Task[object]) -> float:
    """How long the event loop went without turning while ``task`` ran."""
    worst, last = 0.0, time.monotonic()
    while not task.done():
        await asyncio.sleep(0.01)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


async def test_a_page_full_of_passwords_does_not_block_anything(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/many"))
    task = asyncio.ensure_future(session.accessibility_tree())
    stall = await _longest_stall(task)
    assert "secret-number" not in task.result().text  # type: ignore[attr-defined]
    assert stall < 0.5
    with pytest.raises(BrowserError, match=_WAITS):
        await session.click("#b")
    assert session._page is not None
    await session._page.evaluate(
        "() => document.querySelectorAll('input').forEach(i => i.value='')"
    )
    await session.click("#b")  # emptied, however many there are


async def test_no_script_hands_back_the_value_of_a_password_field(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/signin"))
    await _person_types(session)
    assert session._cdp is not None
    send = session._cdp.send
    answers: list[str] = []

    async def noting(method: str, params: Any = None) -> Any:
        answer = await send(method, params)
        if method.startswith("Runtime."):  # what is asked of a field, not the DOM listing
            answers.append(repr(answer))
        return answer

    session._cdp.send = noting
    with pytest.raises(BrowserError, match=_WAITS):
        await session.click("#b")
    assert answers and "hunter2" not in "".join(answers)


async def test_nothing_is_compared_with_a_password_that_was_once_there(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/signin"))
    await _person_types(session)
    await session.accessibility_tree()
    await session.goto(site.ok("/shows"))  # the site prints it: an accepted limit
    assert "Your password is hunter2" in (await session.snapshot("text=Your")).text
    assert "hunter2" in (await session.accessibility_tree()).text
    assert (await session.wait(text="hunter2", timeout_s=1)).text
    await session.goto(site.ok("/form"))
    for _ in range(2):  # no ration on typing either
        await session.type("[aria-label=Notes]", "x" * 2000)


# --- a press that may have gone elsewhere is reported -----------------------------------------

_ELSEWHERE = "may have landed elsewhere"


async def _received(session: BrowserSession) -> int:
    """How many presses reached the frame."""
    assert session._page is not None
    return int(await session._page.frames[1].locator("#in").inner_text())


def _after_the_hit_test(session: BrowserSession, script: str) -> None:
    """Run ``script`` between the next hit test and its press: the race, won every time."""
    assert session._cdp is not None
    send = session._cdp.send

    async def racing(method: str, params: Any = None) -> Any:
        answer = await send(method, params)
        if method == "DOM.getNodeForLocation":
            session._cdp.send = send
            assert session._page is not None
            await session._page.evaluate(f"() => {{ {script} }}")
            await session._page.wait_for_timeout(300)
        return answer

    session._cdp.send = racing


async def test_a_press_that_lands_in_a_frame_is_reported_and_stops_the_next_ones(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/jumps"))
    _after_the_hit_test(session, "f.style.display = 'block'")
    with pytest.raises(BrowserError, match=_ELSEWHERE):
        await session.click("#b")
    assert await _received(session) == 1  # it cannot be undone, only told
    assert session._page is not None
    await session._page.evaluate("() => { f.style.display = 'none' }")
    with pytest.raises(BrowserError, match="new santo_browser_snapshot"):
        await session.click("#b")
    tree = (await session.accessibility_tree()).text
    await session.click_ref(_ref(tree, "button", "Go"))  # a fresh look allows it again
    await session.click("#b")


@pytest.mark.parametrize("by", ["selector", "ref"])
async def test_no_press_reaches_a_flickering_frame_unreported(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/flicker"))
    reported = 0
    for _ in range(15):
        tree = (await session.accessibility_tree()).text  # a fresh look each time
        try:
            if by == "selector":
                await session.click("#b")
            else:
                await session.click_ref(_ref(tree, "button", "Go"))
        except BrowserError as error:
            reported += _ELSEWHERE in str(error)
    assert await _received(session) <= reported


# --- the same for keys ------------------------------------------------------------------------


async def test_a_key_that_lands_in_a_frame_is_reported_and_stops_the_next_presses(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/jumps"))
    await session.press_key("Tab")  # to the button
    assert session._page is not None
    await session._page.evaluate("() => { f.style.display = 'block'; b.focus() }")
    await session._page.wait_for_timeout(300)
    press = session._page.keyboard.press

    async def racing(key: str) -> None:  # the focus moves after it was checked
        session._page.keyboard.press = press  # type: ignore[union-attr]
        await session._page.frames[1].locator("#in").focus()  # type: ignore[union-attr]
        await press(key)

    session._page.keyboard.press = racing
    with pytest.raises(BrowserError, match=_ELSEWHERE):
        await session.press_key("Enter")
    assert await _received(session) == 1
    await session._page.evaluate("() => { b.focus() }")
    for attempt in (session.press_key("Tab"), session.click("#b")):
        with pytest.raises(BrowserError, match="new santo_browser_snapshot"):
            await attempt
    await session.accessibility_tree()
    await session.press_key("Tab")


@pytest.mark.parametrize("key", ["Enter", "Control+a", "Shift+Tab"])
async def test_no_key_reaches_a_frame_pulling_the_focus_unreported(
    site: Site, session: BrowserSession, key: str
) -> None:
    await session.goto(site.ok("/pulls"))
    reported = 0
    for _ in range(15):
        await session.accessibility_tree()
        try:
            await session.press_key(key)
        except BrowserError as error:
            reported += _ELSEWHERE in str(error)
    assert await _received(session) <= reported


# --- pages too large to look through, and cheap waiting ---------------------------------------


async def test_a_page_too_large_to_look_through_is_refused_quickly_and_can_be_left(
    site: Site, session: BrowserSession
) -> None:
    started = time.monotonic()
    with pytest.raises(BrowserError, match="page too large"):
        await session.goto(site.ok("/huge"))
    for attempt in (session.snapshot, session.accessibility_tree, session.screenshot):
        with pytest.raises(BrowserError, match="page too large"):
            await attempt()
    assert (await session.goto(site.ok("/"))).title == "Home"
    assert time.monotonic() - started < 15


async def test_waiting_for_a_text_does_not_look_through_the_page_each_time(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/"))
    survey = session._refs.survey
    looks: list[None] = []

    async def counting(*args: Any) -> bool:
        looks.append(None)
        return await survey(*args)

    session._refs.survey = counting  # type: ignore[method-assign]
    with pytest.raises(BrowserError, match="timed out"):
        await session.wait(text="never there", timeout_s=1)
    assert len(looks) == 1


async def test_a_password_filled_while_waiting_ends_the_wait(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/signin"))
    waiting = asyncio.ensure_future(session.wait(text="never there", timeout_s=8))
    await asyncio.sleep(1)
    await _person_types(session)
    with pytest.raises(BrowserError, match=_WAITS):
        await waiting


# --- a write that fails is not a write ----------------------------------------------------------


async def test_a_script_that_throws_is_an_error_not_a_success(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/throws"))
    with pytest.raises(BrowserError, match="could not be acted on"):
        await session.type("form", "x")
    with pytest.raises(BrowserError, match=r"refused: .*could not be acted on"):
        await session.fill([{"selector": "form", "text": "x"}])


# --- events the page makes up do not count as the press arriving ------------------------------

_MADE_UP = (
    "setInterval(() => { for (const e of [new PointerEvent('pointerdown', {bubbles: true}), "
    "new PointerEvent('pointerup', {bubbles: true}), "
    "new KeyboardEvent('keydown', {bubbles: true})]) b.dispatchEvent(e) }, 1)"
)


async def test_made_up_events_do_not_hide_a_click_that_left(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/jumps"))
    _after_the_hit_test(session, f"f.style.display = 'block'; {_MADE_UP}")
    with pytest.raises(BrowserError, match=_ELSEWHERE):
        await session.click("#b")


async def test_made_up_events_do_not_hide_a_key_that_left(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/jumps"))
    await session.press_key("Tab")  # to the button
    assert session._page is not None
    await session._page.evaluate(f"() => {{ f.style.display = 'block'; b.focus(); {_MADE_UP} }}")
    await session._page.wait_for_timeout(300)
    press = session._page.keyboard.press

    async def racing(key: str) -> None:
        assert session._page is not None
        session._page.keyboard.press = press
        await session._page.frames[1].locator("#in").focus()
        await press(key)

    session._page.keyboard.press = racing
    with pytest.raises(BrowserError, match=_ELSEWHERE):
        await session.press_key("Enter")


# --- the screenshot tool over a real page -------------------------------------------------------


async def test_the_tool_returns_the_picture_with_other_sites_in_it_and_none_when_it_refuses(
    site: Site, session: BrowserSession, db: Database, tmp_path: Path
) -> None:
    agents = AgentStore(db, tmp_path / "home")
    agents.create("alpha")
    manager = BrowserManager(agents=agents, gate=None)  # type: ignore[arg-type]  # not asked here
    manager._sessions["alpha"] = session
    registry = ToolRegistry()
    register_browser_tools(registry, manager)
    folder = agents.agent_dir("alpha") / "screenshots"

    session.is_allowed = lambda url: url_host(url) == "127.0.0.1"
    await session.goto(site.ok("/shot"))  # ends in a frame of a site that was not approved
    assert session._page is not None
    await session._page.locator("iframe").scroll_into_view_if_needed()
    result = await registry.call("alpha", "santo_browser_screenshot", {})
    assert isinstance(result, ToolResult)
    (image,) = result.images
    assert png_size(image.png) == (1280, 720)
    assert Path(image.path).read_bytes() == image.png  # noqa: ASYNC240
    assert image.path in result.text

    await session.goto(site.ok("/login"))
    await session._page.fill("#pw", "hunter2-hunter2")  # the person signs in
    with pytest.raises(ToolError, match=_WAITS):
        await registry.call("alpha", "santo_browser_screenshot", {})
    assert [str(path) for path in folder.iterdir()] == [image.path]


# --- while a password is filled in, the page is sealed ----------------------------------------


def _assert_sealed(page: PageSnapshot, url: str) -> None:
    """A fixed text and the address without what comes after it: nothing of the page."""
    assert (page.url, page.title, page.text, page.png) == (url, "", driver.WAITS, b"")


async def test_a_filled_password_seals_the_page(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/"))
    await session.goto(site.ok("/sealed?next=1#top"))
    assert session._page is not None
    await session._page.fill("#pw", "hunter2")
    bare = site.ok("/sealed")
    _assert_sealed(await session.accessibility_tree(), bare)
    _assert_sealed(await session.wait(), bare)
    assert (await session.back()).title == "Home"
    await session.forward()
    await session._page.fill("#pw", "hunter2")
    _assert_sealed(await session.accessibility_tree(), bare)
    await session._page.fill("#pw", "")
    open_again = await session.accessibility_tree()
    assert "ordinary words" in open_again.text and open_again.title == "Secret title"
    assert open_again.url.endswith("?next=1#top")


@pytest.mark.parametrize("how", ["open", "click", "read"])
async def test_a_page_that_fills_the_field_itself_is_sealed_from_the_start(
    site: Site, session: BrowserSession, how: str
) -> None:
    if how == "open":
        _assert_sealed(await session.goto(site.ok("/prefilled")), site.ok("/prefilled"))
        return
    await session.goto(site.ok("/to-prefilled"))
    if how == "click":  # the answer of the very action that got there
        _assert_sealed(await session.click("a"), site.ok("/prefilled"))
    else:  # filled between the look before the action and the reading
        send = session._refs.snapshot

        async def filling(*args: Any) -> str:
            assert session._page is not None
            await session._page.fill("#pw", "hunter2")
            return await send(*args)

        await session.goto(site.ok("/sealed"))
        session._refs.snapshot = filling  # type: ignore[method-assign]
        _assert_sealed(await session.accessibility_tree(), site.ok("/sealed"))


# --- an address is shown without what its parameters call a credential -----------------------


async def test_the_address_answered_hides_credentials_by_name(
    site: Site, session: BrowserSession
) -> None:
    page = await session.goto(site.ok("/?access_token=abc123&q=hunter2#token=xyz"))
    assert page.url == site.ok("/?access_token=[REDACTED]&q=hunter2#token=[REDACTED]")
    assert session._page is not None and "abc123" in session._page.url  # only what is shown


# --- a press that did its work is not reported as lost ----------------------------------------


@pytest.mark.parametrize("by", ["selector", "ref"])
@pytest.mark.parametrize("name", ["Buy", "Pay"])
async def test_a_button_that_redraws_itself_is_pressed_without_complaint(
    site: Site, session: BrowserSession, name: str, by: str
) -> None:
    await session.goto(site.ok("/rerender"))
    if by == "ref":
        tree = (await session.accessibility_tree()).text
        page = await session.click_ref(_ref(tree, "button", name))
    else:
        page = await session.click({"Buy": "#click", "Pay": "#down"}[name])
    assert "1" in page.text.split()


async def test_a_key_that_redraws_its_button_is_pressed_without_complaint(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/rerender"))
    assert session._page is not None
    await session._page.focus("#key")
    assert "1" in (await session.press_key("Enter")).text.split()


@pytest.mark.parametrize("by", ["click", "key"])
async def test_a_button_in_a_closed_shadow_root_is_pressed_without_complaint(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/closed"))
    ref = _ref((await session.accessibility_tree()).text, "button", "Hidden")
    page = await session.click_ref(ref)
    if by == "key":  # the click left the focus on it
        page = await session.press_key("Enter")
    assert str(1 if by == "click" else 2) in page.text.split()


async def test_a_doubtful_press_says_it_may_have_happened(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/jumps"))
    _after_the_hit_test(session, "f.style.display = 'block'")
    with pytest.raises(BrowserError, match=r"may already have happened.*do not repeat it blindly"):
        await session.click("#b")


# --- only a real navigation explains a press that nothing can confirm --------------------------


@pytest.mark.parametrize("by", ["click", "key"])
async def test_a_frame_removed_after_a_press_does_not_pass_for_a_navigation(
    site: Site, session: BrowserSession, by: str
) -> None:
    await session.goto(site.ok("/removable"))
    ref = _ref((await session.accessibility_tree()).text, "button", "Press")
    assert session._page is not None and session._cdp is not None
    page, cdp = session._page, session._cdp
    send, press = cdp.send, page.keyboard.press
    remove = "() => document.querySelector('iframe').remove()"

    async def removing(method: str, params: Any = None) -> Any:
        answer = await send(method, params)
        if method == "Input.dispatchMouseEvent" and params["type"] == "mouseReleased":
            await page.evaluate(remove)
        return answer

    async def removing_key(key: str) -> None:
        await press(key)
        await page.evaluate(remove)

    if by == "click":
        cdp.send = removing
        with pytest.raises(BrowserError, match=_ELSEWHERE):
            await session.click_ref(ref)
    else:
        await page.frames[1].focus("button")
        page.keyboard.press = removing_key
        with pytest.raises(BrowserError, match=_ELSEWHERE):
            await session.press_key("Enter")


# --- every node of every document counts, and is counted before it is fetched ------------------


@pytest.mark.parametrize("path", ["/large/frame", "/large/text", "/large/halves"])
async def test_the_size_of_a_page_is_counted_in_full_before_its_nodes_are_fetched(
    site: Site, session: BrowserSession, path: str
) -> None:
    await session.goto(site.ok("/"))
    assert session._cdp is not None
    send = session._cdp.send
    fetched: list[str] = []

    async def noting(method: str, params: Any = None) -> Any:
        if method == "DOM.getFlattenedDocument":
            fetched.append(method)
        return await send(method, params)

    session._cdp.send = noting
    with pytest.raises(BrowserError, match="page too large"):
        await session.goto(site.ok(path))
    assert not fetched


# --- the long loops really do let the program breathe ------------------------------------------


async def test_the_snapshot_of_a_long_page_yields_along_the_way(
    site: Site, session: BrowserSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await session.goto(site.ok("/paragraphs"))
    yields: list[float] = []
    snapshot = session._refs.snapshot

    async def counting(delay: float) -> None:
        yields.append(delay)
        await asyncio.sleep(delay)

    async def watched(*args: Any) -> str:
        with monkeypatch.context() as patch:
            patch.setattr(refs, "asyncio", SimpleNamespace(sleep=counting, gather=asyncio.gather))
            return await snapshot(*args)

    session._refs.snapshot = watched  # type: ignore[method-assign]
    lines = (await session.accessibility_tree()).text.splitlines()
    assert len(lines) > 400 and len(yields) >= len(lines) // 200


# --- nothing the agent wrote is said back ------------------------------------------------------

_MARKER = "zq9marker"


@pytest.mark.parametrize(
    "attempt",
    [
        lambda s: s.snapshot(f"div[{_MARKER}"),
        lambda s: s.click(f"!!{_MARKER}"),
        lambda s: s.wait(selector=f"!!{_MARKER}", timeout_s=1),
        lambda s: s.accessibility_tree(f"#{_MARKER}"),
        lambda s: s.accessibility_tree(f"<<{_MARKER}"),
        lambda s: s.click(f"#{_MARKER}"),
        lambda s: s.click_ref(_MARKER),
        lambda s: s.type_ref(_MARKER, _MARKER),
        lambda s: s.press_key(_MARKER),
        lambda s: s.fill([{"selector": f"!!{_MARKER}", "text": _MARKER}]),
        lambda s: s.fill([{"ref": _MARKER, "text": _MARKER}]),
    ],
)
async def test_an_error_names_no_selector_reference_or_text_of_the_agents(
    site: Site, session: BrowserSession, attempt: Callable[[BrowserSession], Awaitable[object]]
) -> None:
    await session.goto(site.ok("/form"))
    with pytest.raises(BrowserError) as refused:
        await attempt(session)
    assert _MARKER not in str(refused.value)


async def test_a_failed_navigation_does_not_quote_the_address(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: True
    address = "http://nope.invalid/?q=hunter2"
    with pytest.raises(BrowserError, match="ERR_NAME_NOT_RESOLVED") as failed:
        await session.goto(address)
    assert "hunter2" not in str(failed.value) and "nope.invalid" not in str(failed.value)


async def test_nodes_hidden_in_a_closed_shadow_root_count_too(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/"))
    assert session._page is not None
    await session._page.evaluate(
        """() => {
          const host = document.createElement('div');
          const root = host.attachShadow({mode: 'closed'});
          for (let i = 0; i < 1000000; i++) root.append(document.createTextNode('x'));
          document.body.append(host);
        }"""
    )
    look = asyncio.create_task(session.snapshot())
    stall = await _longest_stall(look)
    with pytest.raises(BrowserError, match="page too large"):
        await look
    assert stall < 1
    assert (await session.goto(site.ok("/"))).title == "Home"  # what is left behind does not count


async def test_a_huge_frame_outside_the_scope_costs_nothing(
    site: Site, session: BrowserSession
) -> None:
    session.is_allowed = lambda url: url_host(url) == "127.0.0.1"
    await session.goto(site.ok("/frames"))
    assert session._page is not None
    away = next(f for f in session._page.frames if "localhost" in f.url)
    await away.evaluate(
        "() => { for (let i = 0; i < 1000000; i++) document.body.append('x', new Comment()) }"
    )
    look = asyncio.create_task(session.snapshot())
    stall = await _longest_stall(look)
    await look
    assert stall < 1


# --- tabs ----------------------------------------------------------------------------------


async def _listing(session: BrowserSession) -> list[str]:
    return (await session.tabs()).text.splitlines()


def _pages(session: BrowserSession) -> list[Any]:
    assert session._browser is not None
    return list(session._browser.context.pages)


async def _until_closed(session: BrowserSession, count: int) -> None:
    """Popups that are closed go a moment after the action answered."""
    async with asyncio.timeout(5):
        while len(_pages(session)) != count:  # noqa: ASYNC110 - no event for one already gone
            await asyncio.sleep(0.05)


async def test_no_tab_is_made_in_front(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/popups"))
    assert session._browser is not None

    async def in_front() -> None:
        raise AssertionError("Playwright makes its pages in front")

    session._browser.context.new_page = in_front
    page = await session.click("#approved")
    assert page.notes == (f"a page opened a new tab t2: {site.ok('/popup')}",)
    assert (await session.tab_open(site.ok("/form"))).title == "Form"
    assert site.sent["/popup?q=1"] == "lax=1"  # guarded and cross-site all the same


async def test_two_tabs_each_keep_their_state(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/"))
    await session.type("#q", "kept here")
    opened = await session.tab_open(site.ok("/form"))
    assert (opened.title, opened.notes) == ("Form", ("now on tab t2",))
    await session.type("#name", "Ada")
    assert await _listing(session) == [
        f't1: "Home" {site.ok("/")}',
        f't2 (selected): "Form" {site.ok("/form")}',
    ]
    await session.tab_select("t1")
    assert (await session.snapshot("#echo")).text == "kept here"
    assert (await session.screenshot(selector="h1")).png
    await session.tab_select("t2")
    assert 'value="Ada"' in (await session.accessibility_tree()).text


async def test_a_reference_of_one_tab_is_refused_in_another(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/form"))
    first = _ref((await session.accessibility_tree()).text, "button", "Send")
    await session.tab_open(site.ok("/form"))
    with pytest.raises(BrowserError, match="stale or unknown reference"):
        await session.click_ref(first)
    second = _ref((await session.accessibility_tree()).text, "button", "Send")
    assert first != second
    await session.tab_select("t1")
    with pytest.raises(BrowserError, match="stale or unknown reference"):
        await session.click_ref(second)
    assert "sent" in (await session.click_ref(first)).text  # still its own


@pytest.mark.parametrize("selector", ["#approved", "#blank"])
async def test_a_popup_to_an_approved_address_becomes_a_tab(
    site: Site, session: BrowserSession, selector: str
) -> None:
    path = "/popups" if selector == "#approved" else "/"
    await session.goto(site.ok(path))
    page = await session.click(selector)
    assert page.url == site.ok(path)
    assert page.notes == (f"a page opened a new tab t2: {site.ok('/popup')}",)
    listed = await _listing(session)
    assert len(listed) == 2 and listed[1].startswith('t2: "Other" ' + site.ok("/popup"))
    assert len(_pages(session)) == 2
    assert len([hit for hit in site.hits if "/popup?" in hit or hit.endswith("/popup")]) == 1
    await session.tab_select("t2")
    assert (await session.snapshot()).text == "other page"


@pytest.mark.parametrize("selector", ["#away", "#noopener", "#redirect"])
async def test_a_popup_to_another_address_asks_nothing_of_it(
    site: Site, session: BrowserSession, selector: str
) -> None:
    blocked: list[str] = []
    session.on_popup_blocked = blocked.append
    await session.goto(site.ok("/popups"))
    page = await session.click(selector)
    assert page.url == site.ok("/popups")
    assert len(page.notes) == 1 and "was blocked: " + site.other("/popup") in page.notes[0]
    assert len(blocked) == 1 and blocked[0].startswith(site.other("/popup"))
    assert site.off_scope_hits() == []
    await _until_closed(session, 1)
    assert len(await _listing(session)) == 1


@pytest.mark.parametrize("selector", ["#empty", "#blank", "#post"])
async def test_a_popup_with_no_address_or_with_a_form_is_closed(
    site: Site, session: BrowserSession, selector: str
) -> None:
    await session.goto(site.ok("/popups"))
    page = await session.click(selector)
    assert not [note for note in page.notes if "new tab" in note]
    await _until_closed(session, 1)
    assert len(await _listing(session)) == 1
    assert not [hit for hit in site.hits if "/popup?" in hit]


async def test_a_reopened_popup_is_not_taken_for_the_person_going_there(
    site: Site, session: BrowserSession
) -> None:
    """A page chose the address, maybe in a frame of a site nobody approved."""
    await session.goto(site.ok("/popups"))
    await session.click("#approved")
    assert site.sent["/popup?q=1"] == "lax=1"
    assert site.clicked["/popup?q=1"] is None  # nor that someone clicked their way there


async def test_popups_stop_at_the_limit(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/popups"))
    for _ in range(9):
        page = await session.click("#approved")
    assert page.notes == ("popups beyond the limit of 8 tabs were closed",)
    assert session.full
    assert len(await _listing(session)) == 8
    with pytest.raises(BrowserError, match="already 8 tabs"):
        await session.tab_open(site.ok("/"))
    await _until_closed(session, 8)
    assert len([hit for hit in site.hits if "/popup?" in hit]) == 7


async def test_one_click_opens_one_popup(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/popups"))
    page = await session.click("#flood")
    assert [note for note in page.notes if "new tab" in note] == [
        f"a page opened a new tab t2: {site.ok('/popup')}"
    ]
    assert len(await _listing(session)) == 2
    assert [hit for hit in site.hits if "/popup?" in hit] == [f"127.0.0.1:{site.port}/popup?n=0"]


def _popups_asked_for(site: Site) -> list[str]:
    return [hit for hit in site.hits if "/popup?" in hit]


async def test_a_popup_nobody_clicked_for_asks_nothing(site: Site, session: BrowserSession) -> None:
    blocked: list[str] = []
    session.on_popup_blocked = blocked.append
    opened = await session.goto(site.ok("/timed"))
    await asyncio.sleep(0.5)
    notes = opened.notes + (await session.snapshot()).notes
    assert len(notes) == 1 and "without a click" in notes[0]
    assert blocked == [site.ok("/popup?by=timer")]
    assert _popups_asked_for(site) == []
    assert len(await _listing(session)) == 1


async def test_a_frame_outside_the_scope_opens_no_popup(
    site: Site, session: BrowserSession
) -> None:
    blocked: list[str] = []
    session.on_popup_blocked = blocked.append
    await session.goto(site.ok("/with-ads"))
    await asyncio.sleep(0.5)  # its timer
    assert session._page is not None
    for frame in session._page.frames[1:]:  # as the person does: the agent cannot reach them
        await frame.locator("button").click()
        await asyncio.sleep(0.5)
        await session.snapshot()  # one answer each: the two addresses differ only in the query
    assert _popups_asked_for(site) == []
    assert blocked == [site.ok("/popup?by=ad-click"), site.ok("/popup?by=boxed")]
    assert len(await _listing(session)) == 1


async def test_a_key_of_the_tools_counts_as_a_click(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/popups"))
    assert session._page is not None
    await session._page.focus("#approved")
    page = await session.press_key("Enter")
    assert page.notes == (f"a page opened a new tab t2: {site.ok('/popup')}",)


async def test_a_sealed_tab_beside_a_usable_one(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/sealed?next=1"))
    await session.tab_open(site.ok("/form"))
    await session.tab_select("t1")
    await _person_types(session)
    await session.tab_select("t2")
    assert await _listing(session) == [
        f"t1: (a password is filled in) {site.ok('/sealed')}",
        f't2 (selected): "Form" {site.ok("/form")}',
    ]
    await session.type("#name", "Ada")
    assert (await session.accessibility_tree()).text.count("hunter2") == 0
    assert (await session.screenshot()).png
    await session.tab_select("t1")
    for act in (session.snapshot, session.screenshot, lambda: session.click("button")):
        with pytest.raises(BrowserError, match="a password is filled in"):
            await act()
    for tab in ("t1", "t2"):
        with pytest.raises(BrowserError, match="a password is filled in"):
            await session.tab_close(tab)
    await _person_types(session, "")  # signed in, or gave up
    await session.tab_close("t1")
    assert len(await _listing(session)) == 1


async def test_a_stuck_tab_beside_a_usable_one(site: Site, session: BrowserSession) -> None:
    await _hang(session, site)
    await session.tab_open(site.ok("/form"))
    session.tab_s = 2
    started = time.monotonic()
    listed = await _listing(session)
    assert listed[0] == f"t1: (not answering) {site.ok('/hang')}"
    await session.type("#name", "Ada")
    await session.tab_select("t1")
    await session.tab_select("t2")
    assert (await session.snapshot()).title == "Form"
    await session.tab_close("t1")
    assert time.monotonic() - started < 15
    await _until_closed(session, 1)


async def test_a_page_cannot_close_a_tab_of_ours(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/closer"))
    await session.click("#b")
    await asyncio.sleep(2)  # Chrome closes only what a script opened, and no tab here was
    assert await _listing(session) == [f't1 (selected): "Closer" {site.ok("/closer")}']


@pytest.mark.parametrize("closed", [0, 1], ids=["background", "selected"])
async def test_a_tab_closed_from_outside_the_tools(
    site: Site, session: BrowserSession, closed: int
) -> None:
    await session.goto(site.ok("/"))
    await session.tab_open(site.ok("/form"))
    await _pages(session)[closed].close()  # as the person does, in the window
    if closed:
        with pytest.raises(BrowserError, match="the selected tab was closed"):
            await session.click("#out")
        await session.tab_select("t1")
    assert (await session.snapshot()).title == ("Home" if closed else "Form")
    assert len(await _listing(session)) == 1


async def test_a_tab_redirected_off_scope_requests_nothing(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/"))
    with pytest.raises(NavigationBlocked) as blocked:
        await session.tab_open(site.ok("/chain"))
    assert blocked.value.url == site.other("/landing")
    assert site.off_scope_hits() == []
    assert len(await _listing(session)) == 2


async def test_closing_the_last_tab_and_the_session(site: Site, session: BrowserSession) -> None:
    await session.goto(site.ok("/"))
    await session.tab_close("t1")
    assert await _listing(session) == ['t2 (selected): "" about:blank']
    assert (await session.goto(site.ok("/"))).title == "Home"


async def test_the_tabs_of_one_agent_are_not_seen_by_another(
    site: Site, tmp_path: Path, db: Database
) -> None:
    agents = AgentStore(db, tmp_path / "home")
    first, second = agents.create("alpha"), agents.create("beta")

    async def allow(*args: object, **kwargs: object) -> None:
        pass

    gate: Any = SimpleNamespace(require=allow, denies=lambda *args: False)
    channel = detect_channel()
    if channel is None:
        pytest.skip("no Chrome or Edge installed")
    manager = BrowserManager(agents=agents, gate=gate, channel=channel, headless=True)
    registry = ToolRegistry()
    register_browser_tools(registry, manager)
    try:
        await registry.call(first.id, "santo_browser_open", {"url": site.ok("/")})
        await registry.call(first.id, "santo_browser_tab_open", {"url": site.ok("/form")})
        await registry.call(second.id, "santo_browser_open", {"url": site.ok("/closer")})
        other = await registry.call(second.id, "santo_browser_tabs", {})
        assert other == f't1 (selected): "Closer" {site.ok("/closer")}'
        with pytest.raises(ToolError, match="no tab with that id"):
            await registry.call(second.id, "santo_browser_tab_select", {"id": "t2"})
    finally:
        await manager.close_all()


# --- several actions in one call --------------------------------------------------------------


@pytest.fixture
async def batched(tmp_path: Path) -> AsyncIterator[App]:
    """The whole app, with a headless browser and no Devin: gate, approvals and audit are real."""
    if detect_channel() is None:
        pytest.skip("no Chrome or Edge installed")
    devin = FakeDevin()
    core = build_core(
        tmp_path / "home",
        bridge_url="http://127.0.0.1:45678",
        provider_factory=devin.factory,
        env={},
    )
    core.browser._headless = True  # never open a visible window
    await core.start()
    agent = core.create_agent("Ana").id
    core.add_rule(agent, "allow", "Browser(domain:127.0.0.1)")
    yield App(core, devin, None, agent)  # type: ignore[arg-type]  # no fake browser here
    await core.stop()


async def test_a_batch_of_five_steps_on_a_page(site: Site, batched: App) -> None:
    text = await batched.run(
        step("open", url=site.ok("/form")),
        step("type", selector="#name", text="Ana"),
        step("select", selector="input[type=checkbox]", checked=False),
        step("click", selector="text=Send"),
        step("read", selector="#out"),
    )
    assert text.startswith("All 5 steps ran.")
    assert "  sent Ana" in text
    assert 'textbox "Name' in text.partition("snapshot of the selected tab:")[2]


async def test_a_failing_step_of_a_batch_keeps_what_came_before(site: Site, batched: App) -> None:
    text = await batched.run(
        step("open", url=site.ok("/form")),
        step("type", selector="#name", text="Ana"),
        step("click", selector="#nothing-here"),
        step("click", selector="text=Send"),
    )
    assert text.startswith("Stopped at step 3. 1 step(s) not run.")
    assert "step 1 santo_browser_open: ok" in text and "step 2 santo_browser_type: ok" in text
    assert "no element matched the selector" in text
    snapshot = text.partition("snapshot of the selected tab:")[2]
    assert "Ana" in snapshot and "sent Ana" not in snapshot  # typed, and never sent


async def test_a_batch_step_to_another_site_waits_for_the_person(site: Site, batched: App) -> None:
    call = await batched.start(
        step("open", url=site.ok("/")),
        step("click", selector="#out"),
        step("read"),
    )
    row = await batched.pending()
    assert row.detail["target"] == site.other("/landing")
    assert site.off_scope_hits() == []
    assert [(k, t) for k, t, _ in batched.trail()] == [
        ("tool.invoked", "batch"),
        ("tool.invoked", "open"),
        ("tool.returned", "open"),
        ("tool.invoked", "click"),
    ]
    batched.answer(row, approve=False)
    result, _ = await call
    assert "Stopped at step 2. 1 step(s) not run." in str(result)
    assert site.off_scope_hits() == []


async def test_a_page_sealed_in_the_middle_stops_the_batch(site: Site, batched: App) -> None:
    text = await batched.run(
        step("open", url=site.ok("/seals")),
        step("click", selector="#sign"),
        step("click", selector="#other"),
        step("read"),
    )
    assert text.startswith("Stopped at step 3. 1 step(s) not run.")
    assert _WAITS in text.partition("step 2")[2].partition("step 3")[0]
    assert "hunter2" not in text and "snapshot of the selected tab" not in text


async def test_a_reference_gone_stale_in_the_middle_stops_the_batch(
    site: Site, batched: App
) -> None:
    async def before() -> str:
        await batched.run(step("open", url=site.ok("/form")))
        return str(batched.core.audit.list(kind="tool.returned")[-2].payload["text"])

    send = _ref(await before(), "button", "Send")
    text = await batched.run(
        step("click", ref=send),
        step("reload"),
        step("click", ref=send),
        step("read"),
    )
    assert text.startswith("Stopped at step 3. 1 step(s) not run.")
    assert f"stale or unknown reference {send}" in text


async def test_the_session_says_whether_its_window_is_still_there(
    site: Site, session: BrowserSession
) -> None:
    assert not session.alive
    await session.goto(site.ok("/"))
    assert session.alive
    for page in _pages(session):
        await page.close()  # as the person does
    assert not session.alive


# --- what a site may not have -----------------------------------------------------------


# What asking answers once refused. Camera and microphone have no answer of their own here: on a
# machine where the system holds back the devices, the request never settles at all.
def _media(constraints: str) -> str:
    return (
        f"Promise.race([navigator.mediaDevices.getUserMedia({constraints})"
        ".then(() => 'granted', error => 'refused'),"
        " new Promise(done => setTimeout(() => done('refused'), 3000))])"
    )


_ASKS = {
    "geolocation": "new Promise(done => navigator.geolocation.getCurrentPosition("
    "() => done('granted'), error => done(error.code == 1 ? 'refused' : 'other'), "
    "{timeout: 3000}))",
    "camera": _media("{video: true}"),
    "microphone": _media("{audio: true}"),
    "notifications": "Notification.requestPermission().then(answer => "
    "answer == 'denied' ? 'refused' : answer)",
    "clipboard-read": "navigator.clipboard.readText()"
    ".then(() => 'granted', error => error.name == 'NotAllowedError' ? 'refused' : error.name)",
    "clipboard-write": "navigator.clipboard.writeText('x')"
    ".then(() => 'granted', error => error.name == 'NotAllowedError' ? 'refused' : error.name)",
}


@pytest.mark.parametrize("name", _ASKS)
async def test_a_site_permission_is_refused(site: Site, session: BrowserSession, name: str) -> None:
    await session.goto(site.ok("/"))
    state = f"navigator.permissions.query({{name: '{name}'}}).then(found => found.state)"
    assert await session._page.evaluate(state) == "denied"
    assert await session._page.evaluate(_ASKS[name]) == "refused"


# A page that leads elsewhere must not get the rest of a batch.


async def _drifting(site: Site, batched: App, mode: str, approved: bool) -> list[dict[str, Any]]:
    """The first steps of a batch that ends on a page about to move to another site."""
    batched.core.set_mode(batched.agent, mode)
    first: list[dict[str, Any]] = []
    if approved:  # visited: the browser goes there without asking again
        batched.core.add_rule(batched.agent, "allow", "Browser(domain:localhost)")
        first.append(step("open", url=site.other("/arrived")))
    return [*first, step("open", url=site.ok("/drifts"))]


async def _settled(call: asyncio.Task[Any], batched: App) -> str:
    """The answer of the batch; what it still asks is approved, and told apart."""
    asked = ""
    async with asyncio.timeout(60):
        while not call.done():
            for row in batched.core.approvals.pending():
                asked += f"[asked {row.title}]"
                batched.answer(row)
            await asyncio.sleep(0.05)
    result, _ = await call
    return asked + str(result)


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "unapproved"])
@pytest.mark.parametrize("mode", ["ask", "full"])
async def test_a_page_that_moved_while_a_step_waited_is_not_acted_on(
    site: Site, batched: App, mode: str, approved: bool
) -> None:
    steps = await _drifting(site, batched, mode, approved)
    batched.core.add_rule(batched.agent, "ask", "Mcp(mcp__santobot__santo_browser_type)")
    typing = step("type", selector="input", text="secret plan")
    call = await batched.start(*steps, typing, step("key", key="Enter"))
    row = await batched.pending()
    session = batched.core.browser._sessions[batched.agent]
    async with asyncio.timeout(20):
        while "drifts" in session._page.url and not session._selected.blocked:  # noqa: ASYNC110
            await asyncio.sleep(0.05)
    batched.answer(row)
    text = await _settled(call, batched)
    assert f"step {len(steps) + 1} santo_browser_type: failed" in text
    assert "moved to another site" in text and "1 step(s) not run" in text
    assert "asked" not in text  # nobody is asked to follow the page
    assert not any(hit.endswith("/typed") for hit in site.hits)


@pytest.mark.parametrize("mode", ["ask", "full"])
async def test_a_page_that_moves_while_a_step_looks_for_its_element(
    site: Site, batched: App, mode: str
) -> None:
    steps = await _drifting(site, batched, mode, approved=True)
    typing = step("type", selector="#late", text="secret plan")  # only the other site has it
    text = await _settled(await batched.start(*steps, typing, step("reload")), batched)
    assert "santo_browser_type: failed" in text and "moved to another site" in text
    assert not any(hit.endswith("/typed") for hit in site.hits)


@pytest.mark.parametrize("approved", [True, False], ids=["approved", "unapproved"])
@pytest.mark.parametrize("mode", ["ask", "full"])
async def test_a_page_that_moves_during_a_step_stops_the_batch(
    site: Site, batched: App, mode: str, approved: bool
) -> None:
    steps = await _drifting(site, batched, mode, approved)
    waiting = step("wait", text="not on any page", timeout_s=6)
    if approved:
        waiting = step("wait", selector="#late")
    typing = step("type", selector="input", text="secret plan")
    text = await _settled(await batched.start(*steps, waiting, typing), batched)
    assert "1 step(s) not run" in text and "another site" in text
    assert "santo_browser_type" not in text
    if not approved:
        assert "the action of this step may not have happened" in text
    assert not any(hit.endswith("/typed") for hit in site.hits)


@pytest.mark.parametrize("visited", [True, False])
async def test_a_step_that_leads_to_another_site_is_the_last(
    site: Site, batched: App, visited: bool
) -> None:
    batched.core.add_rule(batched.agent, "allow", "Browser(domain:localhost)")
    first = [step("open", url=site.other("/arrived"))] if visited else []
    steps = [*first, step("open", url=site.ok("/")), step("click", selector="#out")]
    text = await _settled(await batched.start(*steps, step("reload")), batched)
    assert f"Stopped after step {len(steps)}: " in text and "1 step(s) not run" in text
    assert ("may not have happened" in text) is not visited
    assert "snapshot of the selected tab" in text  # where it is now can be read


# Interfaces to the machine a site does not get: absent, in the page, its frames and its workers.
_ABSENT = {
    "WebUSB": "'usb' in navigator",
    "WebHID": "'hid' in navigator",
    "Web Serial": "'serial' in navigator",
    "Web Bluetooth": "'bluetooth' in navigator",
    "open file picker": "'showOpenFilePicker' in self",
    "save file picker": "'showSaveFilePicker' in self",
    "directory picker": "'showDirectoryPicker' in self",
    "dropped file handles": "typeof DataTransferItem == 'function'"
    " && 'getAsFileSystemHandle' in DataTransferItem.prototype",
}


async def test_the_machines_interfaces_are_not_offered_to_a_site(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/frames"))
    asks = "(() => [" + ", ".join(_ABSENT.values()) + "])()"
    new_frame = (
        "(() => { const f = document.createElement('iframe'); document.body.appendChild(f);"
        " return ['usb' in f.contentWindow.navigator,"
        " 'showOpenFilePicker' in f.contentWindow]; })()"
    )
    worker = (
        "new Promise(done => { const code = \"postMessage(['usb' in navigator,"
        " 'serial' in navigator, 'hid' in navigator])\";"
        " new Worker(URL.createObjectURL(new Blob([code]))).onmessage = e => done(e.data) })"
    )
    for frame in session._page.frames:
        assert dict(zip(_ABSENT, await frame.evaluate(asks), strict=True)) == dict.fromkeys(
            _ABSENT, False
        )
    assert await session._page.evaluate(new_frame) == [False, False]
    assert await session._page.evaluate(worker) == [False, False, False]


async def test_a_frame_of_another_site_gets_no_storage_access(
    site: Site, session: BrowserSession
) -> None:
    await session.goto(site.ok("/frames"))
    other = next(f for f in session._page.frames if f.url.startswith(site.other("")))
    ask = "document.requestStorageAccess().then(() => 'granted', error => error.name)"
    assert await other.evaluate(ask) == "NotAllowedError"  # evaluated as after a click
