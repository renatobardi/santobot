"""One Chromium window per agent, confined to the hosts its owner approved.

Playwright drives the installed Edge/Chrome. A window holds up to ``_MAX_TABS`` tabs, each guarded
by itself; actions act on the selected one. Only **top-level documents** of a tab are
scoped when loading: sub-resources and iframes are let through. Reading and acting are scoped
too: a frame outside the approved hosts is loaded, but nothing is read from it or sent to it.

Playwright's ``route`` does not see server redirects, so every document request of a tab is
also paused through CDP ``Fetch``, which does see each hop before it is sent. ``route`` stays
to stop popups from loading anything: Chrome asks for a popup's page before anything can guard it,
so one to an approved address is opened again in a tab that is guarded from the start. That takes
a gesture of the person or of the tools, on a document in scope; Chrome's own popup blocker,
which Playwright turns off, is left on, so without a gesture there is not even a window.

``is_forbidden`` URLs (the SantoBot panel itself) are refused for any request, iframes included.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import secrets
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from functools import partial
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit, urlunsplit

from santobot.browser.control import Control
from santobot.browser.dialogs import Dialogs
from santobot.browser.downloads import Downloads
from santobot.browser.refs import WAITS, FileInput, References, RefError, frames_of
from santobot.browser.site_permissions import LAUNCH_ARGS, refuse_site_permissions
from santobot.browser.uploads import clear as clear_staged
from santobot.browser.uploads import stage
from santobot.paths import ensure_private_dir
from santobot.redact import redact_url

_MAX_TEXT = 20_000
# Both well under the deadline, which is for a page that does not answer at all: one stalled
# sub-resource must not cost the session.
_NAVIGATION_TIMEOUT_MS = 15_000  # for the server to answer
_LOAD_TIMEOUT_MS = 8_000  # for the load event; without it the page is returned as it is
_STILL_LOADING = "[the page is still loading]"
_ACTION_TIMEOUT_MS = 10_000
# Everything one action may take, a whole ``fill`` included: it holds the agent's page meanwhile.
_DEADLINE_S = 30.0
_STOP_S = 5.0  # for a cancelled action to unwind, and for the browser to close
_CLOSED = "the browser was closed"
_MAX_TABS = 8
_MAX_NOTES = 3 * _MAX_TABS  # a page cannot make the news of its popups grow without end
_MAX_TITLE = 200
_MAX_ADDRESS = 200  # of one a page chose, in the list and the news
_TAB_S = 3.0  # for a tab to say what it shows, or to come to the front
_POPUP_S = 5.0  # for popups to load before the first answer after they were opened
_AWAY_POPUP = "a popup to a site that was not approved was blocked"
_UNCLICKED_POPUP = "a popup opened without a click from a page of an approved site was blocked"
_RECENT = 32  # popups remembered between what says they were opened and their window
_NOT_MADE = "a new tab could not be opened"
_KEPT = (
    "a password is filled in on a tab, or may be: no tab is closed until the person finishes "
    "signing in"
)
_NO_TAB = "no tab is open: use santo_browser_open first"
_UNKNOWN_TAB = "no tab with that id: see santo_browser_tabs"
TABS_FULL = f"there are already {_MAX_TABS} tabs: close one with santo_browser_tab_close first"
_GONE = (
    "the selected tab was closed by its page: list them with santo_browser_tabs and choose one "
    "with santo_browser_tab_select"
)
# The origin of a blank page that nobody's document made: one with another origin was made, and
# may have been written into, by a document of that one, whatever its address says.
_OPAQUE = "://"
_ANOTHERS = "the blank page was made by another site: it was cleared and nothing of it was read"
# Told with no address: where the tab was being taken may be the person's doing.
_REPLACED = "a tab was replaced by a blank one while the browser was handed back"
_ERROR_PAGE = re.compile("chrome-error:")  # where Chrome goes when a request fails
_MOVED = "the page moved to another site since the previous step: nothing was done"
_BACK = (
    "the person handed the browser back: references from before are stale, take a new "
    "santo_browser_snapshot"
)
# The site (see ``site_of``) the selected tab must still be on for this task to act on it: a
# batch's steps were written for the page the one before it ended on.
held_site: ContextVar[str | None] = ContextVar("santobot_held_site", default=None)
_HOST = re.compile(r"[a-z0-9._-]+|[0-9a-f]*:[0-9a-f:.]+")
_T = TypeVar("_T")
_Error = type[Exception]  # ``BrowserSession.type`` hides the builtin inside the class
_DIALOG_S = 30.0
_INTERRUPTED = "[a dialog opened: what was asked may not have been done, or not all of it]"
_HELD = (
    "a dialog is open on this tab, so nothing else is done on it until santo_browser_dialog "
    "answers it"
)
_NO_DIALOG = "no dialog is open on the selected tab"
_CHOOSER = (
    "the page opened a file chooser: give it files with santo_browser_upload, without ref or "
    "selector"
)
_NO_CHOOSER = "no file chooser is waiting on this tab: give a ref or a selector"
_POLL_MS = 100
_DIRECTIONS = {"up": (0, -1), "down": (0, 1), "left": (-1, 0), "right": (1, 0)}
# No key here inserts text, so typing only happens where the field has been checked.
_KEYS = frozenset(
    (
        *("Enter", "Tab", "Escape", "Backspace", "Delete"),
        *("ArrowUp", "ArrowDown", "ArrowLeft", "ArrowRight", "Home", "End", "PageUp", "PageDown"),
    )
)
# No Alt: with Backspace or Enter it undoes and submits, with arrows it walks the history.
_MODIFIERS = frozenset(("Control", "Meta", "Shift"))
# With Control or Meta: select all and save. Others carry text (the clipboard; Control+K and
# Control+Y cut and paste on macOS), bring it back (undo) or change it (bold, italic).
_SHORTCUTS = frozenset("as")
_LEAVING = frozenset(("Tab", "Shift+Tab", "Enter", "Escape"))  # all a password field gets
# What makes a Playwright selector step into a frame: the engine behind ``frame_locator`` (and
# ``any-frame``), and the references of an aria snapshot. Refusing by the answer, once resolved,
# would still tell whether something matched in there.
_ENTERS_FRAMES = ("internal:control", "aria-ref")
_NO_FRAMES = (
    "a selector does not reach into a frame: take a santo_browser_snapshot and use the "
    "element's reference"
)
_WRITTEN = "written"  # all that typing says: what a field holds is not read back
# Said instead of what Playwright says, which quotes the selector.
_BAD_SELECTOR = "the selector is not valid"
# Playwright's own engines, which are not public syntax: several take selectors inside strings,
# however escaped, and match attributes their own way.
_INTERNAL = "internal:"
# A selector testing a value answers, by matching or not, what a password field holds. Looked for
# once escapes and comments are undone: CSS ``[value…]``, XPath ``@value`` or any attribute, and
# the engines that match a component's own properties.
_TESTS_VALUE = re.compile(
    r"\[\s*(?:[-\w*]*\|)?\s*value(?![-\w])"
    r"|(?:@|attribute\s*::)\s*(?:[-\w]+:)?(?:value(?![-\w])|\*|node\s*\()"
    r"|_(?:react|vue)",  # these read a component's own properties, however they are named
    re.IGNORECASE,
)
_JSON_ESCAPE = re.compile(r"\\u([0-9a-fA-F]{4})")
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", re.DOTALL)
_CSS_COMMENT = re.compile(r"/\*.*?\*/", re.DOTALL)
# The same, but knowing that "/*" inside a string opens nothing.
_COMMENT_OR_STRING = re.compile(
    r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|/\*.*?(?:\*/|$)""", re.DOTALL
)


class BrowserUnavailable(Exception):
    """No browser can be driven; the message (PT-BR) says how to fix it."""


class BrowserError(Exception):
    """A browser operation failed (timeout, selector, network...)."""


class NavigationBlocked(Exception):
    """A redirect or click tried to take the page to a host that was not approved."""

    def __init__(self, url: str) -> None:
        super().__init__(f"navigation blocked: {url}")
        self.url = url
        self.tab = ""


@dataclass(frozen=True)
class PageSnapshot:
    url: str
    title: str
    text: str
    png: bytes = b""  # only filled by ``screenshot``
    notes: tuple[str, ...] = ()  # what happened to the tabs meanwhile


@dataclass(frozen=True)
class UploadTarget:
    """A file input, and the tab it was found on."""

    tab: str
    file_input: FileInput


@dataclass
class Launched:
    """What a started browser gives the session: the seam that tests replace."""

    context: Any
    stop: Callable[[], Awaitable[None]]
    error: type[Exception]


def url_host(url: str) -> str:
    """Host of a navigable URL; ``ValueError`` for anything a browser might read differently."""
    if any(c.isspace() or not c.isprintable() or c == "\\" for c in url):
        raise ValueError("URL com espaços ou caracteres inválidos")
    parts = urlsplit(url)
    _ = parts.port  # raises ValueError on a malformed port
    host = (parts.hostname or "").rstrip(".")
    if parts.scheme not in ("http", "https") or not parts.netloc.isascii():
        raise ValueError("URL não permitida (só http/https, host em ASCII/punycode)")
    if not _HOST.fullmatch(host):
        raise ValueError("URL sem host válido")
    return host


