from __future__ import annotations

import asyncio
import contextlib
import gc
import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from santobot.browser.driver import (
    BrowserError,
    BrowserSession,
    BrowserUnavailable,
    Launched,
    NavigationBlocked,
    clean_text,
    route_decision,
    url_host,
)
from santobot.browser.refs import References, RefError

OK = "https://ok.example/"
BAD = "https://evil.example/x"


def _allowed(url: str) -> bool:
    return url_host(url) == "ok.example"


# --- pure functions --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "host"),
    [
        ("https://Example.COM./a?b#c", "example.com"),
        ("http://127.0.0.1:8000/", "127.0.0.1"),
        ("http://[::1]:8000/", "::1"),
        ("https://user@ok.example@evil.example/", "evil.example"),
    ],
)
def test_url_host(url: str, host: str) -> None:
    assert url_host(url) == host


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "javascript:alert(1)",
        "data:text/html,hi",
        "chrome://settings",
        "about:blank",
        "view-source:https://ok.example/",
        "ftp://ok.example/",
        "ok.example",
        "http:ok.example",
        "http:///ok.example",
        "http://evil.example\\@ok.example/",
        "http://ok.example /",
        "http://ok.exa\tmple/",
        "http://%65vil.example/",
        "http://exämple.com/",
        "http://ok.example:abc/",
        "",
    ],
)
def test_url_host_rejects(url: str) -> None:
    with pytest.raises(ValueError):
        url_host(url)


@pytest.mark.parametrize(
    ("url", "navigation", "main", "decision"),
    [
        (OK, True, True, "continue"),
        (BAD, True, True, "abort"),
        (BAD, False, True, "continue"),
        (BAD, True, False, "continue"),
        ("file:///etc/passwd", True, True, "abort"),
    ],
)
def test_route_decision(url: str, navigation: bool, main: bool, decision: str) -> None:
    assert route_decision(url, navigation, main, _allowed) == decision


def test_clean_text_collapses_whitespace() -> None:
    assert clean_text("  a \t  b\u00a0c \n\n\n   d  \n") == "a b c\nd"


def test_clean_text_truncates() -> None:
    assert clean_text("x" * 20_000) == "x" * 20_000
    assert clean_text("x" * 20_001) == "x" * 20_000 + "…[truncated]"


# --- session against a fake Playwright -------------------------------------------------


class FakeError(Exception):
    pass


class Emitter:
    def __init__(self) -> None:
        self.handlers: dict[str, Callable[..., Any]] = {}

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        self.handlers[event] = handler


class FakeCdp(Emitter):
    def __init__(self) -> None:
        super().__init__()
        self.sent: list[tuple[str, Any]] = []
        self.page: FakePage | None = None
        self.info: dict[str, str] = {}  # what Chrome says of the target

    async def send(self, method: str, params: Any = None) -> Any:
        self.sent.append((method, params))
        if method.startswith("Browser."):
            return {}
        if method == "Runtime.evaluate":  # only ``location.href = "..."`` is asked here
            assert self.page is not None and set(params) == {"expression"}  # and no gesture
            await self.page._navigate(json.loads(params["expression"].partition(" = ")[2]))
        if method == "Target.createTarget":
            assert self.page is not None
            context = self.page.context
            made = await context.new_page()
            made.cdp.info = {"targetId": str(id(made))}
            context.windows.append(asyncio.ensure_future(context.handlers["page"](made)))
            return {"targetId": made.cdp.info["targetId"]}
        if method == "Target.getTargetInfo":
            return {"targetInfo": self.info}
        url = "about:blank" if self.page is None else self.page.url
        ad = {"id": "ad", "loaderId": "a", "url": BAD, "securityOrigin": BAD}
        main = {"id": "main", "loaderId": "l", "url": url, "securityOrigin": url}
        return {"frameTree": {"frame": main, "childFrames": [{"frame": ad}]}}

    async def pause(self, url: str, frame: str = "main") -> str:
        """Fire a paused document request; return how the driver answered it."""
        event = {"requestId": "r1", "frameId": frame, "request": {"url": url}}
        await self.handlers["Fetch.requestPaused"](event)
        return self.sent[-1][0]


class FakePage(Emitter):
    def __init__(self, context: FakeContext) -> None:
        super().__init__()
        self.context = context
        self.cdp = FakeCdp()
        self.cdp.page = self
        self.fronted = 0
        self.main_frame = Frame(self)
        self.url = "about:blank"
        self.text = "hello   world"
        self.closed = False
        self.redirects: dict[str, str] = {}  # requested URL -> server redirect target
        self.on_click: str | None = None
        self.visited: list[str] = []
        self.filled: list[tuple[str, str]] = []
        self.fail: str | None = None
        self.password = False  # whether the elements found are password fields

    async def _navigate(self, url: str) -> None:
        self.visited.append(url)
        if url in self.context.slow:
            await self.context.slow[url].wait()
        cdp = self.cdp
        while True:
            if await cdp.pause(url) == "Fetch.failRequest":
                self.url = "chrome-error://chromewebdata/"
                raise FakeError("net::ERR_BLOCKED_BY_CLIENT")
            if url not in self.context.redirects | self.redirects:
                self.url = url
                return
            url = (self.context.redirects | self.redirects)[url]

    async def goto(self, url: str, wait_until: str = "load") -> None:
        if url == "about:blank":
            self.url = url
            return
        if self.fail:
            raise FakeError(self.fail)
        await self._navigate(url)

    def locator(self, selector: str) -> Element:
        return Element(self, selector)

    @contextlib.asynccontextmanager
    async def expect_navigation(self, wait_until: str = "load") -> AsyncIterator[None]:
        yield

    async def title(self) -> str:
        return "Title"

    async def wait_for_timeout(self, ms: float) -> None:
        pass

    async def wait_for_load_state(self, state: str, **options: float) -> None:
        pass

    async def wait_for_url(self, url: object, **options: object) -> None:
        pass

    def set_default_timeout(self, ms: float) -> None:
        pass

    def set_default_navigation_timeout(self, ms: float) -> None:
        self.navigation_timeout = ms

    def is_closed(self) -> bool:
        return self.closed

    async def close(self, run_before_unload: bool = False) -> None:
        self.closed = True

    async def bring_to_front(self) -> None:
        self.fronted += 1


