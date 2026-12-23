"""The person taking the browser over, in the installed Chrome/Edge: always windowless here."""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from browser import web as site
from browser.conftest import _channel
from browser.test_batch import App
from fakes.fake_provider import FakeDevin
from santobot.browser.downloads import Downloads
from santobot.browser.driver import (
    BrowserError,
    BrowserSession,
    BrowserUnavailable,
    url_host,
)
from santobot.core import build_core

api = pytest.importorskip("playwright.async_api")

pytestmark = site.REAL


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[App]:
    """The whole app, wanting visible windows; the suite forces each launch to be windowless."""
    _channel()
    devin = FakeDevin()
    core = build_core(
        tmp_path / "home",
        bridge_url="http://127.0.0.1:45678",
        provider_factory=devin.factory,
        env={},
    )
    await core.start()
    agent = core.create_agent("Ana").id
    core.add_rule(agent, "allow", "Browser(domain:127.0.0.1)")
    yield App(core, devin, None, agent)  # type: ignore[arg-type]  # no fake browser here
    await core.stop()


async def use(app: App, name: str, agent: str = "", **arguments: object) -> str:
    """One tool call as the bridge makes it during a turn; the answer must not be an error."""
    result, failed = await app.during_turn(
        lambda: app.core.tools.invoke(agent or app.agent, f"santo_browser_{name}", arguments)
    )
    assert not failed, result
    return str(result)


async def test_switching_hidden_and_visible_keeps_the_cookies(
    app: App, web: site.Web, asked_headless: list[bool]
) -> None:
    web.pages["/login"] = (
        200,
        {"Content-Type": "text/html", "Set-Cookie": "session=abc; Max-Age=3600"},
        b"<title>In</title>",
    )
    web.pages["/me"] = "<title>Me</title><script>document.write(document.cookie)</script>"
    await use(app, "open", url=web.ok("/login"))
    await app.core.set_browser_hidden(app.agent, True)
    assert "session=abc" in await use(app, "open", url=web.ok("/me"))
    assert asked_headless == [False, True]
    events = app.core.audit.list(agent_id=app.agent, kind="agent.browser_changed")
    assert [event.payload for event in events] == [{"hidden": True}]


# --- the session alone: what is guarded, and when ------------------------------------------------


@pytest.fixture
def session(real: BrowserSession) -> BrowserSession:
    real.windowless = True  # takes over as it is, instead of opening again to be seen
    return real


def pages(session: BrowserSession) -> list[Any]:
    """What the person has in front of them: the tests act on it as they would."""
    return list(session._browser_context().pages)


async def person_takes(session: BrowserSession) -> Any:
    session.control.hold()
    await session.take_over()
    return pages(session)[0]


async def gives_back(session: BrowserSession) -> bool:
    sealed = await session.hand_back()
    session.control.release()
    return sealed


def dialog_id(error: object) -> str:
    found = re.search(r"dialog (d[0-9]+)", str(error))
    assert found, error
    return found[1]


async def until(what: Callable[[], object], seconds: float = 10) -> None:
    async with asyncio.timeout(seconds):
        while not what():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


