"""One Chromium window per agent, confined to the hosts its owner approved.

Playwright drives the installed Edge/Chrome. Only **top-level documents** of the single page are
scoped when loading: sub-resources and iframes are let through. Reading and acting are scoped
too: a frame outside the approved hosts is loaded, but nothing is read from it or sent to it.

Playwright's ``route`` does not see server redirects, so every document request of the page is
also paused through CDP ``Fetch``, which does see each hop before it is sent. ``route`` stays
to stop popups from loading anything.

``is_forbidden`` URLs (the SantoBot panel itself) are refused for any request, iframes included.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit

from santobot.browser.refs import TYPED_BY_PERSON, References, RefError
from santobot.paths import ensure_private_dir

_MAX_TEXT = 20_000
_NAVIGATION_TIMEOUT_MS = 30_000
_ACTION_TIMEOUT_MS = 10_000
# Everything one action may take, a whole ``fill`` included: it holds the agent's page meanwhile.
_DEADLINE_S = 30.0
_STOP_S = 5.0  # for a cancelled action to unwind, and for the browser to close
_CLOSED = "the browser was closed"
_HOST = re.compile(r"[a-z0-9._-]+|[0-9a-f]*:[0-9a-f:.]+")
_T = TypeVar("_T")
_POLL_MS = 100
_DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
# No key here inserts text, so typing only happens where the field has been checked.
_KEYS = frozenset(
    (
        *("Enter", "Tab", "Escape", "Backspace", "Delete"),
        *("ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown"),
    )
)
_MODIFIERS = frozenset(("Alt", "Control", "Meta", "Shift"))
_SHORTCUTS = frozenset("abiksyz")  # with Control or Meta; nothing that reaches the clipboard
_OUTSIDE = "a frame outside the approved sites"
# What makes a Playwright selector step into a frame: the engine behind ``frame_locator`` (and
# ``any-frame``), and the references of an aria snapshot. Refusing by the answer, once resolved,
# would still tell whether something matched in there.
_ENTERS_FRAMES = ("internal:control", "aria-ref")
_NO_FRAMES = (
    "a selector does not reach into a frame: take a santo_browser_snapshot and use the "
    "element's reference"
)
# The field Playwright's fill acts on when given ``element``: it follows a label to its field.
_FIELD_OF = """const fieldOf = element => {
  let field = element;
  if (!field.matches('input, textarea, select') && !field.isContentEditable)
    field = field.closest('button, [role=button], [role=checkbox], [role=radio]') || field;
  const own = 'a, input, textarea, button, select, option, optgroup, '
    + '[role=link], [role=button], [role=checkbox], [role=radio]';
  if (!field.matches(own) && !field.isContentEditable)
    field = field.closest('label')?.control || field;
  return field;
};"""
# Whether filling would type a password; some pages turn a field into a password one on focus.
_REFUSES_TYPING = (
    "element => {"
    + _FIELD_OF
    + """
  const field = fieldOf(element);
  const password = node => node?.tagName === 'INPUT' && node.type === 'password';
  if (password(field)) return true;
  field.focus();
  let focused = field.ownerDocument.activeElement;
  while (focused?.shadowRoot?.activeElement) focused = focused.shadowRoot.activeElement;
  return password(field) || password(focused);
}"""
)
# What a filled field holds; nothing of a password field is ever returned.
_HELD = (
    "element => {"
    + _FIELD_OF
    + """
  const field = fieldOf(element);
  if (field.tagName === 'INPUT' && field.type === 'password') return null;
  return field.value ?? field.innerText;
}"""
)
_MAX_HELD = 500
# Where the document of an <iframe> starts, from the corner of its border box.
_CONTENT_OFFSET = """frame => {
  const style = getComputedStyle(frame);
  return ['Left', 'Top'].map(side =>
    parseFloat(style['border' + side + 'Width']) + parseFloat(style['padding' + side]));
}"""


class BrowserUnavailable(Exception):
    """No browser can be driven; the message (PT-BR) says how to fix it."""


class BrowserError(Exception):
    """A browser operation failed (timeout, selector, network...)."""


class NavigationBlocked(Exception):
    """A redirect or click tried to take the page to a host that was not approved."""

    def __init__(self, url: str) -> None:
        super().__init__(f"navigation blocked: {url}")
        self.url = url


@dataclass(frozen=True)
class PageSnapshot:
    url: str
    title: str
    text: str
    png: bytes = b""  # only filled by ``screenshot``


@dataclass
class Launched:
    """What a started browser gives the session: the seam that tests replace."""

    context: Any
    stop: Callable[[], Awaitable[None]]
    error: type[Exception]


def url_host(url: str) -> str:
    """Host of a navigable URL; ``ValueError`` for anything a browser might read differently."""
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in url):
        raise ValueError(f"URL com espaços ou caracteres inválidos: {url!r}")
    parts = urlsplit(url)
    _ = parts.port  # raises ValueError on a malformed port
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme not in ("http", "https") or not parts.netloc.isascii():
        raise ValueError(f"URL não permitida (só http/https, host em ASCII/punycode): {url!r}")
    if not _HOST.fullmatch(host):
        raise ValueError(f"URL sem host válido: {url!r}")
    return host


def route_decision(
    url: str, is_navigation: bool, is_main_frame: bool, is_allowed: Callable[[str], bool]
) -> str:
    """``"abort"`` for a top-level navigation out of scope, ``"continue"`` otherwise."""
    if not (is_navigation and is_main_frame):
        return "continue"
    try:
        url_host(url)
    except ValueError:
        return "abort"
    return "continue" if is_allowed(url) else "abort"


def clean_text(text: str) -> str:
    """Collapse runs of whitespace (keeping line breaks) and cap the size."""
    lines = (" ".join(line.split()) for line in text.splitlines())
    text = "\n".join(line for line in lines if line)
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + "…[truncated]"


def _overlap(box: Mapping[str, float] | None, area: Mapping[str, float]) -> dict[str, float] | None:
    """The part of ``box`` inside ``area``, both as Playwright boxes; ``None`` if there is none."""
    if box is None:
        return None
    x, y = max(box["x"], area["x"]), max(box["y"], area["y"])
    width = min(box["x"] + box["width"], area["x"] + area["width"]) - x
    height = min(box["y"] + box["height"], area["y"] + area["height"]) - y
    if width <= 0 or height <= 0:
        return None
    return {"x": x, "y": y, "width": width, "height": height}


def _locate(page: Any, selector: str) -> Any:
    """A locator for ``selector``, refused unresolved if it could leave the top document."""
    if any(step in selector for step in _ENTERS_FRAMES):
        raise BrowserError(_NO_FRAMES)
    return page.locator(selector)


async def _bounded(operation: Awaitable[_T]) -> _T:
    """Raw CDP calls have no timeout of their own."""
    return await asyncio.wait_for(operation, _ACTION_TIMEOUT_MS / 1000)


class BrowserSession:
    """Lazily started browser with a persistent profile of its own."""

    settle_ms = 500  # time for a click or script to start a navigation
    deadline_s = _DEADLINE_S

    def __init__(
        self,
        profile_dir: Path,
        *,
        channel: str,
        headless: bool = False,
        is_allowed: Callable[[str], bool],
        is_forbidden: Callable[[str], bool] = lambda url: False,
    ) -> None:
        self.profile_dir = profile_dir
        self.channel = channel
        self.headless = headless
        self.is_allowed = is_allowed
        self.is_forbidden = is_forbidden
        self._lock = asyncio.Lock()
        self._running: asyncio.Future[PageSnapshot] | None = None  # the action holding the lock
        self._closes = 0  # how many times ``close`` was called: queued actions give up
        self._browser: Launched | None = None
        self._page: Any = None
        self._blocked: str | None = None
        self._cdp: Any = None
        self._refs = References(self._frame_allowed)

    async def goto(self, url: str) -> PageSnapshot:
        url_host(url)
        return await self._locked(lambda page: page.goto(url), fresh=True)

    async def snapshot(self, selector: str | None = None) -> PageSnapshot:
        """Visible text of the page, or of the first element matching ``selector``."""
        return await self._locked(None, selector)

    async def accessibility_tree(self, selector: str | None = None) -> PageSnapshot:
        """Accessibility tree of the page, or of the first element matching a CSS selector.

        Its references replace those of any earlier snapshot.
        """
        return await self._locked(
            read=lambda page: _bounded(
                self._refs.snapshot(self._browser_context(), page, self._cdp, selector)
            )
        )

    async def click_ref(self, ref: str) -> PageSnapshot:
        return await self._locked(lambda page: _bounded(self._refs.click(ref)))

    async def type_ref(self, ref: str, text: str) -> PageSnapshot:
        return await self._locked(lambda page: _bounded(self._refs.type(ref, text)))

    async def click(self, selector: str) -> PageSnapshot:
        return await self._locked(lambda page: self._on_element(page, selector, "click"))

    async def type(self, selector: str, text: str) -> PageSnapshot:
        return await self._locked(lambda page: self._fill(page, selector, text))

    async def back(self) -> PageSnapshot:
        return await self._move(lambda page: page.go_back())

    async def forward(self) -> PageSnapshot:
        return await self._move(lambda page: page.go_forward())

    async def reload(self) -> PageSnapshot:
        return await self._move(lambda page: page.reload())

    async def wait(
        self, *, text: str = "", ref: str = "", selector: str = "", timeout_s: float = 10
    ) -> PageSnapshot:
        """Wait for a visible text or element, or else for the page to finish loading."""

        async def read(page: Any) -> str:
            waiting = self._appears(page, text, ref, selector)
            try:
                await asyncio.wait_for(waiting, timeout_s)
            except TimeoutError:
                await self._check_scope()
                what = f"the text {text!r}" if text else ref or selector or "the page to load"
                raise BrowserError(f"timed out after {timeout_s:g} s waiting for {what}") from None
            return clean_text(await self._on_element(page, "body", "inner_text"))

        return await self._locked(read=read)

    async def scroll(
        self, direction: str, amount: int, *, ref: str = "", selector: str = ""
    ) -> PageSnapshot:
        """Scroll the page, or an element, by ``amount`` CSS pixels."""
        x, y = _DIRECTIONS[direction]
        by = [x * amount, y * amount]

        async def act(page: Any) -> None:
            if ref:
                await _bounded(self._refs.scroll(ref, *by))
            elif selector:
                element = await self._element(page, selector)
                script = "(e, [left, top]) => e.scrollBy({left, top, behavior: 'instant'})"
                await _bounded(element.evaluate(script, by))
            else:
                script = "([left, top]) => window.scrollBy({left, top, behavior: 'instant'})"
                await _bounded(page.evaluate(script, by))

        return await self._locked(act)

    async def press_key(self, key: str) -> PageSnapshot:
        """Press one key of the allowed list, on whatever has the focus."""
        *modifiers, name = key.split("+")
        held = set(modifiers)
        known = len(held) == len(modifiers) and held <= _MODIFIERS
        shortcut = name in _SHORTCUTS and bool(held & {"Control", "Meta"})
        cuts = name == "Delete" and "Shift" in held
        if not known or not (name in _KEYS or shortcut) or cuts:
            raise BrowserError(f"key not allowed: {key!r}")

        async def act(page: Any) -> None:
            await self._check_focus(page)
            await _bounded(page.keyboard.press(key))

        return await self._locked(act)

    async def select(
        self,
        *,
        ref: str = "",
        selector: str = "",
        value: str | None = None,
        label: str | None = None,
        checked: bool | None = None,
    ) -> PageSnapshot:
        """Choose an option of a list, or else set a checkbox or radio button."""

        async def act(page: Any) -> None:
            if ref and checked is not None:
                await _bounded(self._refs.set_checked(ref, checked))
            elif ref:
                wanted = label if value is None else value
                assert wanted is not None
                await _bounded(self._refs.select(ref, wanted, by_label=value is None))
            elif checked is not None:
                await (await self._element(page, selector)).set_checked(checked)
            else:
                option = {"label": label} if value is None else {"value": value}
                await (await self._element(page, selector)).select_option(**option)

        return await self._locked(act)

    async def fill(self, fields: Sequence[Mapping[str, str]]) -> PageSnapshot:
        """Type into several fields in order; the text returned says what each one holds.

        Stops at the first field that fails, with a ``BrowserError`` that also says it.
        """
        filled: list[tuple[str, Callable[[], Awaitable[Any]]]] = []
        failure = ""

        async def act(page: Any) -> None:
            nonlocal failure
            assert self._browser is not None
            for number, field in enumerate(fields, 1):
                await self._check_scope()  # the previous field may have moved the page
                ref, selector = field.get("ref", ""), field.get("selector", "")
                name = f"ref {ref}" if ref else f"selector {json.dumps(selector)}"
                try:
                    if ref:
                        held = await _bounded(self._refs.type(ref, field["text"]))
                    else:
                        element = await self._fill(page, selector, field["text"])
                        held = partial(element.evaluate, _HELD)
                except (self._browser.error, RefError, BrowserError, TimeoutError) as error:
                    reason = str(error).partition("\n")[0] or "the page did not answer in time"
                    failure = f"stopped at field {number} ({name}): {reason}"
                    return
                filled.append((name, held))

        async def report(page: Any) -> str:
            assert self._browser is not None
            lines = []
            for number, (name, held) in enumerate(filled, 1):
                try:
                    value = await _bounded(held())
                except (self._browser.error, TimeoutError):
                    shown = "(no longer on the page)"
                else:
                    if value is None:
                        shown = "(password field: not shown)"
                    else:
                        cut = "…" if len(value) > _MAX_HELD else ""
                        shown = json.dumps(value[:_MAX_HELD] + cut, ensure_ascii=False)
                lines.append(f"{number}. {name}: {shown}")
            if failure:
                earlier = "\n".join(["Filled before it:", *lines]) if lines else "Nothing filled."
                raise BrowserError(f"{failure}\n{earlier}")
            return "\n".join(lines)

        return await self._locked(act, read=report)

    async def screenshot(self, *, ref: str = "", selector: str = "") -> PageSnapshot:
        """PNG of the visible area, or of the visible part of one element, in CSS pixels.

        Refused if a frame outside the approved sites would be in the picture.
        """
        png = b""

        async def read(page: Any) -> str:
            nonlocal png
            view = page.viewport_size
            box: dict[str, float] | None = {"x": 0, "y": 0, **view}
            if ref:
                box = await _bounded(self._refs.box(ref))
            elif selector:
                element = await self._element(page, selector)
                await element.scroll_into_view_if_needed()
                box = await self._box(page, element)
            area = _overlap(box, {"x": 0, "y": 0, **view})
            if area is None:
                raise BrowserError("the element is not visible on the page")
            await self._check_picture(page, area)
            png = await page.screenshot(clip=area, scale="css")
            await self._check_picture(page, area)  # a frame may have arrived or moved meanwhile
            return ""

        snapshot = await self._locked(read=read)
        return replace(snapshot, png=png)

    async def close(self) -> None:
        """Shut the browser down, giving up on whatever action is using it."""
        self._closes += 1
        if self._running is not None:
            self._running.cancel()
        try:
            await asyncio.wait_for(self._lock.acquire(), _STOP_S)
        except TimeoutError:  # the action would not let go: close under its feet
            await self._shutdown()
            return
        try:
            await self._shutdown()
        finally:
            self._lock.release()

    # --- internals -------------------------------------------------------------------------

    async def _move(self, move: Callable[[Any], Awaitable[object]]) -> PageSnapshot:
        """Move through history or reload, like any other navigation."""

        async def act(page: Any) -> None:
            assert self._browser is not None
            try:
                await move(page)
            except self._browser.error:
                # The error page of an aborted move lands late: blanking must come after it.
                await page.wait_for_timeout(self.settle_ms)
                raise

        return await self._locked(act)

    async def _locked(
        self,
        act: Callable[[Any], Awaitable[object]] | None = None,
        selector: str | None = None,
        *,
        read: Callable[[Any], Awaitable[str]] | None = None,
        fresh: bool = False,
    ) -> PageSnapshot:
        """``_run`` as the only action on the page, and only until the deadline.

        A page in an endless loop answers nothing, and many calls have no timeout of their own:
        past the deadline the browser is closed. ``fresh`` forgets an earlier blocked navigation.
        """

        async def action() -> PageSnapshot:
            await self._ensure_page()
            if fresh:
                self._blocked = None
            return await self._run(act, selector, read=read)

        closes = self._closes
        async with self._lock:
            if closes != self._closes:
                raise BrowserError(_CLOSED)
            task = self._running = asyncio.ensure_future(action())
            try:
                done, _ = await asyncio.wait({task}, timeout=self.deadline_s)
            finally:
                self._running = None
                if not task.done():
                    task.cancel()
                    await asyncio.wait({task}, timeout=_STOP_S)
            if not done:
                await self._shutdown()
                raise BrowserError(
                    f"the action did not finish within {self.deadline_s:g} s: "
                    f"{_CLOSED}, open the page again"
                )
            if task.cancelled():
                raise BrowserError(_CLOSED)
            return task.result()

    async def _appears(self, page: Any, text: str, ref: str, selector: str) -> None:
        """Return once what is awaited is there, or a blocked navigation ends the wait."""
        assert self._browser is not None
        wanted = " ".join(text.split())
        if selector:
            await _locate(page, selector).count()  # a malformed selector fails at once
        while self._blocked is None:
            try:
                if ref:
                    found = await self._refs.visible(ref)
                elif selector:
                    found = bool(await _locate(page, selector).count()) and bool(
                        await self._on_element(page, selector, "is_visible")
                    )
                elif text:
                    shown = await self._on_element(page, "body", "inner_text")
                    found = wanted in " ".join(shown.split())
                else:
                    await page.wait_for_load_state("load")
                    found = True
            except self._browser.error:
                found = False  # the page changed under our feet
            if found:
                return
            await page.wait_for_timeout(_POLL_MS)

    async def _run(
        self,
        act: Callable[[Any], Awaitable[object]] | None,
        selector: str | None = None,
        *,
        read: Callable[[Any], Awaitable[str]] | None = None,
    ) -> PageSnapshot:
        """Act on the page, then read it, turning any scope violation into an exception."""
        assert self._browser is not None
        page = self._page
        try:
            await self._check_scope()  # something may have navigated since the last call
            if act is not None:
                await act(page)
                await page.wait_for_timeout(self.settle_ms)
                await page.wait_for_load_state("load")
                await self._check_scope()
            if read is None:
                text = clean_text(await self._on_element(page, selector or "body", "inner_text"))
            else:
                text = await read(page)
            title = await page.title()
            await self._check_scope()
        except self._browser.error as error:
            await self._check_scope()  # an aborted navigation surfaces as a Playwright error
            # First line only: the call log that follows can quote page content.
            raise BrowserError(str(error).partition("\n")[0]) from error
        except RefError as error:
            raise BrowserError(str(error)) from error
        except TimeoutError as error:
            raise BrowserError("the page did not answer in time") from error
        return PageSnapshot(page.url, title, text)

    async def _check_scope(self) -> None:
        url = self._blocked
        if url is None:
            url = str(self._page.url)
            if url == "about:blank":
                return
            if url.startswith("chrome-error:"):
                await self._blank()
                raise BrowserError("a página não pôde ser carregada")
            if route_decision(url, True, True, self.is_allowed) == "continue":
                return
        self._blocked = None
        await self._blank()
        raise NavigationBlocked(url)

    async def _fill(self, page: Any, selector: str, text: str) -> Any:
        element = await self._element(page, selector)
        if await _bounded(element.evaluate(_REFUSES_TYPING)):
            raise BrowserError(TYPED_BY_PERSON)
        await element.fill(text)
        return element

    async def _check_focus(self, page: Any) -> None:
        """Keys go to whatever has the focus, which may be inside a frame."""
        for frame in page.frames:
            parent = frame.parent_frame
            # Only asked of documents inside the scope: nothing is read from the others.
            if parent is None or self._outside(page, parent) or not self._outside(page, frame):
                continue
            element = await frame.frame_element()
            script = "element => element.getRootNode().activeElement === element"
            if await _bounded(element.evaluate(script)):
                raise BrowserError(f"the focus is in {_OUTSIDE}")

    async def _check_picture(self, page: Any, area: dict[str, float]) -> None:
        """Pixels of a frame outside the scope would be read as much as its text."""
        for frame in page.frames:
            if not self._outside(page, frame):
                continue
            element = await frame.frame_element()
            shown = _overlap(await self._box(page, element), area)
            if shown and shown["width"] > 1 and shown["height"] > 1:  # tracking pixels show nothing
                raise BrowserError(f"the picture would include {_OUTSIDE}")

    async def _box(self, page: Any, element: Any) -> dict[str, float] | None:
        """``element.bounding_box()``, put right for elements in another process's frames.

        Playwright leaves out the border and padding of each ``<iframe>`` whose document runs
        in a process of its own.
        """
        box: dict[str, float] | None = await element.bounding_box()
        frame = await element.owner_frame()
        while box is not None and frame is not page.main_frame:
            try:
                session = await self._browser_context().new_cdp_session(frame)
            except Exception:  # noqa: S110 - same process as its parent: already right
                pass
            else:
                await session.detach()
                owner = await frame.frame_element()
                left, top = await _bounded(owner.evaluate(_CONTENT_OFFSET))
                box = {**box, "x": box["x"] + left, "y": box["y"] + top}
            frame = frame.parent_frame
        return box

    def _outside(self, page: Any, frame: Any) -> bool:
        """Whether ``frame``, or one it sits in, is outside the approved sites."""
        while frame is not None and frame is not page.main_frame:
            # about:blank and srcdoc have no address of their own: the parent's counts.
            if not frame.url.startswith("about:") and not self._frame_allowed(frame.url):
                return True
            frame = frame.parent_frame
        return False

    async def _on_element(self, page: Any, selector: str, method: str, *arguments: str) -> Any:
        """Call ``method`` on the first match of ``selector``."""
        return await getattr(await self._element(page, selector), method)(*arguments)

    async def _element(self, page: Any, selector: str) -> Any:
        """The first match of ``selector``, which is always in the top document.

        The element is found once, checked, and then that same element is used.
        """
        element = await _locate(page, selector).first.element_handle()
        if await element.owner_frame() is not page.main_frame:  # a way in we do not know of
            raise BrowserError(_NO_FRAMES)
        return element

    def _browser_context(self) -> Any:
        assert self._browser is not None
        return self._browser.context

    def _frame_allowed(self, url: str) -> bool:
        """Whether a frame's content may be read: same scope as a top-level navigation."""
        scoped = route_decision(url, True, True, self.is_allowed) == "continue"
        return scoped and not self.is_forbidden(url)

    async def _blank(self) -> None:
        assert self._browser is not None
        with contextlib.suppress(self._browser.error):
            await self._page.goto("about:blank")

    async def _ensure_page(self) -> None:
        if self._page is not None and not self._page.is_closed():
            return
        await self._shutdown()  # the user may have closed the window
        ensure_private_dir(self.profile_dir)
        browser = await self._launch()
        self._browser = browser
        try:
            context = browser.context
            page = context.pages[0] if context.pages else await context.new_page()
            page.set_default_timeout(_ACTION_TIMEOUT_MS)
            page.set_default_navigation_timeout(_NAVIGATION_TIMEOUT_MS)
            await self._guard(context, page)

            def on_navigated(frame: Any) -> None:
                if frame is page.main_frame:
                    self._refs.clear()  # also same-document navigations (history, hash)

            page.on("framenavigated", on_navigated)
            self._page = page  # only a fully guarded page is ever reused
        except browser.error as error:
            await self._shutdown()
            raise BrowserError(str(error).partition("\n")[0]) from error
        except BaseException:  # cancelled half-way: an unguarded browser must not survive
            await self._shutdown()
            raise

    async def _launch(self) -> Launched:
        try:
            from playwright.async_api import Error, async_playwright
        except ImportError as error:
            raise BrowserUnavailable(
                "Navegador indisponível: instale o extra com `pip install santobot[browser]`."
            ) from error
        playwright = await async_playwright().start()
        try:
            context = await playwright.chromium.launch_persistent_context(
                user_data_dir=self.profile_dir,
                channel=self.channel,
                headless=self.headless,
                accept_downloads=False,
                service_workers="block",  # they would answer requests behind our back
                chromium_sandbox=True,  # Playwright turns it off by default
            )
        except Error as error:
            await playwright.stop()
            reason = str(error).partition("\n")[0]
            raise BrowserUnavailable(
                f"Não foi possível abrir o navegador ({self.channel}). Verifique se o Microsoft "
                f"Edge ou o Google Chrome está instalado e sem outra instância usando o perfil "
                f"do agente. Detalhe: {reason}"
            ) from error
        except BaseException:  # e.g. cancelled while the browser was starting
            await playwright.stop()
            raise
        return Launched(context, playwright.stop, Error)

    async def _guard(self, context: Any, page: Any) -> None:
        """Install the scope checks: popups are inert, off-scope documents are never requested."""
        assert self._browser is not None
        errors = self._browser.error

        async def on_route(route: Any) -> None:
            request = route.request
            decision = "abort" if self.is_forbidden(request.url) else "continue"
            if request.is_navigation_request():
                try:
                    frame = request.frame
                except errors:  # a popup that has no page yet
                    decision = "abort"
                else:
                    if frame.page is not page:
                        decision = "abort"
                    else:
                        main = frame is page.main_frame
                        if route_decision(request.url, True, main, self.is_allowed) == "abort":
                            decision = "abort"
                        if main and decision == "abort":
                            self._blocked = request.url
            with contextlib.suppress(errors):  # the page may be gone already
                if decision == "abort":
                    await route.abort("blockedbyclient")
                else:
                    await route.continue_()

        async def on_page(other: Any) -> None:
            if other is not page:
                with contextlib.suppress(errors):
                    await other.close()

        cdp = self._cdp = await context.new_cdp_session(page)
        tree = await cdp.send("Page.getFrameTree")
        main_frame_id = tree["frameTree"]["frame"]["id"]

        async def on_paused(event: Any) -> None:
            url = event["request"]["url"]
            main = event.get("frameId") == main_frame_id
            answer: dict[str, str] = {"requestId": event["requestId"]}
            method = "Fetch.continueRequest"
            out_of_scope = route_decision(url, True, main, self.is_allowed) == "abort"
            if out_of_scope or self.is_forbidden(url):
                if main:
                    self._blocked = url
                method, answer["errorReason"] = "Fetch.failRequest", "BlockedByClient"
            with contextlib.suppress(errors):
                await cdp.send(method, answer)

        cdp.on("Fetch.requestPaused", on_paused)
        document = {"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}
        await cdp.send("Fetch.enable", {"patterns": [document]})
        await context.route("**/*", on_route)
        context.on("page", on_page)

    async def _shutdown(self) -> None:
        browser, self._browser = self._browser, None
        self._page = self._blocked = self._cdp = None
        self._refs.clear()
        if browser is None:
            return
        for close in (browser.context.close, browser.stop):
            with contextlib.suppress(browser.error, TimeoutError):
                await asyncio.wait_for(close(), _STOP_S)