class Frame:
    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.parent_frame: Frame | None = None


class Element:
    """A locator and the element it finds, always in the main frame."""

    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector
        self.first = self

    async def element_handle(self) -> Element:
        return self

    async def owner_frame(self) -> Frame:
        return self.page.main_frame

    async def count(self) -> int:
        return 1

    async def wait_for_element_state(self, state: str) -> None:
        pass

    async def click(self) -> None:
        page = self.page
        if page.fail:
            raise FakeError(page.fail)
        if page.on_click:
            with contextlib.suppress(FakeError):  # a click does not report a failed navigation
                await page._navigate(page.on_click)

    async def inner_text(self) -> str:
        return self.page.text if self.selector == "body" else f"inside {self.selector}"


class FakeBrowser:
    def __init__(self) -> None:
        self.cdp = FakeCdp()

    async def new_browser_cdp_session(self) -> FakeCdp:
        return self.cdp


class FakeContext(Emitter):
    def __init__(self) -> None:
        super().__init__()
        self.browser = FakeBrowser()
        self.redirects: dict[str, str] = {}  # as a page's, for those not yet made
        self.windows: list[asyncio.Future[None]] = []  # page events being dealt with
        self.slow: dict[str, asyncio.Event] = {}  # URL -> when its server answers
        self.pages: list[FakePage] = [FakePage(self)]
        self.route_handler: Callable[..., Any] | None = None
        self.closed = False

    @property
    def cdp(self) -> FakeCdp:
        return self.pages[0].cdp

    async def new_page(self) -> FakePage:
        self.pages.append(FakePage(self))
        return self.pages[-1]

    async def new_cdp_session(self, page: FakePage) -> FakeCdp:
        return page.cdp

    async def add_init_script(self, script: str) -> None:
        pass

    async def route(self, pattern: str, handler: Callable[..., Any]) -> None:
        self.route_handler = handler

    async def close(self) -> None:
        self.closed = True
        for page in self.pages:
            page.closed = True


class FakeRoute:
    def __init__(
        self, url: str, frame: Frame | None, navigation: bool = True, method: str = "GET"
    ) -> None:
        self.url = url
        self.method = method
        self._frame = frame
        self._navigation = navigation
        self.request = self
        self.result = ""

    @property
    def frame(self) -> Frame:
        if self._frame is None:
            raise FakeError("frame is not available yet")
        return self._frame

    def is_navigation_request(self) -> bool:
        return self._navigation

    async def abort(self, code: str) -> None:
        self.result = "abort"

    async def continue_(self) -> None:
        self.result = "continue"


class FakeSession(BrowserSession):
    def __init__(self, profile_dir: Path) -> None:
        self.popups_blocked: list[str] = []
        super().__init__(
            profile_dir,
            channel="chrome",
            headless=True,
            is_allowed=_allowed,
            on_popup_blocked=self.popups_blocked.append,
        )
        self.sealed: set[object] = set()  # pages with a filled password
        self.stuck: set[object] = set()  # pages that answer nothing
        self.windows: list[asyncio.Future[None]] = []  # popup windows being dealt with
        self.contexts: list[FakeContext] = []
        self.stopped = 0

    def _new_refs(self) -> References:
        refs = super()._new_refs()
        refs.type_element = self._type_element  # type: ignore[method-assign]
        refs.survey = self._survey_page  # type: ignore[method-assign]
        refs.click_element = self._click_element  # type: ignore[method-assign]
        return refs

    async def _click_element(self, cdp: object, element: Element) -> None:
        await element.click()

    async def _survey_page(self, context: object, page: object, cdp: object) -> bool:
        if page in self.stuck:
            await asyncio.Event().wait()
        return page in self.sealed

    async def _type_element(self, cdp: object, element: Element, text: str) -> None:
        if element.page.password:
            raise RefError("password fields are typed by the person, not by the agent")
        element.page.filled.append((element.selector, text))

    async def _launch(self) -> Launched:
        context = FakeContext()
        self.contexts.append(context)

        async def stop() -> None:
            self.stopped += 1

        return Launched(context, stop, FakeError)

    @property
    def context(self) -> FakeContext:
        return self.contexts[-1]

    @property
    def page(self) -> FakePage:
        return self.context.pages[0]


@pytest.fixture
def session(tmp_path: Path) -> FakeSession:
    return FakeSession(tmp_path / "profile")


async def test_start_is_lazy_and_intercepts_documents(session: FakeSession) -> None:
    assert session.contexts == []
    snapshot = await session.goto(OK)
    assert (snapshot.url, snapshot.title, snapshot.text) == (OK, "Title", "hello world")
    assert session.profile_dir.is_dir()
    assert session.page.navigation_timeout == 15_000
    assert session.context.route_handler is not None
    enable = dict(session.context.cdp.sent)["Fetch.enable"]
    assert enable["patterns"][0]["resourceType"] == "Document"
    await session.goto(OK)
    assert len(session.contexts) == 1


