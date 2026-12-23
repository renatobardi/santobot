"""The page as an accessibility tree, and acting on the elements it numbers.

Everything goes through CDP: the reference table lives here, where the page's scripts cannot
reach it, and the little script that touches an element runs in an isolated world.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import re
import secrets
import urllib.parse
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, TypeVar

_T = TypeVar("_T")
_MAX_TREE = 20_000
_MAX_VALUE = 500
_INTERACTIVE = frozenset(
    {
        "button",
        "checkbox",
        "combobox",
        "link",
        "listbox",
        "menuitem",
        "menuitemcheckbox",
        "menuitemradio",
        "option",
        "radio",
        "searchbox",
        "slider",
        "spinbutton",
        "switch",
        "tab",
        "textbox",
        "treeitem",
    }
)
_PLAIN = frozenset(("generic", "none"))  # shown only when they have a name
_HIDDEN = frozenset(("RootWebArea", "InlineTextBox", "LineBreak"))
_STATES = (
    "checked",
    "pressed",
    "selected",
    "expanded",
    "disabled",
    "readonly",
    "required",
    "focused",
    "invalid",
    "level",
)

TYPED_BY_PERSON = "password fields are typed by the person, not by the agent"
OUTSIDE = "a frame outside the approved sites"
_THREW = "the element could not be acted on: the page does not let it be"
_DOUBT = (
    "an earlier press may have landed elsewhere than on its element: take a new "
    "santo_browser_snapshot first"
)
# What a press reached, as the document it was meant for saw it. Pointer events, as a page may
# cancel the mouse ones; they are not heard if the press went into a frame.
_HEAR_PRESS = """function () {
  const heard = globalThis.santoPress = {};
  // Only the browser's own events: a page can dispatch as many of its own as it likes.
  addEventListener('pointerdown', event => {
    if (event.isTrusted) heard.down ??= event.composedPath()[0];
  }, true);
  addEventListener('pointerup', event => { if (event.isTrusted) heard.up = true; }, true);
}"""
# Where the keys of one press went, as the document they were meant for saw it.
_HEAR_KEYS = """function () {
  const heard = globalThis.santoKeys = [];
  addEventListener('keydown', event => {
    if (event.isTrusted) heard.push(event.composedPath()[0]);
  }, true);
}"""
_FOCUSED = "function () { return this.getRootNode().activeElement === this; }"
_HEARD_KEYS = """function (count) {
  const heard = globalThis.santoKeys;
  return heard.length >= count && heard.slice(0, count).every(target => target === this);
}"""
# While the person signs in the page is sealed: whatever the agent could read, do or ask with the
# password on it is a way to learn it.
WAITS = (
    "a password is filled in on this page: the person finishes signing in. You may wait for the "
    "page to load (santo_browser_wait with no argument) or leave it (santo_browser_open, back, "
    "forward, reload)"
)
_MASK = "[password]"
_MIN_MASKED = 4  # characters: hiding every "a" or "12" would blank the page
# A page decides how many password fields it has and how long their values are.
_MAX_PASSWORDS = 20  # remembered in a session; a page that brings more stays off limits
_MAX_PASSWORD = 1000  # characters remembered of each
# Characters the agent may type once a password was seen: enough for ordinary forms. Masking says
# whether a guess put on the page was right, so guesses must not be free.
_MAX_TYPED_AFTER = 500
_TEXT_NODE = 3
# DOM nodes a page may have to be looked through: past it, memory and time grow out of hand.
_MAX_NODES = 50_000
_TOO_LARGE = (
    f"page too large to be looked through (over {_MAX_NODES} DOM nodes), so it is neither read "
    "nor acted on: open another page"
)
# Cheap enough for every poll of a wait; the full look is the survey's.
_COUNT = "document.getElementsByTagName('*').length"
_FILLED_NOW = (
    "[...document.querySelectorAll('input[type=password], input[autocomplete$=-password i]')]"
    ".some(field => field.value !== '')"
)
_YIELD_EVERY = 200  # nodes: a long loop lets the event loop turn, so that the deadline can fire
# A field with one of these, or of type password, holds what only the person may type and see.
_AUTOCOMPLETE = frozenset(("current-password", "new-password"))
# Never by tag name: a prefix (``x:input``) or an XHTML document changes how it reads.
_ONLY_THEIRS = r"""const secret = node => node instanceof HTMLInputElement
  && (node.type === 'password'
  || /(^|\s)(current|new)-password(\s|$)/i.test(node.getAttribute('autocomplete') || ''));"""
_IS_SECRET = "function () {" + _ONLY_THEIRS + " return secret(this); }"

# Playwright's fill follows a label to its field, and so does typing by selector here.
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
_FIELD = "function () {" + _FIELD_OF + " return fieldOf(this); }"
# Native methods taken from the prototype: a <form> hands out its inputs under their names, so
# ``form.parentNode`` can be made to point back inside and walking it would never end.
_CONTAINS = """function (node) {
  const { contains, getRootNode } = Node.prototype;
  while (node) {
    if (contains.call(this, node)) return true;
    const root = getRootNode.call(node);
    node = root instanceof ShadowRoot ? root.host : null;  // one step out of each shadow tree
  }
  return false;
}"""
_VISIBLE = """function () {
  const box = this.getBoundingClientRect();
  return box.width > 0 && box.height > 0 && getComputedStyle(this).visibility === 'visible';
}"""
_CHECKED = """function () {
  if (this.matches('input[type=checkbox], input[type=radio]')) return this.checked;
  const state = this.getAttribute('aria-checked');
  return state === null ? null : state === 'true';
}"""
_IS_RADIO = """function () {
  return this.type === 'radio' || this.getAttribute('role') === 'radio';
}"""
_SELECT = """function (wanted, byLabel) {
  if (!(this instanceof HTMLSelectElement)) return 'the element is not a list of options';
  if (this.matches(':disabled')) return 'the element is disabled';
  const found = [...this.options].find(o => (byLabel ? o.label.trim() : o.value) === wanted);
  if (!found) return 'no option has that ' + (byLabel ? 'label' : 'value');
  if (found.matches(':disabled')) return 'that option is disabled';
  for (const option of this.options) option.selected = option === found;
  this.dispatchEvent(new Event('input', {bubbles: true}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return '';
}"""
# Writes into ``this``, never into whatever has the focus: the whole check and the write run in
# one go, and a page that moves the focus later moves it away from nothing.
_WRITE = (
    "function (text) {"
    + _ONLY_THEIRS
    + """
  if (this.matches(':disabled')) return 'the field is disabled';
  if (this.readOnly) return 'the field is read-only';
  const types = ['text', 'search', 'email', 'url', 'tel', 'password', 'number',
    'date', 'time', 'datetime-local', 'month', 'week', 'color', 'range'];
  const field = this instanceof HTMLTextAreaElement
    || (this instanceof HTMLInputElement && types.includes(this.type));
  if (!field && !this.isContentEditable) return 'the element does not take text';
  if (secret(this)) return 'password';
  this.focus();
  if (this.getRootNode().activeElement !== this) return 'the element did not take the focus';
  if (secret(this)) return 'password';  // some pages switch the type on focus
  if (!field) {  // editing hosts have no value: a real edit, which their editors understand
    this.ownerDocument.getSelection().selectAllChildren(this);
    this.ownerDocument.execCommand(text ? 'insertText' : 'delete', false, text);
    return '';
  } else {
    const before = this.value;
    this.value = this.maxLength >= 0 ? text.slice(0, this.maxLength) : text;
    if (text && this.value === '') {
      this.value = before;
      return 'the element does not take that value';
    }
  }
  this.dispatchEvent(new InputEvent('input', {bubbles: true, composed: true,
    inputType: text ? 'insertReplacementText' : 'deleteContentBackward', data: text || null}));
  this.dispatchEvent(new Event('change', {bubbles: true}));
  return '';
}"""
)


class RefError(Exception):
    """A reference or element that cannot be acted on; the message is shown to the agent."""


def _stale(ref: str) -> RefError:
    return RefError(
        f"stale or unknown reference {ref}: the page changed; take a new santo_browser_snapshot"
    )


@dataclass(frozen=True)
class _Target:
    cdp: Any  # the session of the frame's process
    frame: str
    loader: str  # changes when the frame gets a new document
    node: int
    role: str
    name: str


def _value(node: dict[str, Any], key: str) -> str:
    return str(node.get(key, {}).get("value", ""))


def _quote(text: str) -> str:
    """One line, escaped: page text cannot pass for another line of the tree."""
    text = " ".join(text.split())
    if len(text) > _MAX_VALUE:
        text = text[:_MAX_VALUE] + "…"
    return json.dumps(text, ensure_ascii=False)


def _properties(node: dict[str, Any]) -> dict[str, Any]:
    return {p["name"]: p["value"].get("value") for p in node.get("properties", [])}


def _states(node: dict[str, Any]) -> str:
    properties = _properties(node)
    shown = []
    for name in _STATES:
        value = properties.get(name)
        if value is None or (name == "invalid" and value == "false"):
            continue
        if value is True:
            shown.append(name)
        elif value is not False or name == "expanded":
            shown.append(f"{name}={str(value).lower()}")
    return f" ({', '.join(shown)})" if shown else ""


async def _world(cdp: Any, frame: str) -> int:
    """A JavaScript world of our own in ``frame``: nothing the page redefines is seen there."""
    world = await cdp.send("Page.createIsolatedWorld", {"frameId": frame})
    return int(world["executionContextId"])


async def _evaluate(cdp: Any, world: int, expression: str) -> str | None:
    """The object ``expression`` evaluates to, ``None`` if it is not one."""
    answer = await cdp.send("Runtime.evaluate", {"expression": expression, "contextId": world})
    found: str | None = answer["result"].get("objectId")
    return found


def _box(quad: list[float], left: float, top: float) -> dict[str, float]:
    xs, ys = quad[0::2], quad[1::2]
    return {
        "x": left + min(xs),
        "y": top + min(ys),
        "width": max(xs) - min(xs),
        "height": max(ys) - min(ys),
    }


def _holds_frame(node: dict[str, Any], own: str) -> bool:
    """Whether a frame hangs from the node of a document of frame ``own``, whatever its name.

    A document's root element carries the id of its own frame.
    """
    return "contentDocument" in node or node.get("frameId", own) != own


def _attributes(node: dict[str, Any]) -> dict[str, str]:
    """A DOM node's attributes as CDP lists them, names and values in lower case."""
    flat = node.get("attributes", [])
    return {name.lower(): value.lower() for name, value in zip(flat[::2], flat[1::2], strict=True)}


async def _detach(sessions: list[Any]) -> None:
    for session in sessions:
        with contextlib.suppress(Exception):  # the frame is gone, and its session with it
            await session.detach()


async def _nodes(cdp: Any) -> list[dict[str, Any]]:
    """The nodes of the documents in the session's process, shadow trees included.

    As a flat list: asked for as a tree, a deeply nested page overflows the protocol's encoder.
    """
    await cdp.send("DOM.getDocument", {"depth": 0})  # the flat list needs the DOM to be known
    whole = {"depth": -1, "pierce": True}
    nodes: list[dict[str, Any]] = (await cdp.send("DOM.getFlattenedDocument", whole))["nodes"]
    if len(nodes) > _MAX_NODES:
        raise RefError(_TOO_LARGE)
    return nodes


def _parents(nodes: list[dict[str, Any]]) -> dict[int, int]:
    """Node id -> the node it hangs from: its parent, its host or the frame holding it."""
    parents = {}
    for node in nodes:
        if "parentId" in node:
            parents[node["nodeId"]] = node["parentId"]
        inner = [*node.get("shadowRoots", []), *node.get("pseudoElements", [])]
        if "contentDocument" in node:
            inner.append(node["contentDocument"])
        parents.update({child["nodeId"]: node["nodeId"] for child in inner})
    return parents


def _nearest(node_id: int, parents: dict[int, int], known: dict[int, _T], default: _T) -> _T:
    """What ``known`` says of the node or of the closest one it hangs from; answers are kept."""
    path = []
    while node_id not in known and node_id in parents:
        path.append(node_id)
        node_id = parents[node_id]
    answer = known.get(node_id, default)
    known.update(dict.fromkeys(path, answer))
    return answer


async def _frames(cdp: Any) -> dict[str, tuple[Any, dict[str, Any]]]:
    """Frame id -> (session, CDP frame) for every frame living in the session's process."""
    pending = [(await cdp.send("Page.getFrameTree"))["frameTree"]]
    frames = {}
    while pending:
        tree = pending.pop()
        frames[tree["frame"]["id"]] = (cdp, tree["frame"])
        pending.extend(tree.get("childFrames", []))
    return frames


class References:
    """The latest snapshot's elements; numbers are never reused within a session."""

    def __init__(self, allowed: Callable[[str], bool]) -> None:
        self._allowed = allowed
        self._numbers = itertools.count(1)
        self._targets: dict[str, _Target] = {}
        self._main: Any = None  # the session of the top page's process
        # (loader, backend node) of every password field seen; a new document has a new loader.
        self._secrets: set[tuple[str, int]] = set()
        # (loader, "id" or "name", value) of those: a field put in the place of one is one.
        self._names: set[tuple[str, str, str]] = set()
        self._values: set[str] = set()  # what they held; never logged, never handed out
        self._last: dict[tuple[str, int], str] = {}  # field -> what it was last seen holding
        self._mask: re.Pattern[str] | None = None  # all of ``_values``, in every spelling
        self._flooded: set[str] = set()  # loaders of top documents with more than fit
        self.shows = False  # whether the page, at the last look, held one of ``_values``
        self._typed = 0  # characters written since a password was first seen
        self._doubtful = False  # a press may have landed elsewhere since the last snapshot
        self._sessions: list[Any] = []  # one per out-of-process frame

    def redact(self, text: str) -> str:
        """``text`` without any password seen on the page, however it is capitalised."""
        return text if self._mask is None else self._mask.sub(_MASK, text)

    def _remember(self, value: str, field: tuple[str, int] | None = None) -> bool:
        """Keep a password, in memory only, as it may come back: page text, address, title.

        Returns whether there was room for it. What a ``field`` held before is replaced when
        this continues it: a password being typed is one password.
        """
        if len(value) < _MIN_MASKED:
            return True
        fits = len(value) <= _MAX_PASSWORD
        value = value[:_MAX_PASSWORD]
        if value in self._values:
            return fits
        before = self._last.get(field) if field else None
        if before is not None and value.startswith(before):
            self._values.discard(before)
        if len(self._values) >= _MAX_PASSWORDS:
            return False
        self._values.add(value)
        if field:
            self._last[field] = value
        forms = {
            form
            for one in self._values
            for form in (
                one,
                " ".join(one.split()),
                urllib.parse.quote(one, safe=""),
                urllib.parse.quote_plus(one),
            )
            if len(form) >= _MIN_MASKED
        }
        longest = sorted(forms, key=len, reverse=True)  # the first alternative that fits wins
        self._mask = re.compile("|".join(map(re.escape, longest)), re.IGNORECASE)
        return fits

    def forget(self) -> None:
        """Drop everything about passwords: the browser is closing."""
        self._secrets.clear()
        self._names.clear()
        self._values.clear()
        self._last.clear()
        self._flooded.clear()
        self._typed = 0
        self._doubtful = False
        self._mask = None
        self.shows = False

    def clear(self) -> None:
        self._targets = {}

    def _in_scope(self, frame: dict[str, Any]) -> bool:
        # The origin is what counts: about:blank and srcdoc inherit it, sandboxed and
        # data: documents have none. The URL is checked too, for path deny rules.
        url = frame["url"]
        web = url.startswith(("http:", "https:"))
        return self._allowed(frame["securityOrigin"]) and (not web or self._allowed(url))

    async def snapshot(self, context: Any, page: Any, cdp: Any, selector: str | None) -> str:
        """Render the tree and replace the reference table with its elements."""
        self.clear()
        self._doubtful = False
        sessions, self._sessions = self._sessions, []
        await _detach(sessions)
        self._main = cdp
        frames = await _frames(cdp)
        main = next(iter(frames))  # the root comes first
        selected = None if selector is None else await self._subtree(cdp, selector)
        remote = False  # out-of-process frames are only looked for if there is an iframe
        targets: dict[str, _Target] = {}
        lines: list[str] = []
        size = 0

        async def document(frame_id: str, depth: int, inside: bool) -> list[Any]:
            """Stack entries for a frame's document, empty if it is not to be read."""
            session, frame = frames[frame_id]
            tree = await session.send("Accessibility.getFullAXTree", {"frameId": frame_id})
            now = (await _frames(session)).get(frame_id)
            if now is None or now[1]["loaderId"] != frame["loaderId"]:
                return []  # it navigated while being read
            nodes = {node["nodeId"]: node for node in tree["nodes"]}
            roots = [node for node in tree["nodes"] if "parentId" not in node]
            return [(frame_id, nodes, node, depth, inside, "") for node in reversed(roots)]

        stack = await document(main, 0, selected is None)
        seen = 0
        while stack:
            seen += 1
            if seen % _YIELD_EVERY == 0:
                await asyncio.sleep(0)
            frame_id, nodes, node, depth, inside, said = stack.pop()
            session, frame = frames[frame_id]
            backend = node.get("backendDOMNodeId")
            inside = inside or (frame_id == main and backend in (selected or ()))
            role, name = _value(node, "role"), _value(node, "name")
            children: list[Any] = []
            line = ""
            shown = inside and not node.get("ignored")
            secret = (frame["loaderId"], backend) in self._secrets
            if shown and role == "Iframe":
                line = "- iframe [out of scope]"
                described = await session.send("DOM.describeNode", {"backendNodeId": backend})
                child = described["node"].get("frameId")
                if child not in frames and not remote:
                    remote = True
                    frames |= await self._remote_frames(context, page, self._sessions)
                if child in frames and self._in_scope(frames[child][1]):
                    content = await document(child, depth + 1, True)
                    if content:
                        line, children = "- iframe", content
            elif shown:
                interactive = role in _INTERACTIVE or _properties(node).get("focusable") is True
                value = _value(node, "value")
                if role == "StaticText":
                    seen = " ".join(name.split()) in said
                    line = "" if seen else f"- text {_quote(self.redact(name))}"
                elif role not in _HIDDEN and (interactive or name or role not in _PLAIN):
                    line = f"- {role}" + (f" {_quote(self.redact(name))}" if name else "")
                    if interactive and backend:
                        ref = f"e{next(self._numbers)}"
                        targets[ref] = _Target(
                            session, frame_id, frame["loaderId"], backend, role, name
                        )
                        line += f" [{ref}]"
                    if value and not secret:
                        line += f" value={_quote(self.redact(value))}"
                    line += _states(node)
                    said = f"{' '.join(name.split())}\n{' '.join(value.split())}"
            if line:
                line = "  " * min(depth, 20) + line
                size += len(line) + 1
                if size > _MAX_TREE:
                    lines.append("…[truncated: pass a CSS selector to see a part of the page]")
                    break
                lines.append(line)
                depth += 1
            if not children and not secret:  # its text is what it holds
                children = [
                    (frame_id, nodes, nodes[child_id], depth, inside, said)
                    for child_id in reversed(node.get("childIds", []))
                    if child_id in nodes
                ]
            stack.extend(children)
        shown_text = "\n".join(lines)
        self._targets = {ref: t for ref, t in targets.items() if f"[{ref}]" in shown_text}
        return shown_text

    async def _subtree(self, cdp: Any, selector: str) -> set[int]:
        """DOM node ids of the first element matching ``selector`` and everything in it."""
        document = await cdp.send("DOM.getDocument", {"depth": 0})
        found = await cdp.send(
            "DOM.querySelector", {"nodeId": document["root"]["nodeId"], "selector": selector}
        )
        if not found["nodeId"]:
            raise RefError(f"no element matches the CSS selector {selector!r}")
        described = await cdp.send("DOM.describeNode", {"nodeId": found["nodeId"]})
        wanted = described["node"]["backendNodeId"]
        nodes = await _nodes(cdp)  # node ids are new from here on
        parents = _parents(nodes)
        start = next(node["nodeId"] for node in nodes if node["backendNodeId"] == wanted)
        under = {start: True}
        return {
            node["backendNodeId"]
            for node in nodes
            if _nearest(node["nodeId"], parents, under, False)
        }

    async def _remote_frames(
        self, context: Any, page: Any, sessions: list[Any]
    ) -> dict[str, tuple[Any, dict[str, Any]]]:
        frames: dict[str, tuple[Any, dict[str, Any]]] = {}
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            try:
                session = await context.new_cdp_session(frame)
            except Exception:  # noqa: S112 - same process as its parent, or detached
                continue
            sessions.append(session)
            frames |= await _frames(session)
        return frames

    async def _resolve(self, ref: str) -> tuple[_Target, str, int, dict[str, Any]]:
        """The element behind ``ref``, only if it is still what the snapshot showed."""
        target = self._targets.get(ref)
        if target is None:
            raise _stale(ref)
        try:
            found = (await _frames(target.cdp)).get(target.frame)
            if found is None or found[1]["loaderId"] != target.loader:
                raise _stale(ref)
            # A frame may have lost its scope since; the top page was checked by the caller.
            if found[1].get("parentId") and not self._in_scope(found[1]):
                raise _stale(ref)
            partial = await target.cdp.send(
                "Accessibility.getPartialAXTree",
                {"backendNodeId": target.node, "fetchRelatives": False},
            )
            node = partial["nodes"][0]
            if (_value(node, "role"), _value(node, "name")) != (target.role, target.name):
                raise _stale(ref)
            world = await _world(target.cdp, target.frame)
            element = await self._object(target, target.node, world)
            if not await self._call(target, element, "function () { return this.isConnected; }"):
                raise _stale(ref)
        except RefError:
            raise
        except Exception as error:  # the node or its frame no longer exists
            raise _stale(ref) from error
        return target, element, world, node

    async def _object(self, target: _Target, node: int, world: int) -> str:
        resolved = await target.cdp.send(
            "DOM.resolveNode", {"backendNodeId": node, "executionContextId": world}
        )
        return str(resolved["object"]["objectId"])

    async def _call(
        self,
        target: _Target,
        element: str,
        script: str,
        *others: str,
        values: tuple[object, ...] = (),
    ) -> Any:
        answer = await target.cdp.send(
            "Runtime.callFunctionOn",
            {
                "objectId": element,
                "functionDeclaration": script,
                "arguments": [{"objectId": other} for other in others]
                + [{"value": value} for value in values],
                "returnByValue": True,
            },
        )
        if "exceptionDetails" in answer:  # a script that threw did not do its work
            raise RefError(_THREW)
        return answer["result"].get("value")

    async def visible(self, ref: str) -> bool:
        target, element, _, _ = await self._resolve(ref)
        return bool(await self._call(target, element, _VISIBLE))

    async def scroll(self, ref: str, left: int, top: int) -> None:
        target, element, _, _ = await self._resolve(ref)
        by = f"{{left: {left:d}, top: {top:d}, behavior: 'instant'}}"
        await self._call(target, element, f"function () {{ this.scrollBy({by}); }}")

    async def box(self, ref: str) -> dict[str, float]:
        """Where the element is in the top page's viewport, after scrolling it into view."""
        target, _, _, _ = await self._resolve(ref)
        try:
            await target.cdp.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": target.node})
            found = await target.cdp.send("DOM.getContentQuads", {"backendNodeId": target.node})
            quad = found["quads"][0]
            left, top = await self._offset(target.cdp, self._main, self._sessions)
        except Exception as error:
            raise RefError(f"element {ref} is not visible on the page") from error
        return _box(quad, left, top)

    async def _offset(self, cdp: Any, main: Any, sessions: list[Any]) -> tuple[float, float]:
        """Where the viewport of ``cdp``'s process sits in the top page's viewport."""
        left = top = 0.0
        while cdp is not main:  # out-of-process frames measure from their own corner
            root = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]
            for parent in (main, *sessions):
                if parent is not cdp and root["parentId"] in await _frames(parent):
                    break
            owner = await parent.send("DOM.getFrameOwner", {"frameId": root["id"]})
            node = {"backendNodeId": owner["backendNodeId"]}
            content = (await parent.send("DOM.getBoxModel", node))["model"]["content"]
            left, top, cdp = left + content[0], top + content[1], parent
        return left, top

    async def survey(self, context: Any, page: Any, cdp: Any) -> bool:
        """Look through the documents in scope, closed shadow roots included.

        Remembers their password fields, and what they hold: a "show password" button cannot
        change what they are, and the value is masked wherever the page puts it, for as long as
        the browser runs: a later page may well repeat it.
        Returns whether one of them is filled in.
        """
        sessions: list[Any] = []
        try:
            frames = await self._every_frame(context, page, cdp, sessions)
            main = next(iter(frames))
            roots: dict[Any, str] = {}  # one process each, and the frame at its root
            for frame, (session, _) in frames.items():
                roots.setdefault(session, frame)
            top = frames[main][1]["loaderId"]
            written: list[str] = []  # the text and attributes of each document
            filled = False
            seen = 0
            for session, root in roots.items():
                # Counted first: asking for the nodes of a huge page is what takes the memory.
                if await self._evaluate_in(session, root, _COUNT) > _MAX_NODES:
                    raise RefError(_TOO_LARGE)
                nodes = await _nodes(session)
                parents = _parents(nodes)
                documents = {  # each frame's document -> the frame
                    n["contentDocument"]["nodeId"]: n["frameId"]
                    for n in nodes
                    if "contentDocument" in n and "frameId" in n
                }
                texts: dict[str, list[str]] = {}
                for node in nodes:
                    seen += 1
                    if seen % _YIELD_EVERY == 0:
                        await asyncio.sleep(0)
                    frame = _nearest(node["nodeId"], parents, documents, root)
                    if frame not in frames:
                        continue
                    if frame != main and not self._in_scope(frames[frame][1]):
                        continue  # nothing is read from it
                    if node.get("nodeType") == _TEXT_NODE:
                        texts.setdefault(frame, []).append(node["nodeValue"])
                    written.extend(node.get("attributes", [])[1::2])
                    if node.get("localName") != "input":
                        continue
                    loader = frames[frame][1]["loaderId"]
                    if not self._note(loader, node) or top in self._flooded:
                        continue
                    held = await self._held_by(session, frame, loader, node)
                    filled |= bool(held)
                    if not self._remember(held, (loader, node["backendNodeId"])):
                        self._flooded.add(top)
                # Joined as a selector reads them: an element's text runs across its children.
                written.extend("".join(pieces) for pieces in texts.values())
            self.shows = any(self.redact(text) != text for text in (page.url, *written))
            return filled or top in self._flooded
        finally:
            await _detach(sessions)

    async def capture(self, context: Any, page: Any, cdp: Any, area: dict[str, float]) -> bytes:
        """PNG of ``area`` of the top page's viewport: everything on screen there.

        Frames of other sites included, which is the owner's choice; only a password seen on
        the page refuses it. CDP takes it without touching the page, so nothing can react.
        """
        await self._require_no_password(context, page, cdp)
        view = (await cdp.send("Page.getLayoutMetrics"))["cssVisualViewport"]
        clip = {**area, "x": area["x"] + view["pageX"], "y": area["y"] + view["pageY"], "scale": 1}
        shot = await cdp.send("Page.captureScreenshot", {"format": "png", "clip": clip})
        await self._require_no_password(context, page, cdp)  # it may have appeared meanwhile
        return base64.b64decode(shot["data"])

    async def _require_no_password(self, context: Any, page: Any, cdp: Any) -> None:
        if await self.survey(context, page, cdp):
            raise RefError(WAITS)
        if not self._values:
            return
        sessions: list[Any] = []
        try:
            frames = await self._every_frame(context, page, cdp, sessions)
            main = next(iter(frames))
            readable = {
                frame: found
                for frame, found in frames.items()
                if frame == main or self._in_scope(found[1])
            }
            if await self._shows_value(readable):
                raise RefError("the picture would show a password that the page displays")
        finally:
            await _detach(sessions)

    async def _shows_value(self, frames: dict[str, tuple[Any, dict[str, Any]]]) -> bool:
        """Whether any text, name or value the page exposes holds a remembered password."""
        for frame, (session, _) in frames.items():
            tree = await session.send("Accessibility.getFullAXTree", {"frameId": frame})
            for number, node in enumerate(tree["nodes"]):
                if number % _YIELD_EVERY == 0:
                    await asyncio.sleep(0)
                for text in (_value(node, "name"), _value(node, "value")):
                    if not node.get("ignored") and self.redact(text) != text:
                        return True
        return False

    async def _every_frame(
        self, context: Any, page: Any, cdp: Any, sessions: list[Any]
    ) -> dict[str, tuple[Any, dict[str, Any]]]:
        """Every frame of the page as CDP reports it, processes of their own included."""
        frames = await _frames(cdp)
        if len(page.frames) > 1:
            frames |= await self._remote_frames(context, page, sessions)
        return frames

    def _note(self, loader: str, node: dict[str, Any]) -> bool:
        """Whether the DOM node is a password field, remembering it if it is one now."""
        if node.get("localName") != "input":
            return False
        secret = (loader, node["backendNodeId"])
        attributes = _attributes(node)
        hints = set(attributes.get("autocomplete", "").split())
        called = {(loader, key, attributes[key]) for key in ("id", "name") if attributes.get(key)}
        if attributes.get("type") == "password" or _AUTOCOMPLETE & hints or called & self._names:
            self._secrets.add(secret)
        if secret not in self._secrets:
            return False
        self._names |= called
        return True

    async def filled_now(self, cdp: Any) -> bool:
        """Whether a password field of the top document holds something, cheaply."""
        frame = next(iter(await _frames(cdp)))
        return await self._evaluate_in(cdp, frame, _FILLED_NOW) is True

    async def _evaluate_in(self, cdp: Any, frame: str, expression: str) -> Any:
        """The value of ``expression`` in a world of our own in ``frame``."""
        answer = await cdp.send(
            "Runtime.evaluate",
            {
                "expression": expression,
                "contextId": await _world(cdp, frame),
                "returnByValue": True,
            },
        )
        return answer["result"].get("value")

    async def _held_by(self, cdp: Any, frame: str, loader: str, node: dict[str, Any]) -> str:
        world = await _world(cdp, frame)
        target = _Target(cdp, frame, loader, node["backendNodeId"], "", "")
        element = await self._object(target, target.node, world)
        return str(await self._call(target, element, "function () { return this.value; }") or "")

    async def is_secret(self, cdp: Any, element: Any) -> bool:
        """Whether the Playwright element is a field whose value only the person may see."""
        target, found, _ = await self._adopt(cdp, element)
        if (target.loader, target.node) in self._secrets:
            return True
        return await self._call(target, found, _IS_SECRET) is True

    async def press_key(
        self,
        context: Any,
        page: Any,
        cdp: Any,
        key: str,
        send: Callable[[], Awaitable[object]],
        leaving: frozenset[str],
    ) -> None:
        """Send ``key`` to the focused element, which may be inside a frame.

        Refused if that is in a frame outside the scope, or is a password field and the key is
        not one of ``leaving``. The focus check is the last thing before the key, with nothing
        awaited in between, and where the key went is checked after it.
        """
        if self._doubtful:
            raise RefError(_DOUBT)
        frames = await _frames(cdp)
        sessions: list[Any] = []
        frame = next(iter(frames))
        try:
            while True:
                session = frames[frame][0]
                node, element = await self._focused(session, frame)
                if not _holds_frame(node, frame):
                    break
                frame = node.get("frameId", "")
                if frame not in frames:
                    frames |= await self._remote_frames(context, page, sessions)
                if frame not in frames or not self._in_scope(frames[frame][1]):
                    raise RefError(f"the focus is in {OUTSIDE}")
            if element is None:
                raise RefError("nothing on the page has the focus: click an element first")
            loader = frames[frame][1]["loaderId"]
            if self._note(loader, node) and key not in leaving:
                only = ", ".join(sorted(leaving))
                raise RefError(f"{TYPED_BY_PERSON}: only {only} there")
            target = _Target(session, frame, loader, node["backendNodeId"], "", "")
            await self._call(target, element, _HEAR_KEYS)
            if not await self._call(target, element, _FOCUSED):
                raise RefError("the focus moved: try again")
            await send()
            count = len(key.split("+"))  # the modifiers are keys too
            await self._require_heard(target, element, _HEARD_KEYS, "the focused element", count)
        finally:
            await _detach(sessions)

    async def _focused(self, cdp: Any, frame: str) -> tuple[dict[str, Any], str | None]:
        """The focused node of ``frame``'s document, through any shadow root."""
        world = await _world(cdp, frame)
        element = await _evaluate(cdp, world, "document.activeElement")
        node: dict[str, Any] = {}
        while element:
            described = {"objectId": element, "depth": 1, "pierce": True}
            node = (await cdp.send("DOM.describeNode", described))["node"]
            roots = node.get("shadowRoots", [])
            root = next((r for r in roots if r.get("shadowRootType") != "user-agent"), None)
            if root is None:
                break
            resolved = await cdp.send(
                "DOM.resolveNode",
                {"backendNodeId": root["backendNodeId"], "executionContextId": world},
            )
            answer = await cdp.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": resolved["object"]["objectId"],
                    "functionDeclaration": "function () { return this.activeElement; }",
                },
            )
            element = answer["result"].get("objectId")
        return node, element

    async def _adopt(self, cdp: Any, element: Any) -> tuple[_Target, str, int]:
        """The node behind a Playwright element of the top document, in a world of our own.

        The element is made to fire an event that only it and we know the name of. A page that
        meddles can at most point at another of its elements, and that one is then checked and
        acted on.
        """
        frame, (_, info) = next(iter((await _frames(cdp)).items()))
        world = await _world(cdp, frame)
        name = f"santo-{secrets.token_hex(16)}"
        listen = (
            f"globalThis.found = null; addEventListener('{name}', "
            "event => { found = event.composedPath()[0]; }, {capture: true, once: true})"
        )
        await _evaluate(cdp, world, listen)
        await element.dispatch_event(name)
        found = await _evaluate(cdp, world, "globalThis.found")
        if found is None:
            raise RefError("the element could not be checked: use a snapshot reference")
        node = (await cdp.send("DOM.describeNode", {"objectId": found}))["node"]
        return _Target(cdp, frame, info["loaderId"], node["backendNodeId"], "", ""), found, world

    async def type_element(self, cdp: Any, element: Any, text: str) -> None:
        """Type by a Playwright element, as ``type`` does by reference."""
        target, found, _ = await self._adopt(cdp, element)
        field = await self._field(target, found)
        node = (await cdp.send("DOM.describeNode", {"objectId": field}))["node"]
        target = replace(target, node=node["backendNodeId"])
        await self._write(target, field, text, "the element")

    async def _field(self, target: _Target, element: str) -> str:
        """The field a label stands for, or else the element itself."""
        answer = await target.cdp.send(
            "Runtime.callFunctionOn", {"objectId": element, "functionDeclaration": _FIELD}
        )
        return str(answer["result"]["objectId"])

    async def click(self, ref: str) -> None:
        """A real mouse click on the middle of the element, if nothing is on top of it."""
        target, element, world, node = await self._resolve(ref)
        if _properties(node).get("disabled"):
            raise RefError(f"element {ref} is disabled")
        await self._press(target, element, world, f"element {ref}")

    async def click_element(self, cdp: Any, element: Any) -> None:
        """Click a Playwright element of the top document, as ``click`` does by reference."""
        target, found, world = await self._adopt(cdp, element)
        await self._press(target, found, world, "the element")

    async def _press(self, target: _Target, element: str, world: int, name: str) -> None:
        """Press the mouse on the middle of the element, only if it is what is there.

        Never on a frame, or an element owning one: the press would go to the frame's document.
        The hit test is the last thing before the press, with nothing awaited in between, and
        what the press reached is checked after it.
        """
        if self._doubtful:
            raise RefError(_DOUBT)
        cdp = target.cdp
        node = {"backendNodeId": target.node}
        if await self._is_frame(target, target.node):
            raise RefError(f"{name} holds a frame: it cannot be clicked")
        try:
            await cdp.send("DOM.scrollIntoViewIfNeeded", node)
            quad = (await cdp.send("DOM.getContentQuads", node))["quads"]
            x, y = sum(quad[0][0::2]) / 4, sum(quad[0][1::2]) / 4
            view = (await cdp.send("Page.getLayoutMetrics"))["cssVisualViewport"]
            point = {"x": int(x + view["pageX"]), "y": int(y + view["pageY"])}
            within = await self._within(target)
            await self._call(target, element, _HEAR_PRESS)
            hit = await cdp.send("DOM.getNodeForLocation", point)
        except Exception as error:
            raise RefError(f"{name} is not visible on the page") from error
        if hit["frameId"] != target.frame or hit["backendNodeId"] not in within:
            raise RefError(f"{name} is covered by another element")
        click = {"x": x, "y": y, "button": "left", "clickCount": 1}
        await asyncio.gather(  # both sent at once
            cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", **click}),
            cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", **click}),
        )
        await self._require_heard(
            target,
            element,
            "function () { const heard = globalThis.santoPress; "
            f"return heard.up === true && ({_CONTAINS}).call(this, heard.down); }}",
            name,
        )

    async def _require_heard(
        self, target: _Target, element: str, script: str, name: str, *values: object
    ) -> None:
        try:
            heard = await self._call(target, element, script, values=values)
        except Exception:  # the press took the page somewhere else, its documents with it
            return
        if heard is False:
            self._doubtful = True
            raise RefError(
                f"the press may have landed elsewhere than on {name}: nothing more is pressed "
                "until a new santo_browser_snapshot"
            )

    async def _within(self, target: _Target) -> set[int]:
        """The element and what is inside it, frames and what hangs from them left out."""
        nodes = await _nodes(target.cdp)
        parents = _parents(nodes)
        start = next(node["nodeId"] for node in nodes if node["backendNodeId"] == target.node)
        under = {start: True}
        within: set[int] = set()
        for node in nodes:
            if _nearest(node["nodeId"], parents, under, False) and not _holds_frame(
                node, target.frame
            ):
                inner = [node, *node.get("pseudoElements", [])]
                within.update(one["backendNodeId"] for one in inner)
        return within

    async def _is_frame(self, target: _Target, node: int) -> bool:
        described = await target.cdp.send("DOM.describeNode", {"backendNodeId": node})
        return _holds_frame(described["node"], target.frame)

    async def select(self, ref: str, wanted: str, *, by_label: bool) -> None:
        target, element, _, _ = await self._resolve(ref)
        problem = await self._call(target, element, _SELECT, values=(wanted, by_label))
        if problem:
            raise RefError(f"cannot select in {ref}: {problem}")

    async def set_checked(self, ref: str, checked: bool) -> None:
        target, element, world, _ = await self._resolve(ref)
        await self._check_box(target, element, element, world, checked, f"element {ref}")

    async def check_element(self, cdp: Any, element: Any, checked: bool) -> None:
        """``set_checked`` by a Playwright element, which may be the box's label."""
        target, found, world = await self._adopt(cdp, element)
        box = await self._field(target, found)
        await self._check_box(target, found, box, world, checked, "the element")

    async def _check_box(
        self, target: _Target, pressed: str, box: str, world: int, checked: bool, name: str
    ) -> None:
        state = await self._call(target, box, _CHECKED)
        if state is None:
            raise RefError(f"{name} is not a checkbox or radio button")
        if state is checked:
            return
        if not checked and await self._call(target, box, _IS_RADIO):
            raise RefError(f"{name} is a radio button: check another one instead")
        await self._press(target, pressed, world, name)
        if await self._call(target, box, _CHECKED) is not checked:
            raise RefError(f"clicking {name} did not change it")

    async def type(self, ref: str, text: str) -> None:
        """Replace the content of a text field or editable element."""
        target, element, _, _ = await self._resolve(ref)
        await self._write(target, element, text, ref)

    async def _write(self, target: _Target, element: str, text: str, name: str) -> None:
        secret = (target.loader, target.node)
        if secret in self._secrets:
            raise RefError(TYPED_BY_PERSON)
        if self._values and self._typed + len(text) > _MAX_TYPED_AFTER:
            raise RefError(
                f"typing limit: at most {_MAX_TYPED_AFTER} characters once a password has been "
                "seen in this browser; the person types the rest"
            )
        problem = await self._call(target, element, _WRITE, values=(text,))
        if problem == "password":
            self._secrets.add(secret)
            raise RefError(TYPED_BY_PERSON)
        if problem:
            raise RefError(f"cannot type into {name}: {problem}")
        if self._values:
            self._typed += len(text)