def site_of(url: str) -> str:
    """The origin of ``url``: scheme, host and, unless it is the usual one, port."""
    parts = urlsplit(url)
    try:
        port = parts.port
    except ValueError:
        port = None
    usual = {"http": 80, "https": 443}.get(parts.scheme)
    suffix = "" if port is None or port == usual else f":{port}"
    return f"{parts.scheme}://{parts.hostname or ''}{suffix}"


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


def _without_query(url: str) -> str:
    """``url`` up to its path: what follows may be what was typed."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc.rpartition("@")[2], parts.path, "", ""))


def _address(url: str) -> str:
    """An address a page chose, up to its path and no longer than it needs to be."""
    shown = _without_query(url)
    return shown if len(shown) <= _MAX_ADDRESS else shown[:_MAX_ADDRESS] + "…"


def _give_up(task: asyncio.Future[Any]) -> None:
    """Cancel without waiting: it may not let go. What it ends with is taken all the same."""
    task.add_done_callback(lambda ended: ended.cancelled() or ended.exception())
    task.cancel()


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


def _refuse_selector(selector: str) -> None:
    if _INTERNAL in selector:
        raise BrowserError(f"{_INTERNAL} engines are not selector syntax: use CSS, text or XPath")
    _refuse_value_test(selector)


def _refuse_value_test(selector: str) -> None:
    def character(escape: re.Match[str]) -> str:
        code = int(escape[1], 16) if escape[1] else None
        return escape[2] if code is None else chr(min(code, 0x10FFFF))

    def unescaped(text: str) -> str:
        text = _JSON_ESCAPE.sub(lambda escape: chr(int(escape[1], 16)), text)
        return _CSS_ESCAPE.sub(character, text)

    # As written, and with comments taken out both ways: a "/*" in a string hides nothing.
    readings = (
        unescaped(selector),
        _CSS_COMMENT.sub("", unescaped(selector)),
        unescaped(_COMMENT_OR_STRING.sub(lambda found: found[1] or "", selector)),
    )
    if any(_TESTS_VALUE.search(reading) for reading in readings):
        raise BrowserError(
            "a selector may not test an element's value: read the field with "
            "santo_browser_snapshot instead"
        )


def _locate(page: Any, selector: str) -> Any:
    """A locator for ``selector``, refused unresolved if it could leave the top document."""
    if any(step in selector for step in _ENTERS_FRAMES):
        raise BrowserError(_NO_FRAMES)
    _refuse_selector(selector)
    return page.locator(selector)


async def _written(page: Any) -> str:
    return _WRITTEN


async def _bounded(operation: Awaitable[_T]) -> _T:
    """Raw CDP calls have no timeout of their own."""
    return await asyncio.wait_for(operation, _ACTION_TIMEOUT_MS / 1000)


def _reason(error: BaseException) -> str:
    """What an error may tell the agent: Chrome's code for a failed navigation, or its first line.

    Never an address, which can carry what a form just sent, nor the call log that follows.
    """
    if code := re.search(r"net::(ERR_[A-Z_]+)", str(error)):
        return f"the page could not be opened ({code[1]})"
    return re.sub(r"[a-zA-Z][a-zA-Z0-9+.-]*://\S+", "(address)", str(error).partition("\n")[0])


@dataclass(eq=False)
class Tab:
    """One page and what guards it: nothing here is shared between pages."""

    id: str
    page: Any
    cdp: Any
    refs: References
    dialogs: Dialogs
    blocked: str | None = None  # the address this page was stopped from going to
    strayed: bool = False  # it tried to leave while being taken back: it is not kept
    # The input it asked files for: the session of its process, its frame and its node.
    chooser: tuple[Any, str, int] | None = None
    acting: bool = False  # a tool is at work on it
    # A click, key, fill or selection of the agent's is under way, begun right after a look.
    pressing: bool = False
    # Every session that guards it and so intercepts its file choosers, ``cdp`` first. Any that
    # is added must be listed here, and must not intercept while the person has the browser.
    intercepting: list[Any] = dataclass_field(default_factory=list)
    # Guard anew the frames that live in processes of their own, as they are now.
    guard_frames: Callable[[], Awaitable[None]] = dataclass_field(default=lambda: asyncio.sleep(0))
    # The addresses of the popups it opened with a gesture, whose windows are not here yet.
    clicked: deque[str] = dataclass_field(default_factory=lambda: deque(maxlen=_RECENT))


class BrowserSession:
    """Lazily started browser with a persistent profile of its own."""

    settle_ms = 500  # time for a click or script to start a navigation
    deadline_s = _DEADLINE_S
    load_ms = _LOAD_TIMEOUT_MS
    tab_s = _TAB_S
    popup_s = _POPUP_S
    dialog_s = _DIALOG_S
    front_s = 0.5  # for every tab to say whether it holds a password, before another is raised

    def __init__(
        self,
        profile_dir: Path,
        *,
        channel: str,
        headless: bool = False,
        is_allowed: Callable[[str], bool],
        is_forbidden: Callable[[str], bool] = lambda url: False,
        on_popup_blocked: Callable[[str], None] = lambda url: None,
    ) -> None:
        self.profile_dir = profile_dir
        self.channel = channel
        self.headless = headless
        self.is_allowed = is_allowed
        self.is_forbidden = is_forbidden
        self.on_popup_blocked = on_popup_blocked
        self.downloads: Downloads | None = None  # without one, the browser denies every one
        self.control = Control()
        self.windowless = False
        self.on_closed: Callable[[], None] = lambda: None  # the person closed every window
        self._lent = False  # the person has the browser: no guard but the panel's
        self._returning = False  # it is being taken back: the guards are on again
        self._shown = False  # this run of a hidden browser is visible, for the person
        self._frozen: tuple[str | None, bool] | None = None  # ``site`` and ``leading_away``
        self._lost = False  # a tab of an approved site was replaced while being taken back
        self._lock = asyncio.Lock()
        self._running: asyncio.Future[PageSnapshot] | None = None  # the action holding the lock
        self._closes = 0  # how many times ``close`` was called: queued actions give up
        self._browser: Launched | None = None
        self._tabs: dict[str, Tab] = {}
        self._selected: Tab | None = None
        self._creating = asyncio.Lock()  # a page of our own is no popup while it is being guarded
        self._born: dict[str, asyncio.Future[Any]] = {}  # target id -> the page made for it
        self._front_tab: Tab | None = None  # the one last shown; the person may change it
        self._popups: set[asyncio.Task[None]] = set()  # popups being opened again
        self._reserved = 0  # places held for tabs that are being made
        self._awaited: set[asyncio.Task[None]] = set()  # popups an answer already waited for
        self._unsettled: set[str] = set()  # tabs of popups still loading, which may yet go
        self._reopened = 0  # popups opened again since the last answer
        self._forms: deque[str] = deque(maxlen=_RECENT)  # popups asked for with a form
        # What happened to the tabs since the last answer: as told, and without the address.
        self._notes: list[tuple[str, str]] = []
        self._tab_numbers = itertools.count(1)  # never reused, relaunches included
        self._ref_numbers = itertools.count(1)  # shared, so that no two tabs number alike
        # Not in order: a dialog can only be answered by who has read of it.
        self._dialog_numbers = iter(lambda: 100_000 + secrets.randbelow(900_000), 0)

    # The selected tab, which the actions act on: it only changes between them.
    @property
    def _page(self) -> Any:
        return None if self._selected is None else self._selected.page

    @property
    def _cdp(self) -> Any:
        return None if self._selected is None else self._selected.cdp

    @property
    def _refs(self) -> References:
        assert self._selected is not None
        return self._selected.refs

    @property
    def _blocked(self) -> str | None:
        return None if self._selected is None else self._selected.blocked

    @_blocked.setter
    def _blocked(self, url: str | None) -> None:
        assert self._selected is not None
        self._selected.blocked = url

    @property
    def _staged(self) -> Path:
        return self.profile_dir.with_name("uploads")

    def _new_refs(self) -> References:
        return References(self._frame_allowed, self._ref_numbers)

    @property
    def alive(self) -> bool:
        """Whether a window of the browser is still there: the person may close it."""
        return any(not tab.page.is_closed() for tab in self._tabs.values())

    @property
    def site(self) -> str | None:
        """The site of the selected tab, or the one it is being led to and was stopped from."""
        if self._frozen is not None:  # where the person goes is not the agent's to know
            return self._frozen[0]
        tab = self._selected
        if tab is None or tab.page.is_closed():
            return None
        return site_of(tab.blocked or str(tab.page.url))

    def address(self, tab: str = "") -> str:
        """Where ``tab``, or else the selected one, is: as last heard of, nothing is asked."""
        found = self._tabs.get(tab) or self._selected
        if found is None or found.page.is_closed():
            return ""
        return str(found.page.url)

    @property
    def selected_id(self) -> str:
        return "" if self._selected is None else self._selected.id

    @property
    def leading_away(self) -> bool:
        """Whether the selected tab was stopped on its way off the approved sites: the next
        action asks about it.
        """
        if self._frozen is not None:
            return self._frozen[1]
        return self._selected is not None and self._selected.blocked is not None

    @property
    def full(self) -> bool:
        return len(self._live()) + self._reserved >= _MAX_TABS

    async def tabs(self) -> PageSnapshot:
        """The tabs, one line each; ``text`` of the answer."""
        return await self._exclusive(self._listing)

    async def tab_open(self, url: str) -> PageSnapshot:
        """Open ``url`` in a new tab, which is the selected one from then on."""
        url_host(url)

        async def action() -> PageSnapshot:
            if not self._live():
                await self._ensure_page()  # its blank tab is the new one
            elif self.full:
                raise BrowserError(TABS_FULL)
            else:
                self._reserved += 1  # before anything is awaited: a popup may come meanwhile
                try:
                    self._selected = await self._new_tab()
                finally:
                    self._reserved -= 1
                await self._front()
            assert self._selected is not None
            self._tell(f"now on tab {self._selected.id}")
            move = self._opening(url)
            return await self._run(move, None, leaving=True)

        return await self._exclusive(action)

    async def tab_select(self, tab: str) -> PageSnapshot:
        """Make ``tab`` the one the actions act on; answers the list, reading no page for it."""

        async def action() -> PageSnapshot:
            self._selected = self._find(tab)
            await self._front()
            return await self._listing()

        return await self._exclusive(action)

    async def tab_close(self, tab: str) -> PageSnapshot:
        """Close ``tab``; closing the last one leaves a blank one in its place."""

        async def action() -> PageSnapshot:
            self._check_site()
            closing = self._find(tab)
            if closing.dialogs.open:
                raise BrowserError(f"{_HELD}: {closing.dialogs.describe()}")
            await self._check_closable(closing)
            # A popup still loading may be dropped meanwhile: it is not one to be left with.
            alone = all(
                other is closing or other.id in self._unsettled for other in self._tabs.values()
            )
            spare = await self._new_tab() if alone else None
            await self._leave(closing)
            if closing is self._selected:
                settled = [t for t in self._tabs.values() if t.id not in self._unsettled]
                self._selected = spare or settled[-1]  # never one that may yet go
            return await self._listing()

        return await self._exclusive(action)

    async def goto(self, url: str, tab: str = "") -> PageSnapshot:
        """Open ``url`` in the selected tab; refused if ``tab`` was asked for and is not it."""
        url_host(url)

        async def action() -> PageSnapshot:
            await self._ensure_page()
            if tab and (self._selected is None or self._selected.id != tab):
                raise BrowserError("another tab was selected meanwhile: nothing was opened")
            move = self._opening(url)
            return await self._run(move, None, leaving=True)

        return await self._exclusive(action)

    def dialog_refusal(self, dialog: str, accept: bool, text: str | None = None) -> str:
        """Why ``dialog`` would be refused as things are, or nothing. Looks at no page."""
        tab = self._selected
        if tab is None or tab.page.is_closed() or not tab.dialogs.open:
            waiting = [f"tab {t.id}" for t in self._live() if t.dialogs.open]
            there = f": one is open on {', '.join(waiting)}" if waiting else ""
            return _NO_DIALOG + there
        return tab.dialogs.refusal(dialog, accept, text)

    async def dialog(self, dialog: str, accept: bool, text: str | None = None) -> PageSnapshot:
        """Answer the dialog open on the selected tab, then return the page."""

        async def action() -> PageSnapshot:
            self._check_site()
            if why := self.dialog_refusal(dialog, accept, text):
                raise BrowserError(why)
            assert self._selected is not None
            send = self._selected.dialogs.take(dialog, accept, text)
            # As leaving: nothing can be asked of the page before the answer is given.
            return await self._run(lambda page: _bounded(send()), leaving=True)

        return await self._exclusive(action)

    async def snapshot(self, selector: str | None = None) -> PageSnapshot:
        """Visible text of the page, or of the first element matching ``selector``."""
        return await self._locked(None, selector)

    async def accessibility_tree(self, selector: str | None = None) -> PageSnapshot:
        """Accessibility tree of the page, or of the first element matching a CSS selector.

        Its references replace those of any earlier snapshot.
        """
        if selector is not None:
            _refuse_selector(selector)

        async def read(page: Any) -> str:
            context = self._browser_context()
            return await _bounded(self._refs.snapshot(context, page, self._cdp, selector))

        return await self._locked(read=read, looking=selector is None)

    async def click_ref(self, ref: str) -> PageSnapshot:
        return await self._locked(lambda page: _bounded(self._refs.click(ref)), pressing=True)

    async def type_ref(self, ref: str, text: str) -> PageSnapshot:
        return await self._locked(
            lambda page: _bounded(self._refs.type(ref, text)), read=_written, pressing=True
        )

    async def click(self, selector: str) -> PageSnapshot:
        return await self._locked(lambda page: self._click(page, selector), pressing=True)

    async def type(self, selector: str, text: str) -> PageSnapshot:
        return await self._locked(
            lambda page: self._fill(page, selector, text), read=_written, pressing=True
        )

    async def upload_target(
        self, *, ref: str = "", selector: str = ""
    ) -> tuple[UploadTarget, PageSnapshot]:
        """The file input meant: of ``ref``, of ``selector``, or else of the chooser the page
        opened. The page read with it, for what happened meanwhile.
        """
        found: UploadTarget | None = None

        async def read(page: Any) -> str:
            nonlocal found
            tab = self._selected
            assert tab is not None
            if ref:
                file_input = await _bounded(self._refs.file_input(ref))
            elif selector:
                element = await self._element(page, selector)
                file_input = await _bounded(self._refs.file_input_of(self._cdp, element))
            elif tab.chooser is not None:
                file_input = await _bounded(self._refs.file_input_at(*tab.chooser))
            else:
                raise BrowserError(_NO_CHOOSER)
            found = UploadTarget(tab.id, file_input)
            return ""

        snapshot = await self._locked(read=read)
        if snapshot.text == WAITS or found is None:
            raise BrowserError(snapshot.text)
        return found, snapshot

    async def upload(
        self,
        target: UploadTarget,
        files: Sequence[tuple[str, bytes]],
        sending: Callable[[], None],
        sent: Callable[[], None],
    ) -> PageSnapshot:
        """Give the named contents to the input, then return the page. ``sending`` is called once
        the page may get them, ``sent`` once Chrome says it has.
        """

        async def act(page: Any) -> None:
            tab = self._selected
            assert tab is not None
            if tab.id != target.tab:
                raise BrowserError("another tab was selected meanwhile: nothing was sent")
            paths = stage(self._staged, files)
            await _bounded(self._refs.set_files(target.file_input, paths, sending))
            tab.chooser = None
            sent()

        return await self._locked(act)

    async def back(self) -> PageSnapshot:
        return await self._move(lambda page: page.go_back(wait_until="commit"))

    async def forward(self) -> PageSnapshot:
        return await self._move(lambda page: page.go_forward(wait_until="commit"))

    async def reload(self) -> PageSnapshot:
        return await self._move(lambda page: page.reload(wait_until="commit"))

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
                # Nothing the agent wrote is quoted back.
                wanted = "the text" if text else "the element"
                what = wanted if text or ref or selector else "the page to load"
                raise BrowserError(f"timed out after {timeout_s:g} s waiting for {what}") from None
            if await self._survey() and (text or ref or selector):
                raise BrowserError(WAITS)
            return await self._visible_text(page)

        return await self._locked(read=read, looking=not (text or ref or selector))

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
                element = await self._target(page, selector)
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
            raise BrowserError("key not allowed: see the tool's list")

        async def act(page: Any) -> None:
            context = self._browser_context()

            def send() -> Any:
                self._check_site()  # after the look at the focus, with nothing awaited between
                return page.keyboard.press(key)

            await _bounded(self._refs.press_key(context, page, self._cdp, key, send, _LEAVING))

        return await self._locked(act, pressing=True)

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
                element = await self._pressable(page, selector)
                await _bounded(self._refs.check_element(self._cdp, element, checked))
            else:
                option = {"label": label} if value is None else {"value": value}
                await (await self._target(page, selector)).select_option(**option)

        return await self._locked(act, pressing=True)

    async def fill(self, fields: Sequence[Mapping[str, str]]) -> PageSnapshot:
        """Type into several fields in order; the text returned says which were written.

        Stops at the first field that fails, with a ``BrowserError`` that also says it.
        """
        filled: list[int] = []
        failure = ""

        async def act(page: Any) -> None:
            nonlocal failure
            assert self._browser is not None
            for number, field in enumerate(fields, 1):
                await self._check_scope()  # the previous field may have moved the page
                if number > 1 and await self._survey():  # the person may be typing by now
                    failure = f"stopped at field {number}: refused: {WAITS}"
                    return
                ref, selector = field.get("ref", ""), field.get("selector", "")
                try:
                    if ref:
                        await _bounded(self._refs.type(ref, field["text"]))
                    else:
                        await self._fill(page, selector, field["text"])
                except (self._browser.error, RefError, BrowserError, TimeoutError) as error:
                    reason = _reason(error) or "the page did not answer in time"
                    failure = f"stopped at field {number}: refused: {reason}"
                    return
                filled.append(number)

        async def report(page: Any) -> str:
            lines = [f"field {number}: {_WRITTEN}" for number in filled]
            if failure:
                earlier = "\n".join(["Filled before it:", *lines]) if lines else "Nothing filled."
                raise BrowserError(f"{failure}\n{earlier}")
            return "\n".join(lines)

        return await self._locked(act, read=report, pressing=True)

    async def screenshot(self, *, ref: str = "", selector: str = "") -> PageSnapshot:
        """PNG of the visible area, or of the visible part of one element, in CSS pixels.

        It shows whatever is on screen there, frames of sites that were not approved included.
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
                box = await element.bounding_box()
            area = _overlap(box, {"x": 0, "y": 0, **view})
            if area is None:
                raise BrowserError("the element is not visible on the page")
            png = await self._refs.capture(self._cdp, area)
            return ""

        snapshot = await self._locked(read=read)
        # A sealed page has no title and gets no picture, whenever the sealing happened.
        return snapshot if snapshot.text == WAITS else replace(snapshot, png=png)

    # --- the person takes it, and gives it back ----------------------------------------------

    async def take_over(self, tab: str = "") -> bool:
        """Let the person have the browser, in front of them at ``tab`` or the selected one;
        opened, or opened again to be seen, if need be. Whether its pages were loaded again.

        Waits for the action under way. The caller holds ``control``, so no other one starts.
        """
        async with self._lock:
            try:
                return await asyncio.wait_for(self._lend(tab), self.deadline_s)
            except TimeoutError as error:
                await self._shutdown()
                raise BrowserError(f"the browser did not answer: {_CLOSED}") from error
            except BaseException:  # half-way: neither the agent's nor safely the person's
                await self._shutdown()
                raise

    async def hand_back(self) -> bool:
        """Take the browser back from the person: every guard on again, and nothing left open
        that the agent may not see. Whether a password is still filled in somewhere.
        """
        async with self._lock:
            if not self._lent:
                return False
            # The guards first, with nothing awaited before them.
            self._returning, self._lent = True, False
            sealed = False
            try:
                sealed = await asyncio.wait_for(self._take_back(), self.deadline_s)
            except Exception:  # what cannot be made safe is closed
                await self._shutdown()
            except BaseException:
                await self._shutdown()
                raise
            finally:
                self._returning, self._frozen = False, None
            self._tell(_BACK)
            if self._lost:
                self._tell(_REPLACED)
            return sealed

    async def dismiss(self) -> None:
        """The person closed it while they had it: nothing is left to take back."""
        async with self._lock:
            await self._shutdown()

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

    @property
    def _theirs(self) -> bool:
        """Whether what happens is the person's doing: nothing of it is told or recorded."""
        return self._lent or self._returning

    async def _lend(self, wanted: str) -> bool:
        for task in set(self._popups):  # ours, half-way: none goes on over the person
            task.cancel()
        if self._popups:
            await asyncio.wait(set(self._popups), timeout=_STOP_S)
        reloaded = False
        if self.headless and not self._shown and not self.windowless:
            reloaded = await self._show()
        elif not self._live():
            await self._shutdown()
            await self._ensure_page()
        live = self._live()
        chosen = self._tabs.get(wanted)
        if chosen is None:
            chosen = self._selected if self._selected in live else live[0]
        assert self._browser is not None
        self._frozen = self.site, self.leading_away
        self._lent = True
        for tab in live:
            tab.dialogs.lend()
            tab.refs.clear()
            tab.chooser = None
            tab.clicked.clear()
            self._leave_choosers(tab, False)
        for page in self._browser.context.pages:
            self._watch_closing(page)
        if self.downloads is not None:
            await _bounded(self.downloads.lend())
        with contextlib.suppress(self._browser.error, TimeoutError):
            await asyncio.wait_for(chosen.page.bring_to_front(), self.tab_s)
        return reloaded

    def _leave_choosers(self, tab: Tab, enabled: bool) -> None:
        """Send without waiting: a page with a dialog open, or still on its way to a document,
        answers only later. Commands are taken in the order they were sent.
        """
        for session in tab.intercepting:
            sent = session.send("Page.setInterceptFileChooserDialog", {"enabled": enabled})
            asyncio.ensure_future(sent).add_done_callback(
                lambda ended: ended.cancelled() or ended.exception()
            )

    async def _show(self) -> bool:
        """Open a hidden browser again with a window, at the pages it was on."""
        kept = [(tab.id, str(tab.page.url), tab is self._selected) for tab in self._live()]
        await self._shutdown()
        self._shown = True
        try:
            await self._ensure_page()
        except BaseException:  # nothing was launched: the next one is hidden as chosen
            self._shown = False
            raise
        assert self._browser is not None
        first = self._selected
        assert first is not None
        loads = []
        for number, (name, url, selected) in enumerate(kept):
            tab = first if number == 0 else await self._new_tab()
            del self._tabs[tab.id]
            tab.id = tab.dialogs.tab = name  # the same tab to the agent
            self._tabs[name] = tab
            if selected:
                self._selected = tab
            if self._frame_allowed(url):
                loads.append(tab.page.goto(url, wait_until="commit", timeout=self.load_ms))
        # All at once, and none is waited for long: the person sees them arrive.
        await asyncio.gather(*loads, return_exceptions=True)
        for tab in self._live():
            tab.blocked = None
        return bool(kept)

    def _watch_closing(self, page: Any) -> None:
        def closed(*_: object) -> None:
            context = None if self._browser is None else self._browser.context
            if self._lent and context is not None and all(p.is_closed() for p in context.pages):
                self.on_closed()

        page.on("close", closed)

    async def _take_back(self) -> bool:
        """``hand_back``, with the guards on."""
        if self._browser is None:
            return False
        context, errors = self._browser.context, self._browser.error
        if self.downloads is not None:  # before anything of the agent's can start one
            await _bounded(self.downloads.reclaim())
        # Those the agent had reason to expect to find again.
        approved = {tab.id for tab in self._live() if self._frame_allowed(str(tab.page.url))}
        self._lost = False
        for tab in self._live():
            try:
                kept = await self._reclaim(tab)
            except (errors, TimeoutError):  # it cannot be made safe
                kept = False
            if not kept:
                await self._replace(tab, approved)
        for page in list(context.pages):
            if self._tab_of(page) is None and not page.is_closed():
                await self._adopt_window(context, page)
        await asyncio.sleep(self.settle_ms / 1000)  # for windows and events still on their way
        for page in list(context.pages):
            if self._tab_of(page) is None:
                await self._close_page(page)
        # Looked at again once nobody else's window is left to move them.
        for tab in self._live():
            if tab.strayed or not (tab.dialogs.open or await self._in_place(tab)):
                await self._replace(tab, approved)
        self._forms.clear()
        self._unsettled.clear()
        looks = await asyncio.gather(
            *(self._password_in(tab, self.tab_s, unreadable=True) for tab in self._live())
        )
        for tab in self._live():
            tab.refs.forget_look()  # for the agent nothing has been looked through yet
            # Last of all: whatever a page set in the meantime goes with the takeover.
            tab.blocked, tab.chooser, tab.strayed = None, None, False
            tab.clicked.clear()
        if self.downloads is not None:
            self.downloads.resume()
        return any(look is not False for look in looks)

    async def _in_place(self, tab: Tab) -> bool:
        """Whether the tab is on a blank page nobody else made, or on a document in scope."""
        assert self._browser is not None
        try:
            await _bounded(tab.cdp.send("Page.stopLoading"))
            frame = (await _bounded(tab.cdp.send("Page.getFrameTree")))["frameTree"]["frame"]
        except (self._browser.error, TimeoutError):
            return False
        url = str(frame["url"])
        if url == "about:blank":  # not one that any document made, approved or not
            return str(frame["securityOrigin"]) == _OPAQUE
        return url.startswith(("http:", "https:")) and tab.refs.in_scope(frame)

    async def _replace(self, tab: Tab, approved: Collection[str] = ()) -> None:
        """A new blank tab in the place of one that may hold, or remember, where the person
        was: nothing of its document, its history or what it had pending goes on.
        """
        fresh = await self._new_tab()
        del self._tabs[fresh.id]
        fresh.id = fresh.dialogs.tab = tab.id  # the same tab to the agent
        order = [fresh if other is tab else other for other in self._tabs.values()]
        self._tabs = {other.id: other for other in order}
        if self._selected is tab:
            self._selected = fresh
        self._lost = self._lost or tab.id in approved
        tab.dialogs.closed()
        await self._close_page(tab.page)

    async def _reclaim(self, tab: Tab) -> bool:
        """Make the tab the agent's again; whether it may be kept, being in scope."""
        assert self._browser is not None
        errors = self._browser.error
        dialog = tab.dialogs.reclaim()
        tab.refs.clear()
        # Asked of nothing that is elsewhere: it is not waited for, and goes.
        url = str(tab.page.url)
        if not (url.startswith(("http:", "https:")) and self._frame_allowed(url)):
            return False
        forget = partial(tab.cdp.send, "Page.resetNavigationHistory")  # no way back to theirs
        if dialog is not None:  # the page waits for an answer and can be asked nothing
            self._leave_choosers(tab, True)  # taken once the dialog is answered
            with contextlib.suppress(TimeoutError):  # other processes are not held by it
                await _bounded(tab.guard_frames())
            await _bounded(forget())
            await tab.dialogs.found(dialog)
            return True
        # What the person was still loading does not arrive under the agent.
        await _bounded(tab.cdp.send("Page.stopLoading"))
        # On again, and known to be, before the agent can act.
        enabled = {"enabled": True}
        await _bounded(tab.cdp.send("Page.setInterceptFileChooserDialog", enabled))
        if not await self._in_place(tab):
            return False
        await _bounded(forget())
        # The frames' own sessions last, on the document that stays.
        await _bounded(tab.guard_frames())
        for session in tab.intercepting[1:]:
            with contextlib.suppress(errors):  # a frame that has gone since
                await _bounded(session.send("Page.setInterceptFileChooserDialog", enabled))
        return True

    async def _adopt_window(self, context: Any, page: Any) -> None:
        """A window the person opened: a tab of the agent's from now on, or closed."""
        assert self._browser is not None
        errors = self._browser.error
        if len(self._live()) < _MAX_TABS:
            try:
                tab = await asyncio.wait_for(self._guard_page(context, page), self.tab_s)
                self._tabs[tab.id] = tab
                if await self._reclaim(tab):
                    return
                await self._discard(tab)
                return
            except (errors, TimeoutError):
                pass
        tab_made = self._tab_of(page)
        if tab_made is not None:
            await self._discard(tab_made)
        else:
            await self._close_page(page)

    async def _move(self, move: Callable[[Any], Awaitable[object]]) -> PageSnapshot:
        """Move through history or reload, like any other navigation."""

        async def action() -> PageSnapshot:
            await self._ensure_page()
            self._check_site()
            return await self._run(self._departing(move), None, leaving=True)

        return await self._exclusive(action)

    async def _locked(
        self,
        act: Callable[[Any], Awaitable[object]] | None = None,
        selector: str | None = None,
        *,
        read: Callable[[Any], Awaitable[str]] | None = None,
        leaving: bool = False,
        looking: bool = False,
        pressing: bool = False,
    ) -> PageSnapshot:
        """``_run`` on the selected tab, as ``_exclusive``.

        ``leaving`` is for actions that go to another document: nothing is asked of the one being
        left, so no page can hold the session.
        """

        async def action() -> PageSnapshot:
            await self._ensure_page()
            return await self._run(
                act,
                selector,
                read=read,
                leaving=leaving,
                looking=looking,
                pressing=pressing,
            )

        return await self._exclusive(action)

    async def _exclusive(self, operation: Callable[[], Awaitable[PageSnapshot]]) -> PageSnapshot:
        """``operation`` as the only action of the session, and only until the deadline.

        A page in an endless loop answers nothing, and many calls have no timeout of their own:
        past the deadline the browser is closed, every tab with it.
        """

        closes = self._closes
        while True:
            if why := await self.control.wait():  # outside the lock and every deadline
                raise BrowserError(why)
            async with self._lock:
                if self.control.free:  # not taken while this waited for its turn
                    return await self._only(operation, closes)

    async def _only(
        self, operation: Callable[[], Awaitable[PageSnapshot]], closes: int
    ) -> PageSnapshot:
        if closes != self._closes:
            raise BrowserError(_CLOSED)
        task = self._running = asyncio.ensure_future(operation())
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
                f"{_CLOSED}, with all its tabs; open the page again"
            )
        if task.cancelled():
            raise BrowserError(_CLOSED)
        answer = task.result()
        await self._popups_loaded()  # outside the deadline: waiting closes nothing
        sealed = answer.text == WAITS
        news = tuple(bare if sealed else told for told, bare in self._notes)
        self._notes.clear()
        self._reopened = 0
        return replace(answer, notes=news)

    async def _appears(self, page: Any, text: str, ref: str, selector: str) -> None:
        """Return once what is awaited is there, or a blocked navigation ends the wait."""
        assert self._browser is not None
        wanted = " ".join(text.split())
        if selector:
            await self._count(page, selector)  # a malformed selector fails at once
        while self._blocked is None:
            try:
                if ref:
                    found = await self._refs.visible(ref)
                elif selector:
                    found = bool(await self._count(page, selector)) and bool(
                        await self._on_element(page, selector, "is_visible")
                    )
                elif text:
                    # Not the whole survey each time: the one before the wait has looked.
                    if await self._refs.filled_now(self._cdp):
                        raise BrowserError(WAITS)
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

    def _opening(self, url: str) -> Callable[[Any], Awaitable[None]]:
        """``url`` in the selected tab; one that is a download leaves the page as it was."""

        async def move(page: Any) -> None:
            assert self._browser is not None
            try:
                await page.goto(url, wait_until="commit")
            except self._browser.error as error:
                if "Download is starting" not in str(error):
                    raise

        return self._departing(move)

    def _departing(
        self, move: Callable[[Any], Awaitable[object]]
    ) -> Callable[[Any], Awaitable[None]]:
        """``move`` to another document: a page that asks to be stayed on is left all the same."""

        async def act(page: Any) -> None:
            assert self._selected is not None
            dialogs = self._selected.dialogs
            dialogs.departing = True
            try:
                await move(page)
            finally:
                dialogs.departing = False

        return act

    async def _run(
        self,
        act: Callable[[Any], Awaitable[object]] | None,
        selector: str | None = None,
        *,
        read: Callable[[Any], Awaitable[str]] | None = None,
        leaving: bool = False,
        looking: bool = False,
        pressing: bool = False,
    ) -> PageSnapshot:
        """``_act`` on the selected tab, but only until it opens a dialog that is held."""
        tab = self._selected
        assert tab is not None
        if tab.dialogs.open:
            raise BrowserError(f"{_HELD}: {tab.dialogs.describe()}")
        tab.acting = True
        work = asyncio.ensure_future(
            self._act(
                act,
                selector,
                read=read,
                leaving=leaving,
                looking=looking,
                pressing=pressing,
            )
        )
        held = asyncio.ensure_future(tab.dialogs.held.wait())
        try:
            await asyncio.wait({work, held}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            tab.acting = tab.pressing = False
            held.cancel()
            if not work.done():  # it waits on a page that waits for the answer
                _give_up(work)
                await asyncio.wait({work}, timeout=_STOP_S)
        ended = work.done() and not work.cancelled()
        if ended and (work.exception() is None or not tab.dialogs.open):
            return work.result()
        return PageSnapshot(_without_query(str(tab.page.url)), "", _INTERRUPTED)

    async def _act(
        self,
        act: Callable[[Any], Awaitable[object]] | None,
        selector: str | None,
        *,
        read: Callable[[Any], Awaitable[str]] | None,
        leaving: bool,
        looking: bool,
        pressing: bool,
    ) -> PageSnapshot:
        """Act on the page, then read it, turning any scope violation into an exception."""
        assert self._browser is not None
        page = self._page
        try:
            if leaving:
                self._blocked = None  # whatever happened on the page being left
            else:
                self._check_site()  # first: nobody is asked to follow where the page went
                await self._check_scope()  # something may have navigated since the last call
                # Before the agent can change the fields, and before it does anything else.
                if await self._survey() and not looking:
                    raise BrowserError(WAITS)
            loading = False
            if act is not None:
                assert self._selected is not None
                self._selected.pressing = pressing  # right after the look above
                await act(page)
                loading = not await self._loaded(page)
                await page.wait_for_timeout(self.settle_ms)  # a script may navigate again
                loading = loading or not await self._loaded(page)
                await self._check_scope()
            if read is not None:
                text = await read(page)
            elif selector is not None:
                text = await self._read_element(page, selector)
            else:
                text = await self._visible_text(page)
            if loading:
                text = f"{_STILL_LOADING}\n{text}".rstrip()
            title = await page.title()
            await self._check_scope()
            # Last, over what was just read: a page that is sealed by now gives none of it.
            if await self._survey():
                return PageSnapshot(_without_query(page.url), "", WAITS)
        except self._browser.error as error:
            await self._check_scope()  # an aborted navigation surfaces as a Playwright error
            # First line only: the call log that follows can quote page content.
            raise BrowserError(_reason(error)) from error
        except RefError as error:
            raise BrowserError(str(error)) from error
        except TimeoutError as error:
            raise BrowserError("the page did not answer in time") from error
        return PageSnapshot(redact_url(page.url), title, text)

    async def _loaded(self, page: Any) -> bool:
        """Wait for the load event, but not for ever."""
        assert self._browser is not None
        try:
            await page.wait_for_load_state("load", timeout=self.load_ms)
        except self._browser.error as error:
            if "Timeout" not in str(error):
                raise
            return False
        return True

    async def _check_scope(self) -> None:
        url = self._blocked
        tab = "" if self._selected is None else self._selected.id
        if url is None:
            url = str(self._page.url)
            if url == "about:blank":
                if await self._blank_of_another(self._cdp):
                    await self._blank()
                    raise BrowserError(_ANOTHERS)
                return
            if url.startswith("chrome-error:"):
                await self._blank()
                raise BrowserError("a página não pôde ser carregada")
            if route_decision(url, True, True, self.is_allowed) == "continue":
                return
        if self._blocked is not None:
            await self._error_page()
        self._blocked = None
        await self._blank()
        blocked = NavigationBlocked(url)
        blocked.tab = tab
        raise blocked

    async def _blank_of_another(self, cdp: Any) -> bool:
        """For a tab whose address is blank: whether a site out of scope made it."""
        tree = await _bounded(cdp.send("Page.getFrameTree"))
        origin = str(tree["frameTree"]["frame"]["securityOrigin"])
        return origin != _OPAQUE and not self._frame_allowed(origin)

    def _check_site(self) -> None:
        held = held_site.get()
        if held is not None and self.site != held:
            raise BrowserError(_MOVED)

    async def _target(self, page: Any, selector: str) -> Any:
        """``_element`` to be acted on. Looked at once it is found, as looking for it may
        outlast the page: what is found on an earlier document cannot be acted on in a later one.
        """
        element = await self._element(page, selector)
        self._check_site()
        return element

    async def _fill(self, page: Any, selector: str, text: str) -> None:
        element = await self._target(page, selector)
        await _bounded(self._refs.type_element(self._cdp, element, text))

    async def _click(self, page: Any, selector: str) -> None:
        element = await self._pressable(page, selector)
        await _bounded(self._refs.click_element(self._cdp, element))

    async def _pressable(self, page: Any, selector: str) -> Any:
        """The element of ``selector``, once it is ready to be pressed."""
        element = await self._target(page, selector)
        for state in ("visible", "enabled", "stable"):
            await element.wait_for_element_state(state)
        return element

    async def _visible_text(self, page: Any) -> str:
        if not await page.locator("body").count():  # not there yet, or a document without one
            return ""
        return clean_text(await self._on_element(page, "body", "inner_text"))

    async def _survey(self) -> bool:
        """Note the password fields; whether one is filled in."""
        # No timeout of its own: only the deadline closes the browser, and a shorter one here
        # would fail every action on a hung page for ever, never reaching it.
        context = self._browser_context()
        return await self._refs.survey(context, self._page, self._cdp)

    async def _read_element(self, page: Any, selector: str) -> str:
        return clean_text(await self._on_element(page, selector, "inner_text"))

    async def _on_element(self, page: Any, selector: str, method: str, *arguments: str) -> Any:
        """Call ``method`` on the first match of ``selector``."""
        return await getattr(await self._element(page, selector), method)(*arguments)

    async def _element(self, page: Any, selector: str) -> Any:
        """The first match of ``selector``, which is always in the top document.

        The element is found once, checked, and then that same element is used.
        """
        assert self._browser is not None
        try:
            element = await _locate(page, selector).first.element_handle()
        except self._browser.error as error:
            timed_out = "Timeout" in str(error)
            reason = "no element matched the selector in time" if timed_out else _BAD_SELECTOR
            raise BrowserError(reason) from error
        if await element.owner_frame() is not page.main_frame:  # a way in we do not know of
            raise BrowserError(_NO_FRAMES)
        return element

    async def _count(self, page: Any, selector: str) -> int:
        assert self._browser is not None
        try:
            return int(await _locate(page, selector).count())
        except self._browser.error as error:
            raise BrowserError(_BAD_SELECTOR) from error

    def _browser_context(self) -> Any:
        assert self._browser is not None
        return self._browser.context

    def _frame_allowed(self, url: str) -> bool:
        """Whether a frame's content may be read: same scope as a top-level navigation."""
        scoped = route_decision(url, True, True, self.is_allowed) == "continue"
        return scoped and not self.is_forbidden(url)

    async def _error_page(self) -> None:
        """Wait for the error page of a request that was failed, which can still be on its way.

        Blanking before it lands leaves ``about:blank`` pending, to cut off the next navigation.
        """
        assert self._browser is not None
        with contextlib.suppress(self._browser.error):  # none is coming: blank what is there
            await self._page.wait_for_url(_ERROR_PAGE, wait_until="commit", timeout=_STOP_S * 1000)

    async def _blank(self) -> None:
        assert self._browser is not None
        with contextlib.suppress(self._browser.error):
            await self._departing(lambda page: page.goto("about:blank"))(self._page)

    async def _ensure_page(self) -> None:
        if self._page is not None and not self._page.is_closed():
            return
        if self._live():
            raise BrowserError(_GONE)  # never act on a tab the agent did not choose
        await self._shutdown()  # the user may have closed the window
        ensure_private_dir(self.profile_dir)
        clear_staged(self._staged)  # left by a run that did not end well
        browser = await self._launch()
        self._browser = browser
        try:
            context = browser.context
            page = context.pages[0] if context.pages else await context.new_page()
            await self._guard_browser(context, browser.error)
            await self._guard_context(context)
            tab = await self._guard_page(context, page)
            self._selected = self._tabs[tab.id] = tab  # only a guarded one is used
            self._front_tab = tab
        except browser.error as error:
            await self._shutdown()
            raise BrowserError(_reason(error)) from error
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
                headless=self.windowless or (self.headless and not self._shown),
                accept_downloads=False,
                service_workers="block",  # they would answer requests behind our back
                chromium_sandbox=True,  # Playwright turns it off by default
                ignore_default_args=["--disable-popup-blocking"],  # no popup without a gesture
                args=list(LAUNCH_ARGS),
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

    def _live(self) -> list[Tab]:
        """The tabs, without those whose page is gone."""
        for tab in list(self._tabs.values()):
            if tab.page.is_closed():
                tab.dialogs.closed()
                del self._tabs[tab.id]
        return list(self._tabs.values())

    def _find(self, tab: str) -> Tab:
        if not self._live():
            raise BrowserError(_NO_TAB)
        if tab not in self._tabs:
            raise BrowserError(_UNKNOWN_TAB)  # what was given is not quoted back
        return self._tabs[tab]

    def _tab_of(self, page: Any) -> Tab | None:
        return next((tab for tab in self._tabs.values() if tab.page is page), None)

    async def _new_tab(self) -> Tab:
        """A tab of our own, made behind the others and guarded before it asks for anything.

        Never ``new_page``: it shows the page at once, and takes the keys being typed in another.
        """
        assert self._browser is not None
        errors = self._browser.error
        async with self._creating:
            context = self._browser_context()
            try:
                page = await self._made_in_background(self._live()[0].cdp)
            except (errors, TimeoutError) as error:
                raise BrowserError(_NOT_MADE) from error
            try:
                tab = await self._guard_page(context, page)
            except BaseException:  # cancelled or failed: not one to keep
                await self._close_page(page)
                raise
            self._tabs[tab.id] = tab
            return tab

    async def _made_in_background(self, cdp: Any) -> Any:
        blank = {"url": "about:blank", "background": True}
        made = await _bounded(cdp.send("Target.createTarget", blank))
        return await _bounded(self._page_of(made["targetId"]))

    def _page_of(self, target: str) -> asyncio.Future[Any]:
        """The page of a target, once the context has it."""
        if target not in self._born:
            self._born[target] = asyncio.get_running_loop().create_future()
        return self._born[target]

    async def _discard(self, tab: Tab) -> None:
        self._tabs.pop(tab.id, None)
        tab.dialogs.closed()
        await self._close_page(tab.page)

    async def _leave(self, tab: Tab) -> None:
        """Close ``tab`` as a person would, so that a page asking to stay is heard of."""
        assert self._browser is not None
        tab.dialogs.departing = True
        with contextlib.suppress(self._browser.error, TimeoutError):
            await asyncio.wait_for(tab.page.close(run_before_unload=True), _STOP_S)
            async with asyncio.timeout(self.tab_s):
                while not tab.page.is_closed():  # noqa: ASYNC110
                    await asyncio.sleep(0.02)
        await self._discard(tab)  # whatever it did, it goes

    async def _close_page(self, page: Any) -> None:
        if self._browser is None:  # closed meanwhile, and the page with it
            return
        with contextlib.suppress(self._browser.error, TimeoutError):
            await asyncio.wait_for(page.close(), _STOP_S)

    async def _front(self) -> None:
        """Show the selected tab, as only ``tab_select`` and ``tab_open`` ask to: nothing else
        comes to the front. Not over a tab where someone may be typing a password, whose keys
        would go to this one.
        """
        assert self._browser is not None
        target = self._selected
        if target is None:
            return
        others = [tab for tab in self._live() if tab is not target]
        if any(await asyncio.gather(*(self._may_hold_password(tab) for tab in others))):
            return
        # The one in front again, last: nothing slow comes between its answer and the raise.
        if self._front_tab in others and await self._may_hold_password(self._front_tab):
            return
        with contextlib.suppress(self._browser.error, TimeoutError):
            await asyncio.wait_for(target.page.bring_to_front(), self.tab_s)
            self._front_tab = target

    async def _check_closable(self, closing: Tab) -> None:
        """Closing shows another tab, so none is closed while a password may be being typed.
        One that stopped answering can still be got rid of, unless it may be the one.
        """
        tabs = self._live()
        looks = await asyncio.gather(*(self._password_in(tab, self.tab_s) for tab in tabs))
        hung = looks[tabs.index(closing)] is None and not closing.refs.saw_password
        if not hung and any(look is not False for look in looks):
            raise BrowserError(_KEPT)

    async def _may_hold_password(self, tab: Tab) -> bool:
        """Whether a password is filled in on ``tab``, or may be: one that does not answer in
        time may, and so may one too large to be looked through.
        """
        return await self._password_in(tab, self.front_s, unreadable=True) is not False

    async def _password_in(self, tab: Tab, bound: float, unreadable: bool = False) -> bool | None:
        """Whether a password is filled in on ``tab``; ``None`` if it does not answer within
        ``bound``. One that cannot be looked through has one if it ever had a password field,
        or if ``unreadable`` says so. Frames outside the scope are not looked into.
        """
        assert self._browser is not None
        if tab.dialogs.open:  # it answers nothing meanwhile
            return tab.refs.saw_password
        survey = tab.refs.survey(self._browser_context(), tab.page, tab.cdp)
        task = asyncio.ensure_future(survey)
        done, _ = await asyncio.wait({task}, timeout=bound)
        if not done:
            _give_up(task)
            return None
        try:
            return task.result()
        except RefError:  # too large
            return unreadable or tab.refs.saw_password
        except (self._browser.error, TimeoutError):
            return tab.refs.saw_password

    async def _listing(self) -> PageSnapshot:
        tabs = self._live()
        if not tabs:
            raise BrowserError(_NO_TAB)
        lines = await asyncio.gather(*(self._describe(tab) for tab in tabs))  # at the same time
        return PageSnapshot("", "", "\n".join(lines))

    async def _describe(self, tab: Tab) -> str:
        """One line of the list; a tab that does not answer is waited for only so long."""
        task = asyncio.ensure_future(self._glance(tab))
        done, _ = await asyncio.wait({task}, timeout=self.tab_s)
        name = f"{tab.id} (selected)" if tab is self._selected else tab.id
        if done:
            return f"{name}: {task.result()}"
        _give_up(task)
        return f"{name}: (not answering) {_address(str(tab.page.url))}"

    async def _glance(self, tab: Tab) -> str:
        """Title and address of a tab, by the rules of reading it."""
        assert self._browser is not None
        page = tab.page
        url = str(page.url)
        if tab.blocked is not None:
            return f"(stopped on its way off the approved sites) {_address(tab.blocked)}"
        if tab.dialogs.open:
            why = "a dialog is open"
        elif url.startswith("chrome-error:"):
            why = "not loaded"
        elif url != "about:blank" and not self._frame_allowed(url):
            why = "outside the approved sites"
        else:
            try:
                title = " ".join((await page.title()).split())[:_MAX_TITLE]
                # Last: a tab that is sealed by now says no title.
                context = self._browser_context()
                if await tab.refs.survey(context, page, tab.cdp):
                    why = "a password is filled in"
                elif str(page.url) == "about:blank" and await self._blank_of_another(tab.cdp):
                    why = "outside the approved sites"  # its title was another site's
                else:
                    shown = redact_url(str(page.url))
                    if len(shown) > _MAX_ADDRESS:
                        shown = _address(str(page.url))
                    return f"{json.dumps(title, ensure_ascii=False)} {shown}"
            except (self._browser.error, RefError, TimeoutError):
                why = "could not be looked through"
        return f"({why}) {_address(str(page.url))}"

    def _tell(self, told: str, bare: str = "") -> None:
        if not self._theirs:
            self._note(told, bare)

    def _note(self, told: str, bare: str = "") -> None:
        """``_tell`` for what is the agent's even while the person has the browser."""
        note = (told, bare or told)
        if note not in self._notes and len(self._notes) < _MAX_NOTES:
            self._notes.append(note)

    async def _window_arrived(self, context: Any, other: Any, *, returning: bool = False) -> None:
        """A page came up: one of our tabs being made, or a popup's, read, closed and decided on."""
        assert self._browser is not None
        errors = self._browser.error
        if self._lent:  # the person's own popups and tabs work as in any browser
            self._watch_closing(other)
            return
        info: dict[str, str] = {}
        with contextlib.suppress(errors, TimeoutError):
            info = await asyncio.wait_for(self._target_of(context, other), self.tab_s)
        ours = "" if info.get("openerId") else info.get("targetId", "")
        if ours and not self._page_of(ours).done():
            self._page_of(ours).set_result(other)
        async with self._creating:  # one of our own is a tab once this is free
            self._born.pop(ours, None)
        if self._tab_of(other) is not None:
            return
        await self._close_page(other)
        if info.get("openerId") and info.get("url") and not (returning or self._returning):
            await self._popup(info["url"], info.get("openerFrameId", ""))

    async def _target_of(self, context: Any, page: Any) -> dict[str, str]:
        cdp = await context.new_cdp_session(page)
        answer = await cdp.send("Target.getTargetInfo")
        info: dict[str, str] = answer["targetInfo"]
        return info

    async def _popup(self, url: str, frame: str) -> None:
        """Open ``url``, which the document of ``frame`` asked a popup for, if it may be."""
        if self._browser is None:  # closing
            return
        tab = next((tab for tab in self._live() if url in tab.clicked), None)
        if tab is not None:
            tab.clicked.remove(url)  # one gesture, one popup
        if not self._frame_allowed(url):
            self._popup_blocked(url, _AWAY_POPUP)
        elif tab is None or not await self._opened_in_scope(tab, frame):
            self._popup_blocked(url, _UNCLICKED_POPUP)
        elif url in self._forms:
            self._tell("a popup that sends a form was closed")
        elif self.full or self._reopened >= _MAX_TABS:  # also those that close themselves
            self._tell(f"popups beyond the limit of {_MAX_TABS} tabs were closed")
        else:
            self._reserved += 1
            self._reopened += 1
            await self._reopen(url)

    async def _opened_in_scope(self, tab: Tab, frame: str) -> bool:
        """A frame of another process is not found, and so is refused."""
        assert self._browser is not None
        with contextlib.suppress(self._browser.error, TimeoutError):
            return await asyncio.wait_for(tab.refs.document_in_scope(tab.cdp, frame), self.tab_s)
        return False

    def _popup_blocked(self, url: str, why: str) -> None:
        if self._theirs:
            return
        try:
            url_host(url)
        except ValueError:
            return  # no address of the web: just closed
        # Up to the path: the query of what a page opens may be what was typed into it.
        told = f"{why}: {_address(url)}; open it with santo_browser_tab_open if you need it"
        said = [note for note, _ in self._notes]
        if told in said:
            return
        if sum(note.startswith((_AWAY_POPUP, _UNCLICKED_POPUP)) for note in said) >= _MAX_TABS:
            self._tell("more popups were blocked")
            return
        self._tell(told, why)
        self.on_popup_blocked(url)

    async def _reopen(self, url: str) -> None:
        """Load a popup's address in a tab of our own, which is not selected."""
        assert self._browser is not None
        errors = self._browser.error
        try:
            try:
                tab = await self._new_tab()
                self._unsettled.add(tab.id)
            finally:
                self._reserved -= 1
        except (errors, BrowserError, TimeoutError):
            return  # the browser is going away
        try:
            await self._load_popup(tab, url)
        finally:
            self._unsettled.discard(tab.id)

    async def _load_popup(self, tab: Tab, url: str) -> None:
        assert self._browser is not None
        errors = self._browser.error
        bare = f"a page opened a new tab {tab.id}"
        note = (f"{bare}: {_address(url)}", bare)
        self._tell(*note)
        with contextlib.suppress(errors):  # as any page that failed to load, it stays
            # From the tab's own blank document, never ``goto``: that is the person going there,
            # and sends SameSite=Strict cookies to an address a page chose. This is cross-site.
            async with tab.page.expect_navigation(wait_until="commit"):
                # Asked over CDP, which unlike Playwright says nobody clicked (Sec-Fetch-User).
                await tab.cdp.send(
                    "Runtime.evaluate", {"expression": f"location.href = {json.dumps(url)}"}
                )
        if tab.blocked is not None:  # a redirect tried to leave the approved sites
            if note in self._notes:
                self._notes.remove(note)
            self._popup_blocked(tab.blocked, _AWAY_POPUP)
            await self._discard(tab)

    async def _popups_loaded(self) -> None:
        """Wait for the popups no answer has waited for, so that a slow one costs only once."""
        fresh = self._popups - self._awaited
        if fresh:
            self._awaited |= fresh
            await asyncio.wait(fresh, timeout=self.popup_s)

    async def _guard_browser(self, context: Any, error: _Error) -> None:
        """What holds for the browser as a whole, told over a session of its own."""
        cdp = await _bounded(context.browser.new_browser_cdp_session())
        await _bounded(refuse_site_permissions(cdp, error))
        if self.downloads is not None:
            source = partial(self._shows_in_scope, cdp)
            await _bounded(
                self.downloads.watch(
                    cdp,
                    error=error,
                    source=source,
                    allowed=self.is_allowed,
                    forbidden=self.is_forbidden,
                    tell=self._note,  # it never hears of what the person downloads
                )
            )

    async def _shows_in_scope(self, browser: Any, frame: str) -> bool:
        """Whether ``frame`` holds a page in scope, or is a tab of ours with a blank one, which
        only the tools take anywhere.
        """
        assert self._browser is not None
        for tab in self._live():
            frames: dict[str, Any] = {}
            with contextlib.suppress(self._browser.error, TimeoutError):
                frames = await asyncio.wait_for(frames_of(tab.cdp), self.tab_s)
            if frame in frames:
                info = frames[frame][1]
                # Blank and made by nobody: only the tools take a tab anywhere from there.
                main = frame == next(iter(frames))
                blank = main and info["url"] == "about:blank" and info["securityOrigin"] == _OPAQUE
                return blank or tab.refs.in_scope(info)
        with contextlib.suppress(self._browser.error, TimeoutError):  # a process of its own
            targets = await _bounded(browser.send("Target.getTargets"))
            for target in targets["targetInfos"]:
                if target["targetId"] == frame and target["type"] == "iframe":
                    return self._frame_allowed(target["url"])
        return False

    async def _guard_context(self, context: Any) -> None:
        """Install what holds for every page: popups are inert, whatever they are asked to show."""
        assert self._browser is not None
        errors = self._browser.error

        async def on_route(route: Any) -> None:
            request = route.request
            decision = "abort" if self.is_forbidden(request.url) else "continue"
            if request.is_navigation_request() and not self._lent:
                try:
                    frame = request.frame
                except errors:  # a popup that has no page yet
                    decision = "abort"
                    if request.method != "GET":
                        self._forms.append(request.url)
                else:
                    tab = self._tab_of(frame.page)
                    if tab is None:  # a popup: nothing is loaded into it
                        decision = "abort"
                        if frame.parent_frame is None and request.method != "GET":
                            self._forms.append(request.url)
                    else:
                        main = frame is tab.page.main_frame
                        if route_decision(request.url, True, main, self.is_allowed) == "abort":
                            decision = "abort"
                        if main and decision == "abort":
                            self._stopped(tab, request.url)
            with contextlib.suppress(errors):  # the page may be gone already
                if decision == "abort":
                    await route.abort("blockedbyclient")
                else:
                    await route.continue_()

        def on_page(other: Any) -> asyncio.Task[None]:
            # One of the popups an answer waits for, from the moment its window is known.
            arrived = self._window_arrived(context, other, returning=self._returning)
            task = asyncio.ensure_future(arrived)
            self._popups.add(task)
            task.add_done_callback(self._popups.discard)
            task.add_done_callback(self._awaited.discard)
            return task

        await context.route("**/*", on_route)
        context.on("page", on_page)
        # With a listener, Playwright answers no dialog by itself, in the person's windows too.
        context.on("dialog", lambda dialog: None)
        context.on("close", lambda *_: self.on_closed() if self._lent else None)

    def _stopped(self, tab: Tab, url: str) -> None:
        """``tab`` was kept from going to ``url``. What a page does while it is being taken back
        is the person's doing: the address is forgotten, and the tab with it.
        """
        if self._returning:
            tab.strayed = True
        else:
            tab.blocked = url

    async def _guard_page(self, context: Any, page: Any) -> Tab:
        """Make ``page`` a tab: off-scope documents are never requested by it."""
        assert self._browser is not None
        errors = self._browser.error
        page.set_default_timeout(_ACTION_TIMEOUT_MS)
        page.set_default_navigation_timeout(_NAVIGATION_TIMEOUT_MS)
        cdp = await context.new_cdp_session(page)
        tree = await cdp.send("Page.getFrameTree")
        main_frame_id = tree["frameTree"]["frame"]["id"]
        name = f"t{next(self._tab_numbers)}"
        refs = self._new_refs()
        dialogs = Dialogs(
            name,
            cdp,
            errors,
            numbers=self._dialog_numbers,
            answer_s=self.dialog_s,
            in_scope=self._frame_allowed,
            may_hold_password=lambda: refs.may_hold_password(tab.pressing),
            tell=self._tell,
        )
        tab = Tab(name, page, cdp, refs, dialogs, intercepting=[cdp])

        async def on_paused(event: Any) -> None:
            url = event["request"]["url"]
            main = event.get("frameId") == main_frame_id
            answer: dict[str, str] = {"requestId": event["requestId"]}
            method = "Fetch.continueRequest"
            out_of_scope = not self._lent and (
                route_decision(url, True, main, self.is_allowed) == "abort"
            )
            if out_of_scope or self.is_forbidden(url):
                if main and not self._lent:
                    self._stopped(tab, url)
                method, answer["errorReason"] = "Fetch.failRequest", "BlockedByClient"
            with contextlib.suppress(errors):
                await cdp.send(method, answer)

        others: dict[Any, Any] = {}  # frame -> the session of its own process
        guarding: set[asyncio.Task[None]] = set()

        async def guard_frame(frame: Any) -> None:
            """Intercept the file choosers of a frame that lives in a process of its own."""
            with contextlib.suppress(errors):  # same process as its parent, or gone
                session = await context.new_cdp_session(frame)
                await forget_frame(frame)
                others[frame] = session
                tab.intercepting.append(session)
                session.on("Page.fileChooserOpened", partial(on_chooser, session))
                await session.send("Page.enable")
                if not self._lent:  # nothing awaited from here to the send
                    await session.send("Page.setInterceptFileChooserDialog", {"enabled": True})

        async def forget_frame(frame: Any) -> None:
            if old := others.pop(frame, None):
                if old in tab.intercepting:
                    tab.intercepting.remove(old)
                with contextlib.suppress(errors):
                    await old.detach()

        async def guard_frames() -> None:
            for frame in list(others):
                await forget_frame(frame)
            children = [frame for frame in page.frames if frame is not page.main_frame]
            await asyncio.gather(*map(guard_frame, children))

        def on_navigated(frame: Any) -> None:
            if frame is not page.main_frame:  # those of other processes are heard of only here
                tab.refs.new_document()
                if self._lent:  # guarded at the hand-back
                    return
                task = asyncio.ensure_future(guard_frame(frame))
                guarding.add(task)
                task.add_done_callback(guarding.discard)
            else:
                tab.refs.clear()  # also same-document navigations (history, hash)
                tab.chooser = None

        def on_chooser(session: Any, event: Any) -> None:
            # One that no tool asked for is only cancelled: it is not shown while intercepted.
            if tab.acting and "backendNodeId" in event:
                tab.chooser = session, event["frameId"], event["backendNodeId"]
                self._tell(f"tab {tab.id}: {_CHOOSER}")

        def on_window(event: Any) -> None:
            if self._theirs or self._tabs.get(tab.id) is not tab:  # or a tab that is gone
                return
            if event["userGesture"]:
                tab.clicked.append(event["url"])
            else:  # Chrome opens nothing for it: this is all there is to tell
                why = _UNCLICKED_POPUP if self._frame_allowed(event["url"]) else _AWAY_POPUP
                self._popup_blocked(event["url"], why)

        tab.guard_frames = guard_frames
        cdp.on("Page.windowOpen", on_window)
        # New documents only, unlike Playwright's word, and in order with the dialogs'.
        cdp.on("Page.frameNavigated", lambda event: tab.refs.new_document())
        cdp.on("Page.fileChooserOpened", partial(on_chooser, cdp))
        cdp.on("Page.javascriptDialogOpening", dialogs.opened)
        cdp.on("Page.javascriptDialogClosed", dialogs.closed)
        page.on("dialog", lambda dialog: None)  # or Playwright dismisses each one by itself
        await cdp.send("Page.enable")
        # Always: a page may ask for one by a timer, long after the action that let it.
        await cdp.send("Page.setInterceptFileChooserDialog", {"enabled": True})
        cdp.on("Fetch.requestPaused", on_paused)
        document = {"urlPattern": "*", "resourceType": "Document", "requestStage": "Request"}
        await cdp.send("Fetch.enable", {"patterns": [document]})
        page.on("framenavigated", on_navigated)
        return tab

    async def _shutdown(self) -> None:
        popups = set(self._popups)
        for task in popups:
            task.cancel()
        if popups:
            await asyncio.wait(popups, timeout=_STOP_S)
        browser, self._browser = self._browser, None
        self._lent, self._frozen = False, None
        # Copies of what was uploaded, which the browser may read until it closes.
        self._selected = None
        for tab in self._tabs.values():
            tab.dialogs.closed()
        self._tabs.clear()
        self._notes.clear()
        self._reserved = self._reopened = 0
        self._forms.clear()
        self._born.clear()
        self._front_tab = None
        self._awaited.clear()
        self._unsettled.clear()
        if browser is None:
            return
        self._shown = False
        for close in (browser.context.close, browser.stop):
            with contextlib.suppress(browser.error, TimeoutError):
                await asyncio.wait_for(close(), _STOP_S)
        clear_staged(self._staged)
        if self.downloads is not None:
            await self.downloads.closed()