@pytest.mark.parametrize("url", ["file:///etc/passwd", "javascript:alert(1)"])
async def test_goto_rejects_other_schemes_without_launching(session: FakeSession, url: str) -> None:
    with pytest.raises(ValueError):
        await session.goto(url)
    assert session.contexts == []


async def test_redirect_off_scope_is_blocked_and_page_blanked(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.redirects[OK + "go"] = BAD
    with pytest.raises(NavigationBlocked) as blocked:
        await session.goto(OK + "go")
    assert blocked.value.url == BAD
    assert session.page.url == "about:blank"
    assert (await session.goto(OK)).url == OK  # the block does not linger


async def test_click_off_scope_is_blocked(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.on_click = BAD
    with pytest.raises(NavigationBlocked) as blocked:
        await session.click("a")
    assert blocked.value.url == BAD
    assert session.page.url == "about:blank"


async def test_late_navigation_is_reported_by_the_next_operation_once(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    assert await session.context.cdp.pause(BAD) == "Fetch.failRequest"
    with pytest.raises(NavigationBlocked):
        await session.snapshot()
    assert (await session.snapshot()).url == "about:blank"


async def test_landing_off_scope_by_other_means_is_blocked(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.url = BAD  # e.g. restored from history without a request
    with pytest.raises(NavigationBlocked):
        await session.snapshot()


async def test_network_error_page_is_an_error(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.url = "chrome-error://chromewebdata/"
    with pytest.raises(BrowserError):
        await session.snapshot()


async def test_iframe_documents_are_let_through(session: FakeSession) -> None:
    await session.goto(OK)
    assert await session.context.cdp.pause(BAD, frame="child") == "Fetch.continueRequest"


async def test_route_handler(session: FakeSession) -> None:
    await session.goto(OK)
    handler = session.context.route_handler
    assert handler is not None
    main = session.page.main_frame
    popup = FakePage(session.context)

    async def decide(route: FakeRoute) -> str:
        await handler(route)
        return route.result

    assert await decide(FakeRoute(OK, main)) == "continue"
    assert await decide(FakeRoute(BAD, Frame(session.page))) == "continue"  # iframe
    assert await decide(FakeRoute(BAD, main, navigation=False)) == "continue"
    # Popups never navigate anywhere, allowed host or not.
    assert await decide(FakeRoute(OK, popup.main_frame)) == "abort"
    assert await decide(FakeRoute(OK, None)) == "abort"
    await session.snapshot()  # none of the above counts as a blocked navigation
    assert await decide(FakeRoute(BAD, main)) == "abort"
    with pytest.raises(NavigationBlocked):
        await session.snapshot()


async def test_popups_are_closed(session: FakeSession) -> None:
    await session.goto(OK)
    popup = await session.context.new_page()
    await session.context.handlers["page"](popup)
    assert popup.closed
    assert not session.page.closed


async def test_snapshot_selector_click_and_type(session: FakeSession) -> None:
    await session.goto(OK)
    assert (await session.snapshot("#main")).text == "inside #main"
    assert (await session.click("button")).url == OK
    await session.type("input", "abc")
    assert session.page.filled == [("input", "abc")]


async def test_password_field_is_not_filled(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.password = True
    with pytest.raises(BrowserError, match="typed by the person"):
        await session.type("input", "abc")
    assert session.page.filled == []


@pytest.mark.parametrize(
    "key",
    [
        "a",
        "A",
        "1",
        " ",
        "Space",
        "F5",
        "Insert",
        "Shift+a",
        "Alt+a",
        "Control+v",
        "Meta+c",
        "Control+x",
        "Control+w",
        "Control+k",  # kill and yank carry text from one field into another
        "Control+y",
        "Meta+y",
        "Control+z",  # undo brings text back
        "Meta+Shift+z",
        "Control+b",
        "Control+i",
        "Alt+Backspace",
        "Alt+Enter",
        "Shift+Delete",
        "Shift+Insert",
        "Hyper+Enter",
        "Control+Control+a",
        "Control+",
        "+",
        "Enter ",
    ],
)
async def test_a_key_outside_the_list_is_refused(session: FakeSession, key: str) -> None:
    with pytest.raises(BrowserError, match="key not allowed"):
        await session.press_key(key)
    assert session.contexts == []


async def test_unknown_reference_asks_for_a_new_snapshot(session: FakeSession) -> None:
    await session.goto(OK)
    for act in (session.click_ref("e1"), session.type_ref("e1", "x")):
        with pytest.raises(BrowserError, match="take a new santo_browser_snapshot"):
            await act


async def test_playwright_errors_are_mapped(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.fail = "Timeout 30000ms exceeded.\nCall log:\n  - secret detail"
    with pytest.raises(BrowserError) as error:
        await session.click("#nope")
    assert str(error.value) == "Timeout 30000ms exceeded."


async def test_close_and_relaunch(session: FakeSession) -> None:
    await session.close()  # never started: nothing to do
    await session.goto(OK)
    await session.close()
    assert session.context.closed
    assert session.stopped == 1
    await session.goto(OK)
    assert len(session.contexts) == 2


async def test_window_closed_by_the_user_is_relaunched(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.closed = True
    await session.goto(OK)
    assert len(session.contexts) == 2


async def test_missing_playwright_is_explained(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(__import__("sys").modules, "playwright.async_api", None)
    real = BrowserSession(tmp_path / "p", channel="chrome", is_allowed=_allowed)
    with pytest.raises(BrowserUnavailable, match=r"santobot\[browser\]"):
        await real.goto(OK)


async def test_launch_failure_is_explained(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    api = pytest.importorskip("playwright.async_api")
    seen: dict[str, Any] = {}

    class Chromium:
        async def launch_persistent_context(self, **kwargs: Any) -> None:
            seen.update(kwargs)
            raise api.Error("Chromium distribution 'chrome' is not found")

    class Driver:
        chromium = Chromium()
        stopped = False

        async def stop(self) -> None:
            Driver.stopped = True

    class Starter:
        async def start(self) -> Driver:
            return Driver()

    monkeypatch.setattr(api, "async_playwright", Starter)
    real = BrowserSession(tmp_path / "p", channel="chrome", headless=True, is_allowed=_allowed)
    with pytest.raises(BrowserUnavailable, match="not found"):
        await real.goto(OK)
    assert Driver.stopped
    assert seen == {
        "user_data_dir": tmp_path / "p",
        "channel": "chrome",
        "headless": True,
        "accept_downloads": False,
        "service_workers": "block",
        "chromium_sandbox": True,
        "ignore_default_args": ["--disable-popup-blocking"],  # no popup without a gesture
        "args": [
            "--disable-blink-features=WebUSB,WebHID,Serial,WebBluetooth,FileSystemAccessLocal,"
            "FileSystemAccess,FileSystemAccessGetAsFileSystemHandle"
        ],
    }


# --- what a site may not have -----------------------------------------------------------

_NEVER = (
    "geolocation",
    "camera",
    "microphone",
    "notifications",
    "clipboard-read",
    "clipboard-write",
)


async def test_every_site_permission_is_refused_at_launch(session: FakeSession) -> None:
    await session.goto(OK)
    refused = {
        params["permission"]["name"]
        for method, params in session.context.browser.cdp.sent
        if method == "Browser.setPermission" and params["setting"] == "denied"
    }
    assert set(_NEVER) <= refused


# --- forbidden URLs and cancellation ----------------------------------------------------

PANEL = "http://127.0.0.1:8765/approvals"


async def test_forbidden_url_is_blocked_outside_the_main_frame(session: FakeSession) -> None:
    session.is_forbidden = lambda url: url == PANEL
    await session.goto(OK)
    assert await session.context.cdp.pause(PANEL, frame="child") == "Fetch.failRequest"
    handler = session.context.route_handler
    assert handler is not None
    for route in (
        FakeRoute(PANEL, Frame(session.page)),  # iframe
        FakeRoute(PANEL, session.page.main_frame, navigation=False),  # fetch / image
    ):
        await handler(route)
        assert route.result == "abort"
    assert (await session.snapshot()).url == OK  # not reported as a navigation of the page


class HangingSession(FakeSession):
    """The first launch never finishes installing the guard."""

    def __init__(self, profile_dir: Path) -> None:
        super().__init__(profile_dir)
        self.hung = asyncio.Event()

    async def _launch(self) -> Launched:
        launched = await super()._launch()
        if len(self.contexts) == 1:

            async def route(pattern: str, handler: Callable[..., Any]) -> None:
                self.hung.set()
                await asyncio.Event().wait()

            launched.context.route = route
        return launched


async def test_cancelled_start_leaves_nothing_behind(tmp_path: Path) -> None:
    session = HangingSession(tmp_path / "p")
    task = asyncio.create_task(session.goto(OK))
    await session.hung.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.context.closed
    assert session.stopped == 1
    await session.goto(OK)  # a fresh, fully guarded browser
    assert len(session.contexts) == 2
    assert session.context.route_handler is not None


async def test_cancelled_launch_stops_playwright(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    api = pytest.importorskip("playwright.async_api")
    launching = asyncio.Event()

    class Chromium:
        async def launch_persistent_context(self, **kwargs: Any) -> None:
            launching.set()
            await asyncio.Event().wait()

    class Driver:
        chromium = Chromium()
        stopped = False

        async def stop(self) -> None:
            Driver.stopped = True

    class Starter:
        async def start(self) -> Driver:
            return Driver()

    monkeypatch.setattr(api, "async_playwright", Starter)
    real = BrowserSession(tmp_path / "p", channel="chrome", headless=True, is_allowed=_allowed)
    task = asyncio.create_task(real.goto(OK))
    await launching.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert Driver.stopped


# --- selectors that would test a value ------------------------------------------------------


@pytest.mark.parametrize(
    "selector",
    [
        'input[value^="h"]',
        "input[ value = x ]",
        "input[VALUE]",
        "[*|value$=z]",
        "[|value]",
        r"input[\76 alue^=h]",
        r"input[val\ue^=h]",
        "input[/**/value^=h]",
        "form:has([value*=h]) button",
        "//input[@value]",
        "//input[starts-with(@ value,'h')]",
        "xpath=//input[attribute::value='h']",
        "//input[attribute :: value]",
        "//input[@*[name()='value']='h']",
        "//input[attribute::node()='h']",
        "_react=Input[value^='h']",
        "_vue=input[name='x']",
        'input:not([a="/*"])[value^="h"]:not([a="*/"])',  # strings that look like a comment
        'xpath=//input["/*"][starts-with(@value,"h")]["*/"]',
        'input:not([a="/*"])[/**/value^="h"]',
    ],
)
async def test_a_selector_may_not_test_a_value(session: FakeSession, selector: str) -> None:
    await session.goto(OK)
    attempts = (
        session.snapshot(selector),
        session.accessibility_tree(selector),
        session.click(selector),
        session.type(selector, "x"),
        session.wait(selector=selector, timeout_s=1),
    )
    for attempt in attempts:
        with pytest.raises(BrowserError, match="may not test an element's value"):
            await attempt


@pytest.mark.parametrize(
    "selector",
    ["#value", ".value", "[data-value=x]", "[aria-valuenow]", "text=value", "//a[@href]"],
)
async def test_other_selectors_that_mention_value_are_taken(
    session: FakeSession, selector: str
) -> None:
    await session.goto(OK)
    assert (await session.snapshot(selector)).text == f"inside {selector}"


@pytest.mark.parametrize(
    "selector",
    [
        'internal:attr=["value"=h]',
        'internal:attr=[value="h"]',
        r'body >> internal:has="internal:has=\"input[\\u005cu0076alue^=h]\""',
        r'body >> internal:has="input[\u0076alue^=h]"',
        "internal:has=\"_react=X[props.value ^= 'h']\"",
        'body >> internal:and="_vue=x"',
        'internal:text="words"i',
        "*internal:role=textbox",
    ],
)
async def test_an_internal_engine_is_not_a_selector_the_agent_may_use(
    session: FakeSession, selector: str
) -> None:
    await session.goto(OK)
    for attempt in (
        session.snapshot(selector),
        session.accessibility_tree(selector),
        session.click(selector),
        session.wait(selector=selector, timeout_s=1),
    ):
        with pytest.raises(BrowserError, match="not selector syntax"):
            await attempt


# --- the error page of a blocked navigation may land after the navigation failed -------------


class LateErrorPage(FakePage):
    """As Chrome does under load, and as observed: the failed navigation returns before its
    error page is in place. A navigation started meanwhile is cut off by it and yet lands
    later, cutting off the one after."""

    pending = ""  # what is still on its way

    async def goto(self, url: str, wait_until: str = "load") -> None:
        if self.pending.startswith("chrome-error:"):
            self.url, self.pending = self.pending, url
            raise FakeError(f"interrupted by another navigation to {self.url}")
        if self.pending:
            self.url, self.pending = self.pending, ""
            if self.url != url:
                raise FakeError(f"interrupted by another navigation to {self.url}")
        try:
            await super().goto(url, wait_until)
        except FakeError:
            self.url, self.pending = "about:blank", self.url
            raise

    async def wait_for_url(self, url: object, **options: object) -> None:
        if self.pending:
            self.url, self.pending = self.pending, ""


@pytest.mark.parametrize("path", ["direct", "redirect"])
async def test_a_block_is_over_only_once_the_blank_page_is_in_place(
    session: FakeSession, path: str
) -> None:
    await session.goto(OK)
    page = session.page
    page.__class__ = LateErrorPage
    page.redirects[OK + "chain"] = BAD
    with pytest.raises(NavigationBlocked):
        await session.goto(BAD if path == "direct" else OK + "chain")
    assert page.url == "about:blank"
    assert (await session.goto(OK)).url == OK


# --- tabs ----------------------------------------------------------------------------------


async def _popup(
    session: FakeSession,
    url: str,
    method: str = "GET",
    *,
    clicked: bool = True,
    frame: str = "main",
    by: int = 0,
) -> str:
    """What a popup of the tab ``by`` looks like: the event, a navigation that has no frame yet,
    and then the window.
    """
    opened = session.context.pages[by].cdp.handlers.get("Page.windowOpen")
    if clicked and opened:
        opened({"url": url, "userGesture": True})
    handler = session.context.route_handler
    assert handler is not None
    route = FakeRoute(url, None, method=method)
    await handler(route)
    window = FakePage(session.context)
    window.cdp.info = {"url": url, "openerId": "o", "openerFrameId": frame}
    session.windows.append(asyncio.ensure_future(session.context.handlers["page"](window)))
    await asyncio.sleep(0)
    return route.result


async def _listing(session: FakeSession) -> list[str]:
    return (await session.tabs()).text.splitlines()


async def test_a_second_tab_is_guarded_and_each_keeps_its_page(session: FakeSession) -> None:
    await session.goto(OK)
    opened = await session.tab_open(OK + "two")
    assert (opened.url, opened.notes) == (OK + "two", ("now on tab t2",))
    second = session.context.pages[1]
    assert dict(second.cdp.sent)["Fetch.enable"]
    assert await second.cdp.pause(BAD) == "Fetch.failRequest"
    second.cdp.sent.clear()
    assert await _listing(session) == [
        f't1: "Title" {OK}',
        f"t2 (selected): (stopped on its way off the approved sites) {BAD}",
    ]
    await session.tab_select("t1")
    assert (await session.snapshot()).url == OK  # the other tab's block is not this one's
    assert session.context.pages[0].fronted


async def test_tab_ids_are_never_used_again(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK)
    await session.tab_close("t2")
    assert (await session.tab_open(OK)).notes == ("now on tab t3",)
    await session.close()
    await session.goto(OK)
    assert await _listing(session) == [f't4 (selected): "Title" {OK}']


async def test_an_unknown_tab_is_refused_without_quoting_it(session: FakeSession) -> None:
    await session.goto(OK)
    for act in (session.tab_select, session.tab_close):
        with pytest.raises(BrowserError, match="no tab with that id") as refused:
            await act("hunter2")
        assert "hunter2" not in str(refused.value)


async def test_tabs_are_limited_and_none_is_closed_for_another(session: FakeSession) -> None:
    await session.goto(OK)
    for _ in range(7):
        await session.tab_open(OK)
    assert session.full
    with pytest.raises(BrowserError, match="already 8 tabs"):
        await session.tab_open(OK)
    assert len(await _listing(session)) == 8
    assert not any(page.closed for page in session.context.pages)


async def test_closing_the_last_tab_leaves_a_blank_one(session: FakeSession) -> None:
    await session.goto(OK)
    result = await session.tab_close("t1")
    assert result.text == 't2 (selected): "Title" about:blank'
    assert [page.closed for page in session.context.pages] == [True, False]
    assert len(session.contexts) == 1


async def test_a_selected_tab_that_closed_is_not_replaced_behind_the_agents_back(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    session.context.pages[1].closed = True  # by its page
    for act in (session.snapshot, lambda: session.goto(OK)):
        with pytest.raises(BrowserError, match="the selected tab was closed"):
            await act()
    assert await _listing(session) == [f't1: "Title" {OK}']
    await session.tab_select("t1")
    assert (await session.snapshot()).url == OK
    assert len(session.contexts) == 1


async def test_a_popup_to_an_approved_host_becomes_a_tab(session: FakeSession) -> None:
    await session.goto(OK)
    assert await _popup(session, OK + "pop?q=1") == "abort"  # the popup itself loads nothing
    result = await session.snapshot()
    assert result.notes == (f"a page opened a new tab t2: {OK}pop",)
    assert await _listing(session) == [
        f't1 (selected): "Title" {OK}',
        f't2: "Title" {OK}pop?q=1',
    ]
    assert session.context.pages[1].visited == [OK + "pop?q=1"]
    assert (await session.snapshot()).notes == ()  # said once


async def test_a_popup_to_another_host_is_blocked_audited_and_asks_nothing(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    assert await _popup(session, BAD + "?q=1") == "abort"
    result = await session.snapshot()  # no NavigationBlocked: nothing is asked
    assert len(result.notes) == 1 and f"was blocked: {BAD};" in result.notes[0]
    assert session.popups_blocked == [BAD + "?q=1"]
    assert len(session.context.pages) == 1


async def test_a_popup_led_off_scope_by_a_redirect_is_closed(session: FakeSession) -> None:
    await session.goto(OK)
    session.context.redirects[OK + "go"] = BAD
    await _popup(session, OK + "go")
    result = await session.snapshot()
    assert f"was blocked: {BAD};" in result.notes[0]
    assert session.popups_blocked == [BAD]
    assert session.context.pages[1].closed
    assert len(await _listing(session)) == 1


async def test_a_popup_that_sends_a_form_is_closed(session: FakeSession) -> None:
    await session.goto(OK)
    await _popup(session, OK + "form", method="POST")
    assert "sends a form" in (await session.snapshot()).notes[0]
    assert len(session.context.pages) == 1


async def test_popups_cannot_flood(session: FakeSession) -> None:
    await session.goto(OK)
    for number in range(30):
        await _popup(session, f"{OK}{number}")
    for number in range(30):
        await _popup(session, f"{BAD}{number}")
    notes = (await session.snapshot()).notes
    assert len(await _listing(session)) == 8
    assert notes.count("popups beyond the limit of 8 tabs were closed") == 1
    assert len(session.popups_blocked) <= 8 and len(notes) <= 17


async def test_a_sealed_tab_shows_no_title_and_only_its_path(session: FakeSession) -> None:
    await session.goto(OK + "login?next=hunter2#f")
    await session.tab_open(OK)
    session.sealed.add(session.context.pages[0])
    assert await _listing(session) == [
        f"t1: (a password is filled in) {OK}login",
        f't2 (selected): "Title" {OK}',
    ]
    assert (await session.snapshot()).text == "hello world"  # the other tab is usable
    session.sealed.add(session.context.pages[1])
    await _popup(session, OK + "pop")
    await session.tab_select("t1")
    with pytest.raises(BrowserError, match="a password is filled in"):
        await session.click("button")


async def test_a_tab_that_left_the_approved_sites_shows_no_title(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.url = BAD + "?q=1"
    assert await _listing(session) == [f"t1 (selected): (outside the approved sites) {BAD}"]


async def test_a_tab_that_answers_nothing_does_not_hold_the_others(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    session.stuck.add(session.context.pages[0])
    session.tab_s = 0.05
    async with asyncio.timeout(2):
        assert await _listing(session) == [
            f"t1: (not answering) {OK}",
            f't2 (selected): "Title" {OK}two',
        ]
        await session.tab_close("t1")
    assert session.context.pages[0].closed


async def test_the_deadline_says_that_every_tab_is_gone(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK)
    session.stuck.add(session.context.pages[1])
    session.deadline_s = 0.05
    with pytest.raises(BrowserError, match="with all its tabs"):
        await session.snapshot()
    with pytest.raises(BrowserError, match="no tab is open"):
        await session.tabs()


async def test_tabs_are_made_in_the_background_and_only_the_agent_raises_one(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    first = session.page
    await _popup(session, OK + "pop")
    await session.snapshot()
    popup = session.context.pages[1]
    made = [params for method, params in first.cdp.sent if method == "Target.createTarget"]
    assert made == [{"url": "about:blank", "background": True}]
    assert (first.fronted, popup.fronted) == (0, 0)
    await session.tab_open(OK + "two")
    opened = session.context.pages[2]
    assert (first.fronted, popup.fronted, opened.fronted) == (0, 0, 1)
    await session.tab_select("t1")
    await session.tab_close("t3")
    assert (first.fronted, popup.fronted) == (1, 0)  # closing raises nothing


async def test_nothing_is_raised_over_a_tab_where_someone_signs_in(session: FakeSession) -> None:
    await session.goto(OK)
    session.sealed.add(session.page)  # the person may be typing there
    await session.tab_open(OK + "two")  # opened and used all the same
    second = session.context.pages[1]
    await _popup(session, OK + "pop")
    notes = (await session.snapshot()).notes
    assert notes == (f"a page opened a new tab t3: {OK}pop",)
    await session.tab_select("t2")
    assert (second.fronted, session.context.pages[2].fronted) == (0, 0)


async def test_a_tab_that_does_not_answer_may_hold_a_password(session: FakeSession) -> None:
    await session.goto(OK)
    session.stuck.add(session.page)
    session.front_s = session.tab_s = 0.05
    await session.tab_open(OK + "two")
    await session.tab_select("t2")
    assert session.context.pages[1].fronted == 0


async def test_the_tab_in_front_is_looked_at_again_just_before_another_is_raised(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    first = session.page
    looks: list[FakePage] = []

    async def survey(context: object, page: FakePage, cdp: object) -> bool:
        looks.append(page)
        return page is first and looks.count(first) > 1  # typed in meanwhile

    first_refs = session._refs
    first_refs.survey = survey  # type: ignore[method-assign]
    await session.tab_open(OK + "two")
    assert looks == [first, first]
    assert session.context.pages[1].fronted == 0


async def test_a_blocked_page_is_reopened_only_in_its_own_tab(session: FakeSession) -> None:
    await session.goto(OK)
    session.page.on_click = BAD
    with pytest.raises(NavigationBlocked) as blocked:
        await session.click("a")
    assert blocked.value.tab == "t1"
    await session.tab_open(OK + "two")
    with pytest.raises(BrowserError, match="another tab was selected"):
        await session.goto(OK, tab=blocked.value.tab)
    assert session.context.pages[1].url == OK + "two"


async def test_a_popup_that_takes_long_costs_only_the_action_that_saw_it_open(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    session.popup_s = 0.2
    session.context.slow[OK + "slow"] = asyncio.Event()
    await _popup(session, OK + "slow")
    await session.snapshot()  # the one that waits for it
    async with asyncio.timeout(0.15):
        await session.snapshot()


async def test_waiting_for_a_popup_is_not_what_closes_the_browser(session: FakeSession) -> None:
    await session.goto(OK)
    session.popup_s, session.deadline_s = 0.3, 0.2
    session.context.slow[OK + "slow"] = asyncio.Event()
    session.page.on_click = OK
    navigate = session.page._navigate

    async def opening(url: str) -> None:
        await _popup(session, OK + "slow")
        await navigate(url)

    session.page._navigate = opening  # type: ignore[method-assign]
    assert (await session.click("a")).url == OK
    assert not session.context.closed


async def test_popups_that_close_themselves_cannot_be_reopened_for_ever(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    for number in range(30):
        await _popup(session, f"{OK}{number}")
        await asyncio.sleep(0.01)
        for page in session.context.pages[1:]:
            page.closed = True
    await session.snapshot()
    assert len(session.context.pages) == 9  # the first, and as many as a window holds


async def test_addresses_a_page_chose_are_cut_short(session: FakeSession) -> None:
    await session.goto(OK)
    await _popup(session, OK + "a" * 5000)
    await _popup(session, BAD + "b" * 5000)
    notes = (await session.snapshot()).notes
    lines = await _listing(session)
    assert len(notes) == 2 and max(len(line) for line in [*notes, *lines]) < 400


async def test_a_popup_asked_for_while_closing_takes_no_place(session: FakeSession) -> None:
    await session.goto(OK)
    await session.close()
    for number in range(9):
        await _popup(session, f"{OK}{number}")
    await asyncio.sleep(0.01)
    assert not session.full


async def test_closing_a_tab_while_the_only_other_one_is_being_dropped(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    answered = session.context.slow[OK + "go"] = asyncio.Event()
    session.context.redirects[OK + "go"] = BAD
    session.popup_s = 0.01
    await _popup(session, OK + "go")
    await session.snapshot()
    first = session.page
    close = first.close

    async def slow_close(run_before_unload: bool = False) -> None:
        answered.set()  # the popup is led off scope while this one goes
        await asyncio.sleep(0.05)
        await close()

    first.close = slow_close  # type: ignore[method-assign]
    result = await session.tab_close("t1")
    assert result.text.endswith("about:blank") and "(selected)" in result.text


async def test_a_tab_being_opened_holds_its_place(session: FakeSession) -> None:
    await session.goto(OK)
    for _ in range(6):
        await session.tab_open(OK)
    send = session.page.cdp.send

    async def meanwhile(method: str, params: Any = None) -> Any:
        if method == "Target.createTarget" and len(session.context.pages) == 7:
            await _popup(session, OK + "pop")
        return await send(method, params)

    session.page.cdp.send = meanwhile  # type: ignore[method-assign]
    await session.tab_open(OK)
    await asyncio.sleep(0.01)
    assert len(await _listing(session)) == 8


class DomCdp:
    """Node ids as Chrome gives them: asking for the document again replaces them all."""

    def __init__(self) -> None:
        self.generation = 0

    async def send(self, method: str, params: Any = None) -> Any:
        await asyncio.sleep(0)
        if method == "Page.getFrameTree":
            frame = {"id": "main", "loaderId": "l", "url": OK, "securityOrigin": OK}
            return {"frameTree": {"frame": frame}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 1}
        if method == "Runtime.evaluate":
            return {"result": {"value": 1}}
        if method == "Memory.getDOMCounters":
            return {"nodes": 1}
        if method == "DOM.getDocument":
            self.generation += 1
            return {"root": {"nodeId": self.generation}}
        if method == "DOM.querySelector":
            if params["nodeId"] != self.generation:
                raise FakeError("Could not find node with given id")
            return {"nodeId": self.generation * 10}
        if method == "DOM.describeNode":
            if params["nodeId"] != self.generation * 10:
                raise FakeError("Could not find node with given id")
            return {"node": {"backendNodeId": 7}}
        assert method == "DOM.getFlattenedDocument"
        return {"nodes": [{"nodeId": 1, "backendNodeId": 7}]}


async def test_a_survey_does_not_replace_the_node_ids_a_snapshot_is_using() -> None:
    refs = References(lambda url: True)
    page: Any = type("Page", (), {"frames": [object()]})()
    for delay in range(12):  # begun at every point of the other's work
        cdp = DomCdp()

        async def snapshot_of_a_part(wait: int = delay, cdp: DomCdp = cdp) -> set[int]:
            for _ in range(wait):
                await asyncio.sleep(0)
            return await refs._subtree(cdp, "#f")

        _, found = await asyncio.gather(refs.survey(None, page, cdp), snapshot_of_a_part())
        assert found == {7}


async def test_a_look_given_up_on_leaves_no_error_unheard(session: FakeSession) -> None:
    await session.goto(OK)
    session.tab_s = 0.01

    async def late(*args: object) -> bool:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            raise RuntimeError("the page was gone by then") from None
        return False

    session._refs.survey = late  # type: ignore[method-assign]
    unheard: list[object] = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, context: unheard.append(context))
    assert "not answering" in (await session.tabs()).text
    await asyncio.sleep(0.01)
    gc.collect()
    assert unheard == []


async def test_a_tab_still_loading_is_not_the_one_selected_for_the_agent(
    session: FakeSession,
) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    session.context.slow[OK + "slow"] = asyncio.Event()
    session.popup_s = 0.01
    await _popup(session, OK + "slow")
    await session.snapshot()
    result = await session.tab_close("t2")
    assert result.text.splitlines()[0] == f't1 (selected): "Title" {OK}'


_NO_CLICK = "a popup opened without a click from a page of an approved site was blocked"


async def test_a_popup_nobody_clicked_for_is_blocked_and_audited(session: FakeSession) -> None:
    await session.goto(OK)
    # Chrome's own blocker opens no window for it: the event is all there is.
    session.page.cdp.handlers["Page.windowOpen"]({"url": OK + "pop?q=1", "userGesture": False})
    notes = (await session.snapshot()).notes
    assert notes == (f"{_NO_CLICK}: {OK}pop; open it with santo_browser_tab_open if you need it",)
    assert session.popups_blocked == [OK + "pop?q=1"]
    assert len(await _listing(session)) == 1


@pytest.mark.parametrize(
    "opened", [{"clicked": False}, {"frame": "ad"}, {"frame": "another process"}]
)
async def test_a_popup_is_reopened_only_for_a_click_on_a_page_in_scope(
    session: FakeSession, opened: dict[str, Any]
) -> None:
    await session.goto(OK)
    await _popup(session, OK + "pop", **opened)
    assert (await session.snapshot()).notes[0].startswith(_NO_CLICK)
    assert session.popups_blocked == [OK + "pop"]
    assert len(session.context.pages) == 1


async def test_a_click_opens_one_popup_tab_only(session: FakeSession) -> None:
    await session.goto(OK)
    await _popup(session, OK + "pop")
    await _popup(session, OK + "pop", clicked=False)  # the click was used
    await session.snapshot()
    assert len(await _listing(session)) == 2


async def test_no_tab_is_closed_while_a_password_is_filled_in(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    session.sealed.add(session.page)
    for tab in ("t1", "t2"):  # closing shows another: the sealed one and the rest alike
        with pytest.raises(BrowserError, match="a password is filled in"):
            await session.tab_close(tab)
    assert not any(page.closed for page in session.context.pages)
    session.sealed.clear()
    await session.tab_close("t1")


async def test_a_hung_tab_can_be_closed_while_another_is_sealed(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    first, second = session.context.pages
    session.sealed.add(first)
    session.stuck.add(second)
    session.tab_s = 0.05
    await session.tab_close("t2")
    assert (first.closed, second.closed) == (False, True)


async def test_a_hung_tab_that_had_a_password_field_is_not_closed(session: FakeSession) -> None:
    await session.goto(OK)
    await session.tab_open(OK + "two")
    session.stuck.add(session.page)
    session.tab_s = 0.05
    session._refs._secrets.add(("loader", 1))  # it had a field, and may be filled by now
    with pytest.raises(BrowserError, match="a password is filled in"):
        await session.tab_close("t2")


async def test_a_page_too_large_to_look_through_may_hold_a_password(session: FakeSession) -> None:
    await session.goto(OK)

    async def too_large(*args: object) -> bool:
        raise RefError("page too large to be looked through")

    session._refs.survey = too_large  # type: ignore[method-assign]
    await session.tab_open(OK + "two")
    await session.tab_select("t2")
    assert session.context.pages[1].fronted == 0  # nothing is raised over it
    await session.tab_close("t2")  # but it is no reason to keep every tab