async def test_the_person_goes_anywhere_and_the_agent_is_not_let_in_after(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title><p>home</p>"
    web.pages["/theirs?code=MARKER"] = "<title>Theirs MARKER</title><p>MARKER</p>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await page.goto(web.other("/theirs?code=MARKER"))  # a sign-in that passes elsewhere
    assert await page.title() == "Theirs MARKER"
    await gives_back(session)
    assert [p.url for p in pages(session)] == ["about:blank"]
    seen = await session.snapshot()
    assert "MARKER" not in f"{seen}" and "handed the browser back" in f"{seen.notes}"
    for move in (session.back, session.forward):  # no way back to where the person was
        assert "MARKER" not in f"{await move()}"
    assert pages(session)[0].url == "about:blank"


async def test_a_page_still_loading_at_the_hand_back_does_not_arrive(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title>"
    web.pages["/slow"] = "<title>MARKER</title>"
    web.slow.add("/slow")
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await page.evaluate("url => location.href = url", web.other("/slow"))
    await until(lambda: f"localhost:{web.port}/slow" in web.hits)
    await gives_back(session)
    web.released.set()  # the server answers only now
    await asyncio.sleep(1)
    assert "MARKER" not in await pages(session)[0].title()
    assert "MARKER" not in f"{await session.snapshot()}"


async def test_popups_work_for_the_person_and_only_those_in_scope_are_kept(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = (
        "<title>Home</title><button id=in onclick=\"window.open('{ok}/in')\">in</button>"
        "<button id=out onclick=\"window.open('{other}/out')\">out</button>"
    )
    web.pages["/in"] = "<title>In</title>"
    web.pages["/out"] = "<title>Out</title>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    for button in ("#in", "#out"):
        async with page.context.expect_page() as popup:
            await page.click(button)
        opened = await popup.value
        await opened.wait_for_load_state()
    assert sorted([await p.title() for p in pages(session)]) == ["Home", "In", "Out"]
    await gives_back(session)
    assert [p.url for p in pages(session)] == [web.ok("/"), web.ok("/in")]
    listed = (await session.tabs()).text
    assert '"In"' in listed and "out" not in listed.lower()


async def test_no_page_is_read_while_the_person_has_it(
    session: BrowserSession, web: site.Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    web.pages["/"] = "<title>Home</title><a href=/next>next</a>"
    web.pages["/next"] = "<title>Next</title><button onclick=\"window.open('{ok}/')\">o</button>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    calls: list[str] = []
    send = api.CDPSession.send

    async def noted(self: Any, method: str, params: Any = None) -> Any:
        calls.append(method)
        return await send(self, method, params)

    monkeypatch.setattr(api.CDPSession, "send", noted)
    await page.click("a")
    async with page.context.expect_page() as popup:
        await page.click("button")
    await (await popup.value).wait_for_load_state()
    await asyncio.sleep(1)  # whatever we would do by ourselves would be done by now
    monkeypatch.setattr(api.CDPSession, "send", send)
    # Requests go on their way; nothing is asked about any page.
    assert set(calls) <= {"Fetch.continueRequest", "Fetch.failRequest"}


async def test_a_call_waits_for_the_hand_back(session: BrowserSession, web: site.Web) -> None:
    web.pages["/"] = "<title>Home</title><button onclick=\"this.textContent='done'\">go</button>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    call = asyncio.create_task(session.click("button"))
    await asyncio.sleep(0.5)
    assert not call.done() and await page.inner_text("button") == "go"
    await gives_back(session)
    assert "done" in (await call).text


async def test_a_call_gives_up_at_the_limit(session: BrowserSession, web: site.Web) -> None:
    await session.goto(web.ok("/"))
    await person_takes(session)
    session.control.limit_s = 0.3
    with pytest.raises(BrowserError, match="still has the browser"):
        await session.snapshot()


async def test_a_call_under_way_ends_before_the_person_has_it(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title>"
    await session.goto(web.ok("/"))
    call = asyncio.create_task(session.wait(text="never there", timeout_s=2))
    await asyncio.sleep(0.3)
    await person_takes(session)
    assert call.done()
    with pytest.raises(BrowserError, match="timed out"):
        await call


async def test_the_panel_stays_out_of_the_persons_reach(tmp_path: Path, web: site.Web) -> None:
    web.pages["/go"] = site.redirect("{other}/panel")
    session = BrowserSession(
        tmp_path / "p",
        channel=_channel(),
        headless=True,
        is_allowed=lambda url: url_host(url) == "127.0.0.1",
        is_forbidden=lambda url: "/panel" in url,
    )
    session.windowless = True
    try:
        await session.goto(web.ok("/"))
        page = await person_takes(session)
        for url in (web.other("/panel"), web.ok("/go")):
            with contextlib.suppress(api.Error):
                await page.goto(url)
        assert not [hit for hit in web.hits if hit.endswith("/panel")]
    finally:
        await session.close()


async def test_a_password_left_filled_in_seals_the_page_for_the_agent(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title>"
    web.pages["/login"] = "<title>Login</title><input type=password>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await page.goto(web.ok("/login"))
    await page.locator("input").press_sequentially("MARKER")
    assert await gives_back(session) is True
    seen = await session.accessibility_tree()
    assert "MARKER" not in f"{seen}" and "password is filled in" in seen.text


@pytest.mark.parametrize("opened_by_person", [True, False])
async def test_a_dialog_is_left_to_the_person_and_found_by_the_agent_after(
    session: BrowserSession, web: site.Web, opened_by_person: bool
) -> None:
    web.pages["/"] = "<title>Home</title><button onclick=\"confirm('MARKER?')\">ask</button>"
    session.dialog_s = 1.5  # ours would be dismissed well within the takeover
    await session.goto(web.ok("/"))
    page = pages(session)[0]
    pressed = None
    if not opened_by_person:
        await session.click("button")
    await person_takes(session)
    if opened_by_person:
        pressed = asyncio.create_task(page.click("button"))
    await asyncio.sleep(2.5)  # nothing of ours answers it, or times it out
    await gives_back(session)
    with pytest.raises(BrowserError, match="dialog is open") as held:
        await session.snapshot()
    # Its text is not told: what the person typed meanwhile could be in it.
    assert "MARKER" not in str(held.value) and "withheld" in str(held.value)
    assert (await session.dialog(dialog_id(held.value), False)).title == "Home"
    if pressed:
        await pressed


def downloading(tmp_path: Path) -> tuple[BrowserSession, Path, list[str]]:
    """A session with downloads; the person's own folder is one of the test's, never theirs."""
    theirs, profile, workspace = tmp_path / "theirs", tmp_path / "profile", tmp_path / "work"
    theirs.mkdir()
    workspace.mkdir()
    (profile / "Default").mkdir(parents=True)
    settings = {"default_directory": str(theirs), "prompt_for_download": False}
    (profile / "Default" / "Preferences").write_text(json.dumps({"download": settings}))
    recorded: list[str] = []
    session = BrowserSession(
        profile,
        channel=_channel(),
        headless=True,
        is_allowed=lambda url: url_host(url) == "127.0.0.1",
    )
    session.windowless = True
    session.downloads = Downloads(
        tmp_path / "partial",
        workspace=lambda: workspace,
        record=lambda kind, payload: recorded.append(f"{kind} {payload}"),
        denied=lambda path: False,
    )
    return session, theirs, recorded


async def test_what_the_person_downloads_is_theirs(tmp_path: Path, web: site.Web) -> None:
    web.pages["/"] = "<title>Home</title><a href=/file>get</a>"
    web.pages["/file"] = site.attachment(b"MARKER", "theirs-MARKER.txt")
    session, theirs, recorded = downloading(tmp_path)
    workspace = tmp_path / "work"
    downloads = session.downloads
    assert downloads is not None
    try:
        await session.goto(web.ok("/"))
        page = await person_takes(session)
        await page.click("a")
        await until(lambda: (theirs / "theirs-MARKER.txt").exists())
        await gives_back(session)
        assert (downloads.listing(), recorded, list(workspace.iterdir())) == ("", [], [])
        assert not (await session.snapshot()).notes[1:]
        await session.click("a")  # and from here on they are the agent's again
        await until(lambda: recorded)
        assert (workspace / "downloads" / "theirs-MARKER.txt").read_bytes() == b"MARKER"
        assert len(list(theirs.iterdir())) == 1
    finally:
        await session.close()


async def test_a_download_still_running_at_the_hand_back_stays_the_persons(
    tmp_path: Path, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title><a href=/file>get</a>"
    web.pages["/file"] = site.attachment(b"MARKER" * 100_000, "theirs-MARKER.txt")
    web.stalled.add("/file")  # all but the end of it
    session, theirs, recorded = downloading(tmp_path)
    try:
        await session.goto(web.ok("/"))
        page = await person_takes(session)
        await page.click("a", no_wait_after=True)
        await until(lambda: list(theirs.iterdir()))
        await gives_back(session)
        await session.snapshot()
        assert session.downloads is not None
        assert (session.downloads.listing(), recorded) == ("", [])
        assert len(list(theirs.iterdir())) == 1  # still coming, and not cancelled by us
    finally:
        await session.close()


async def test_a_hidden_browser_opens_again_to_be_seen(
    real: BrowserSession, web: site.Web, asked_headless: list[bool]
) -> None:
    web.pages["/"] = "<title>One</title>"
    web.pages["/two"] = "<title>Two</title>"
    await real.goto(web.ok("/"))
    await real.tab_open(web.ok("/two"))
    listed = (await real.tabs()).text
    real.control.hold()
    assert await real.take_over("t1") is True  # the pages were loaded again
    assert asked_headless == [True, False]
    assert [p.url for p in pages(real)] == [web.ok("/"), web.ok("/two")]
    await gives_back(real)
    assert (await real.tabs()).text == listed  # same tabs, same ids, same one selected


async def test_the_person_closing_every_window_is_noticed(
    session: BrowserSession, web: site.Web
) -> None:
    gone: list[bool] = []
    session.on_closed = lambda: gone.append(True)
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await page.close()
    await until(lambda: gone)


async def test_slow_pages_do_not_cost_the_person_the_hidden_browser(
    real: BrowserSession, web: site.Web
) -> None:
    await real.goto(web.ok("/one"))
    await real.tab_open(web.ok("/two"))
    web.slow.update(("/one", "/two"))  # by the time it is opened again
    real.load_ms, real.deadline_s = 3000, 6
    real.control.hold()
    assert await real.take_over() is True
    web.released.set()


async def test_file_choosers_are_the_persons_while_they_have_it_and_ours_again_after(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title><input type=file>"
    await session.goto(web.ok("/"))
    page = pages(session)[0]
    heard: list[object] = []
    session._tabs["t1"].cdp.on("Page.fileChooserOpened", heard.append)
    await person_takes(session)
    await page.click("input")
    await asyncio.sleep(0.5)
    assert heard == []  # not intercepted: the browser's own would show
    await gives_back(session)
    await page.click("input")
    await until(lambda: heard)


async def test_a_download_of_the_agents_goes_on_as_the_agents_during_a_takeover(
    tmp_path: Path, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title><a href=/file>get</a>"
    web.pages["/file"] = site.attachment(b"MARKER" * 100_000, "ours.txt")
    web.stalled.add("/file")
    session, theirs, recorded = downloading(tmp_path)
    release = asyncio.Event()

    async def approve(path: Path, size: int, url: str) -> str:
        await release.wait()
        return ""

    assert session.downloads is not None
    session.downloads._confirm = approve
    web.stalled.clear()
    try:
        await session.goto(web.ok("/"))
        await session.click("a")
        await person_takes(session)
        release.set()  # answered while the person has the browser
        await until(lambda: recorded)
        await gives_back(session)
        assert (tmp_path / "work" / "downloads" / "ours.txt").exists()
        assert not list(theirs.iterdir())
    finally:
        await session.close()


async def test_every_session_that_intercepts_choosers_is_switched(
    session: BrowserSession, web: site.Web
) -> None:
    """A tab may be guarded over more than one session, as its cross-site frames will be."""
    web.pages["/"] = "<title>Home</title><input type=file>"
    await session.goto(web.ok("/"))
    page, tab = pages(session)[0], session._tabs["t1"]
    other = await session._browser_context().new_cdp_session(page)
    await other.send("Page.enable")
    await other.send("Page.setInterceptFileChooserDialog", {"enabled": True})
    tab.intercepting.append(other)
    heard: list[object] = []
    other.on("Page.fileChooserOpened", heard.append)
    await person_takes(session)
    await page.click("input")
    await asyncio.sleep(0.5)
    assert heard == []
    await gives_back(session)
    await page.click("input")
    await until(lambda: heard)


async def test_frames_of_other_sites_leave_the_person_their_file_chooser(
    session: BrowserSession, web: site.Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    web.pages["/"] = "<title>Home</title><iframe src='{other}/inner'></iframe>"
    web.pages["/again"] = "<title>Again</title><iframe src='{other}/inner'></iframe>"
    web.pages["/inner"] = "<input type=file>"
    session.is_allowed = lambda url: True
    await session.goto(web.ok("/"))
    page, tab = pages(session)[0], session._tabs["t1"]
    await until(lambda: len(tab.intercepting) == 2)  # the frame has a process of its own
    sent: list[object] = []
    send = api.CDPSession.send

    async def noted(self: Any, method: str, params: Any = None) -> Any:
        if method == "Page.setInterceptFileChooserDialog":
            sent.append(params["enabled"])
        return await send(self, method, params)

    monkeypatch.setattr(api.CDPSession, "send", noted)
    await person_takes(session)
    await page.goto(web.ok("/again"))  # a frame that arrives while the person has it
    await page.frame_locator("iframe").locator("input").wait_for()
    await asyncio.sleep(0.5)
    assert sent and True not in sent
    await gives_back(session)
    heard: list[object] = []
    tab.intercepting[-1].on("Page.fileChooserOpened", heard.append)
    assert len(tab.intercepting) == 2
    await page.frame_locator("iframe").locator("input").click()
    await until(lambda: heard)


async def test_after_a_takeover_no_document_counts_as_looked_at(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await gives_back(session)
    await page.evaluate("() => setTimeout(() => alert('MARKER'), 100)")
    tab = session._tabs["t1"]
    await until(lambda: tab.dialogs.open)
    said = tab.dialogs.describe()
    assert "withheld" in said and "MARKER" not in said


async def test_a_hidden_browser_stays_hidden_after_it_could_not_be_shown(
    real: BrowserSession, web: site.Web, asked_headless: list[bool]
) -> None:
    await real.goto(web.ok("/"))
    launch = real._launch

    async def no_display() -> Any:
        raise BrowserUnavailable("no display")

    real._launch = no_display  # type: ignore[method-assign]
    real.control.hold()
    with pytest.raises(BrowserUnavailable):
        await real.take_over()
    real.control.release()
    real._launch = launch  # type: ignore[method-assign]
    await real.goto(web.ok("/"))
    assert asked_headless == [True, True]


async def test_no_page_is_changed_to_mark_what_was_typed(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = (
        "<title>Home</title><input id=a type=password autocomplete=one-time-code>"
        "<input id=b type=password>"
    )
    await session.goto(web.ok("/"))
    page = pages(session)[0]
    for field in ("#a", "#b"):
        await page.locator(field).press_sequentially("123456")
    attributes = "es => es.map(e => e.getAttribute('autocomplete'))"
    assert await page.eval_on_selector_all("input", attributes) == ["one-time-code", None]


async def test_a_blank_page_another_site_wrote_into_at_the_hand_back_is_not_kept(
    session: BrowserSession, web: site.Web, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An off-scope popup blanks its approved opener once that one was already looked at."""
    web.pages["/"] = "<title>Home</title><button onclick=\"window.open('{other}/pop')\">o</button>"
    web.pages["/pop"] = "<title>Pop</title>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    async with page.context.expect_page() as popped:
        await page.click("button")
    popup = await popped.value
    await popup.wait_for_load_state()
    reclaim = session._reclaim

    async def then_the_popup_writes(tab: Any) -> bool:
        kept = await reclaim(tab)
        if tab.page is page:
            await popup.evaluate("opener.location = 'about:blank'")
            await popup.wait_for_function("opener.location.href === 'about:blank'")
            await popup.evaluate(
                "opener.document.title = 'MARKER'; opener.document.body.textContent = 'MARKER'"
            )
        return kept

    monkeypatch.setattr(session, "_reclaim", then_the_popup_writes)
    await gives_back(session)
    seen = [await session.snapshot(), await session.tabs()]
    assert "MARKER" not in f"{seen}", seen


async def test_a_blank_page_of_another_site_is_not_read_in_ordinary_use(
    real: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Theirs</title><script>location = 'about:blank'</script>"
    real.is_allowed = lambda url: True
    await real.goto(web.other("/"))
    page = pages(real)[0]
    await page.wait_for_url("about:blank")
    await page.evaluate("document.title = 'MARKER'; document.body.textContent = 'MARKER'")
    real.is_allowed = lambda url: url_host(url) == "127.0.0.1"  # the blank one is localhost's
    listed = (await real.tabs()).text
    assert "MARKER" not in listed, listed
    with pytest.raises(BrowserError, match="another site") as refused:
        await real.snapshot()
    assert "MARKER" not in str(refused.value)
    seen = await real.snapshot()  # cleared: a blank page of our own
    assert "MARKER" not in f"{seen}" and seen.url == "about:blank"


async def test_a_blank_page_of_another_site_downloads_nothing(
    tmp_path: Path, web: site.Web
) -> None:
    web.pages["/"] = "<title>Theirs</title><script>location = 'about:blank'</script>"
    session, _, recorded = downloading(tmp_path)
    try:
        session.is_allowed = lambda url: True
        await session.goto(web.other("/"))
        page = pages(session)[0]
        await page.wait_for_url("about:blank")
        session.is_allowed = lambda url: url_host(url) == "127.0.0.1"
        await page.evaluate(
            "const a = document.createElement('a'); a.href = 'data:text/plain,x';"
            "a.download = 'x.txt'; document.body.append(a); a.click()"
        )
        await until(lambda: recorded)
        assert "browser.download_refused" in recorded[0], recorded
    finally:
        await session.close()


async def test_the_agent_hears_that_an_approved_tab_was_replaced(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title><button onclick=\"window.open('{other}/pop')\">o</button>"
    web.pages["/pop"] = "<title>Pop</title>"
    replaced = "a tab was replaced by a blank one while the browser was handed back"
    await session.goto(web.ok("/"))
    await person_takes(session)
    await gives_back(session)
    assert replaced not in f"{(await session.snapshot()).notes}"  # nothing happened to it

    await session.goto(web.ok("/"))
    page = await person_takes(session)
    async with page.context.expect_page() as popped:
        await page.click("button")
    popup = await popped.value
    await popup.wait_for_load_state()
    reclaim = session._reclaim

    async def then_it_is_sent_away(tab: Any) -> bool:
        kept = await reclaim(tab)
        if tab.page is page:
            with contextlib.suppress(api.Error):
                await popup.evaluate("url => opener.location = url", web.other("/MARKER"))
            await asyncio.sleep(0.3)
        return kept

    session._reclaim = then_it_is_sent_away  # type: ignore[method-assign]
    await gives_back(session)
    notes = f"{(await session.snapshot()).notes}"
    assert replaced in notes and "MARKER" not in notes and "localhost" not in notes


async def test_nothing_is_said_of_a_tab_the_person_left_elsewhere(
    session: BrowserSession, web: site.Web
) -> None:
    web.pages["/"] = "<title>Home</title>"
    await session.goto(web.ok("/"))
    page = await person_takes(session)
    await page.goto(web.other("/"))  # not approved: blanked, as the person was told
    await gives_back(session)
    assert "replaced" not in f"{(await session.snapshot()).notes}"
