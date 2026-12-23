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
from collections.abc import Awaitable, Callable, Iterator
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

_CHANGED_INPUT = "the page or its file input changed while waiting: nothing was sent"
_GONE_CHOOSER = "the file chooser is gone: open it again, or give a ref or selector"
TYPED_BY_PERSON = "password fields are typed by the person, not by the agent"
OUTSIDE = "a frame outside the approved sites"
_THREW = "the element could not be acted on: the page does not let it be"
_DOUBT = (
    "an earlier press may have landed elsewhere than on its element: take a new "
    "santo_browser_snapshot first"
)
# Whether the events of a press reached the element, noted as each one happens: a handler may
# redraw what is inside right after. The window hears what a handler on the way stops; the
# element hears what a closed shadow root hides from the window. Only the browser's own events
# count, as a page can dispatch as many of its own as it likes.
_HEAR = """
  const listen = EventTarget.prototype.addEventListener;  // a <form> may hide its own
  const hear = (type, note) => {
    listen.call(window, type, note, true);
    listen.call(this, type, note, true);
  };
  const reached = event => event.isTrusted && event.composedPath().includes(this);
"""
# Pointer events, as a page may cancel the mouse ones; none are heard if the press went into a
# frame. The release only has to stay in the document.
_HEAR_PRESS = (
    "function () {"
    + _HEAR
    + """
  const heard = globalThis.santoPress = {};
  hear('pointerdown', event => { if (reached(event)) heard.down = true; });
  hear('pointerup', event => { if (event.isTrusted) heard.up = true; });
}"""
)
_HEARD_PRESS = "function () { const h = globalThis.santoPress; return !!(h.down && h.up); }"
_HEAR_KEYS = (
    "function () {"
    + _HEAR
    + """
  const heard = globalThis.santoKeys = new Set();
  hear('keydown', event => { if (reached(event)) heard.add(event); });
}"""
)
_FOCUSED = "function () { return this.getRootNode().activeElement === this; }"
_HEARD_KEYS = "function (count) { return globalThis.santoKeys.size >= count; }"
# While the person signs in the page is sealed: whatever the agent could read, do or ask with the
# password on it is a way to learn it.
WAITS = (
    "a password is filled in on this page: the person finishes signing in. You may wait for the "
    "page to load (santo_browser_wait with no argument) or leave it (santo_browser_open, back, "
    "forward, reload)"
)
# DOM nodes a page may have to be looked through: past it, memory and time grow out of hand.
_MAX_NODES = 50_000
_MAX_PROCESS_NODES = 4 * _MAX_NODES
_TOO_LARGE = (
    f"page too large to be looked through (over {_MAX_NODES} DOM nodes), so it is neither read "
    "nor acted on: open another page"
)
# Cheap enough for every poll of a wait; the full look is the survey's.
# Counts a document's nodes of every kind, open shadow trees included, and stops past the cap.
_COUNT = f"""(() => {{
  const shadow = Object.getOwnPropertyDescriptor(Element.prototype, 'shadowRoot').get;
  const roots = [document];
  let count = 0;
  while (roots.length) {{
    const walker = document.createTreeWalker(roots.pop());
    for (let node = walker.currentNode; node; node = walker.nextNode()) {{
      if (++count > {_MAX_NODES}) return count;
      const root = node instanceof Element && shadow.call(node);
      if (root) roots.push(root);
    }}
  }}
  return count;
}})()"""
_FILLED_NOW = (
    "[...document.querySelectorAll('input[type=password], input[autocomplete$=-password i]')]"
    ".some(field => field.value !== '')"
)
_HOLDS_SOMETHING = "function () { return this.value !== ''; }"  # all that is asked of one
# For the frames of a page to keep still long enough to be looked through: one changes process
# while it loads, and what was listed is then gone.
_RESURVEY_S = 5.0
_RESURVEY_PAUSE_S = 0.1
_YIELD_EVERY = 200  # nodes: a long loop lets the event loop turn, so that the deadline can fire
# A field with one of these, or of type password, holds what only the person may type and see.
_AUTOCOMPLETE = frozenset(("current-password", "new-password"))
# Never by tag name: a prefix (``x:input``) or an XHTML document changes how it reads.
_ONLY_THEIRS = r"""const secret = node => node instanceof HTMLInputElement
  && (node.type === 'password'
  || /(^|\s)(current|new)-password(\s|$)/i.test(node.getAttribute('autocomplete') || ''));"""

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
_VISIBLE = """function () {
  const box = this.getBoundingClientRect();
  return box.width > 0 && box.height > 0 && getComputedStyle(this).visibility === 'visible';
}"""
_FILE_KIND = """function () {
  if (!(this instanceof HTMLInputElement) || this.type !== 'file') return 'other';
  if (this.matches(':disabled')) return 'disabled';
  if (this.webkitdirectory) return 'folder';
  return this.multiple ? 'many' : 'one';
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
    named = f" {ref}" if re.fullmatch(r"e[0-9]+", ref) else ""  # anything else is not quoted
    return RefError(
        f"stale or unknown reference{named}: the page changed; take a new santo_browser_snapshot"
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


async def frames_of(cdp: Any) -> dict[str, tuple[Any, dict[str, Any]]]:
    """Frame id -> (session, CDP frame) for every frame living in the session's process."""
    pending = [(await cdp.send("Page.getFrameTree"))["frameTree"]]
    frames = {}
    while pending:
        tree = pending.pop()
        frames[tree["frame"]["id"]] = (cdp, tree["frame"])
        pending.extend(tree.get("childFrames", []))
    return frames


async def _require_small_process(session: Any) -> None:
    """Bounds what a script cannot count: closed shadow roots, other sites in the same process.

    Chrome's own count also has what earlier pages left behind, so that goes first.
    """
    if (await session.send("Memory.getDOMCounters"))["nodes"] <= _MAX_PROCESS_NODES:
        return
    await session.send("HeapProfiler.collectGarbage")
    if (await session.send("Memory.getDOMCounters"))["nodes"] > _MAX_PROCESS_NODES:
        raise RefError(_TOO_LARGE)


@dataclass(frozen=True)
class FileInput:
    """A file input and the document that owns it."""

    target: _Target
    url: str  # the document's, or its origin if it has no address of its own
    multiple: bool


class References:
    """The latest snapshot's elements; numbers are never reused within a session."""

    resurvey_s = _RESURVEY_S

    def __init__(
        self, allowed: Callable[[str], bool], numbers: Iterator[int] | None = None
    ) -> None:
        self._allowed = allowed
        self._numbers = itertools.count(1) if numbers is None else numbers
        self._targets: dict[str, _Target] = {}
        self._main: Any = None  # the session of the top page's process
        # (loader, backend node) of every password field seen; a new document has a new loader.
        self._secrets: set[tuple[str, int]] = set()
        self.has_password_field = False  # whether the last look through the page found one
        # Documents that came since the tab was made, and how many had when it was looked at.
        self._documents = 0
        self._looked_at = -1
        # (loader, "id" or "name", value) of those: a field put in the place of one is one.
        self._names: set[tuple[str, str, str]] = set()
        self._doubtful = False  # a press may have landed elsewhere since the last snapshot
        # Held while node ids are in use: asking for a document again replaces them all.
        self._dom = asyncio.Lock()
        self._sessions: list[Any] = []  # one per out-of-process frame

    def clear(self) -> None:
        self._targets = {}

    @property
    def saw_password(self) -> bool:
        return bool(self._secrets)

    def in_scope(self, frame: dict[str, Any]) -> bool:
        # The origin is what counts: about:blank and srcdoc inherit it, sandboxed and
        # data: documents have none. The URL is checked too, for path deny rules.
        url = frame["url"]
        web = url.startswith(("http:", "https:"))
        return self._allowed(frame["securityOrigin"]) and (not web or self._allowed(url))

    def forget_look(self) -> None:
        """What was looked through counts no more: someone else has used the page since."""
        self._looked_at = -1

    def new_document(self) -> None:
        """A frame got one, which nothing has looked through."""
        self._documents += 1

    def may_hold_password(self, acting: bool) -> bool:
        """Whether what the page says now may repeat a password.

        ``acting``: during a click, key, fill or selection of the agent's, which began right after
        a look that found no password filled in. Only then, and only on the document that look
        saw, is a password field known to be empty still.
        """
        looked = self._looked_at == self._documents
        return not (acting and looked) and (self.has_password_field or not looked)

    async def document_in_scope(self, cdp: Any, frame: str) -> bool:
        """Whether ``frame``, of the session's process, holds a document in scope."""
        found = (await frames_of(cdp)).get(frame)
        return found is not None and self.in_scope(found[1])

    async def snapshot(self, context: Any, page: Any, cdp: Any, selector: str | None) -> str:
        """Render the tree and replace the reference table with its elements."""
        self.clear()
        self._doubtful = False
        sessions, self._sessions = self._sessions, []
        await _detach(sessions)
        self._main = cdp
        frames = await frames_of(cdp)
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
            now = (await frames_of(session)).get(frame_id)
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
                if child in frames and self.in_scope(frames[child][1]):
                    content = await document(child, depth + 1, True)
                    if content:
                        line, children = "- iframe", content
            elif shown:
                interactive = role in _INTERACTIVE or _properties(node).get("focusable") is True
                value = _value(node, "value")
                if role == "StaticText":
                    repeated = " ".join(name.split()) in said
                    line = "" if repeated else f"- text {_quote(name)}"
                elif role not in _HIDDEN and (interactive or name or role not in _PLAIN):
                    line = f"- {role}" + (f" {_quote(name)}" if name else "")
                    if interactive and backend:
                        ref = f"e{next(self._numbers)}"
                        targets[ref] = _Target(
                            session, frame_id, frame["loaderId"], backend, role, name
                        )
                        line += f" [{ref}]"
                    if value and not secret:
                        line += f" value={_quote(value)}"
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
        async with self._dom:
            return await self._under(cdp, selector)

    async def _under(self, cdp: Any, selector: str) -> set[int]:
        document = await cdp.send("DOM.getDocument", {"depth": 0})
        found = await cdp.send(
            "DOM.querySelector", {"nodeId": document["root"]["nodeId"], "selector": selector}
        )
        if not found["nodeId"]:
            raise RefError("no element matches the CSS selector")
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
            frames |= await frames_of(session)
        return frames

    async def _resolve(self, ref: str) -> tuple[_Target, str, int, dict[str, Any]]:
        """The element behind ``ref``, only if it is still what the snapshot showed."""
        target = self._targets.get(ref)
        if target is None:
            raise _stale(ref)
        try:
            found = (await frames_of(target.cdp)).get(target.frame)
            if found is None or found[1]["loaderId"] != target.loader:
                raise _stale(ref)
            # A frame may have lost its scope since; the top page was checked by the caller.
            if found[1].get("parentId") and not self.in_scope(found[1]):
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
                if parent is not cdp and root["parentId"] in await frames_of(parent):
                    break
            owner = await parent.send("DOM.getFrameOwner", {"frameId": root["id"]})
            node = {"backendNodeId": owner["backendNodeId"]}
            content = (await parent.send("DOM.getBoxModel", node))["model"]["content"]
            left, top, cdp = left + content[0], top + content[1], parent
        return left, top

    async def survey(self, context: Any, page: Any, cdp: Any) -> bool:
        """Look through the documents in scope, closed shadow roots included.

        Notes their password fields, as a "show password" button cannot change what they are.
        Returns whether one of them is filled in, which is all that is asked of its value.
        """
        async with self._dom:
            loop = asyncio.get_running_loop()
            end = loop.time() + self.resurvey_s
            while True:
                try:
                    filled = await self._look_through(context, page, cdp)
                    if filled is not None:
                        return filled
                except RefError:  # too large to be looked through: it may hold one
                    self.has_password_field, self._looked_at = True, -1
                    raise
                except TimeoutError:
                    raise
                except Exception:  # a frame went away, or to another process, meanwhile
                    if page.is_closed():
                        raise
                if loop.time() >= end:  # never clean: what a password field holds is not known
                    self.has_password_field, self._looked_at = True, -1
                    return True
                await asyncio.sleep(_RESURVEY_PAUSE_S)

    async def _look_through(self, context: Any, page: Any, cdp: Any) -> bool | None:
        """``survey`` once; ``None`` if the frames in scope changed while it was made."""
        sessions: list[Any] = []
        try:
            frames = await self._every_frame(context, page, cdp, sessions)
            main = next(iter(frames))
            roots: dict[Any, str] = {}  # one process each, and the frame at its root
            for frame, (session, _) in frames.items():
                roots.setdefault(session, frame)
            await self._require_small(frames, main)
            filled = found = False
            came = self._documents  # a document that comes during the look is not looked at
            seen = 0
            for session, root in roots.items():
                if not any(
                    owner is session and (frame == main or self.in_scope(info))
                    for frame, (owner, info) in frames.items()
                ):
                    continue  # another site's process: nothing in it is ours to look at
                nodes = await _nodes(session)
                parents = _parents(nodes)
                documents = {  # each frame's document -> the frame
                    n["contentDocument"]["nodeId"]: n["frameId"]
                    for n in nodes
                    if "contentDocument" in n and "frameId" in n
                }
                for node in nodes:
                    seen += 1
                    if seen % _YIELD_EVERY == 0:
                        await asyncio.sleep(0)
                    frame = _nearest(node["nodeId"], parents, documents, root)
                    if frame not in frames:
                        continue
                    if frame != main and not self.in_scope(frames[frame][1]):
                        continue  # nothing is read from it
                    if node.get("localName") != "input":
                        continue
                    loader = frames[frame][1]["loaderId"]
                    if self._note(loader, node):
                        found = True
                        filled = filled or await self._is_filled(session, frame, loader, node)
            if not filled:  # a frame that moved meanwhile may have been passed over
                after = await self._every_frame(context, page, cdp, sessions)
                if self._documents_in_scope(after) != self._documents_in_scope(frames):
                    return None
            self.has_password_field, self._looked_at = found, came
            return filled
        finally:
            await _detach(sessions)

    def _documents_in_scope(
        self, frames: dict[str, tuple[Any, dict[str, Any]]]
    ) -> set[tuple[str, str]]:
        """Frame and document of each one that is looked into."""
        main = next(iter(frames))
        return {
            (frame, info["loaderId"])
            for frame, (_, info) in frames.items()
            if frame == main or self.in_scope(info)
        }

    async def _require_small(
        self, frames: dict[str, tuple[Any, dict[str, Any]]], main: str
    ) -> None:
        """Counted first: asking for the nodes of a huge page is what takes the memory."""
        total = 0
        for frame, (session, info) in frames.items():
            if frame != main and not self.in_scope(info):
                continue
            total += await self._evaluate_in(session, frame, _COUNT)
            if total > _MAX_NODES:
                raise RefError(_TOO_LARGE)
            await _require_small_process(session)

    async def capture(self, cdp: Any, area: dict[str, float]) -> bytes:
        """PNG of ``area`` of the top page's viewport: everything on screen there.

        Frames of other sites included, which is the owner's choice. CDP takes it without
        touching the page, so nothing can react.
        """
        view = (await cdp.send("Page.getLayoutMetrics"))["cssVisualViewport"]
        clip = {**area, "x": area["x"] + view["pageX"], "y": area["y"] + view["pageY"], "scale": 1}
        shot = await cdp.send("Page.captureScreenshot", {"format": "png", "clip": clip})
        return base64.b64decode(shot["data"])

    async def _every_frame(
        self, context: Any, page: Any, cdp: Any, sessions: list[Any]
    ) -> dict[str, tuple[Any, dict[str, Any]]]:
        """Every frame of the page as CDP reports it, processes of their own included."""
        frames = await frames_of(cdp)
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
        frame = next(iter(await frames_of(cdp)))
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

    async def _is_filled(self, cdp: Any, frame: str, loader: str, node: dict[str, Any]) -> bool:
        world = await _world(cdp, frame)
        target = _Target(cdp, frame, loader, node["backendNodeId"], "", "")
        element = await self._object(target, target.node, world)
        return await self._call(target, element, _HOLDS_SOMETHING) is True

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
        frames = await frames_of(cdp)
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
                if frame not in frames or not self.in_scope(frames[frame][1]):
                    raise RefError(f"the focus is in {OUTSIDE}")
            if element is None:
                raise RefError("nothing on the page has the focus: click an element first")
            loader = frames[frame][1]["loaderId"]
            if self._note(loader, node) and key not in leaving:
                only = ", ".join(sorted(leaving))
                raise RefError(f"{TYPED_BY_PERSON}: only {only} there")
            target = _Target(session, frame, loader, node["backendNodeId"], "", "")
            top = await self._top_loader(cdp)
            await self._call(target, element, _HEAR_KEYS)
            if not await self._call(target, element, _FOCUSED):
                raise RefError("the focus moved: try again")
            await send()
            count = len(key.split("+"))  # the modifiers are keys too
            await self._require_heard(
                target, element, _HEARD_KEYS, "the focused element", (cdp, top), count
            )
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
        frame, (_, info) = next(iter((await frames_of(cdp)).items()))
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
        await self._press(target, element, world, f"element {ref}", self._main)

    async def click_element(self, cdp: Any, element: Any) -> None:
        """Click a Playwright element of the top document, as ``click`` does by reference."""
        target, found, world = await self._adopt(cdp, element)
        await self._press(target, found, world, "the element", cdp)

    async def _press(self, target: _Target, element: str, world: int, name: str, main: Any) -> None:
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
            top = await self._top_loader(main)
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
        await self._require_heard(target, element, _HEARD_PRESS, name, (main, top))

    async def _top_loader(self, main: Any) -> str:
        return str(next(iter((await frames_of(main)).values()))[1]["loaderId"])

    async def _require_heard(
        self,
        target: _Target,
        element: str,
        script: str,
        name: str,
        top: tuple[Any, str],
        *values: object,
    ) -> None:
        """``top`` is the top page's session and the loader it had before the press."""
        try:
            heard = await self._call(target, element, script, values=values)
        except Exception:  # its document is gone: fine only if something navigated
            heard = None
        if heard is True or (heard is None and await self._navigated(target, *top)):
            return
        self._doubtful = True
        raise RefError(
            f"the press may have landed elsewhere than on {name}. What it was meant to do "
            "may already have happened: do not repeat it blindly. Nothing more is pressed "
            "until a new santo_browser_snapshot"
        )

    async def _navigated(self, target: _Target, main: Any, loader: str) -> bool:
        """Whether the top page, or the target's frame, has a new document.

        A frame that is simply gone does not count: a page can remove one to hide a press.
        """
        try:
            if await self._top_loader(main) != loader:
                return True
            found = (await frames_of(target.cdp)).get(target.frame)
        except Exception:  # nothing can be asked any more
            return False
        return found is not None and found[1]["loaderId"] != target.loader

    async def _within(self, target: _Target) -> set[int]:
        """The element and what is inside it, frames and what hangs from them left out."""
        async with self._dom:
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
        name = f"element {ref}"
        await self._check_box(target, element, element, world, checked, name, self._main)

    async def check_element(self, cdp: Any, element: Any, checked: bool) -> None:
        """``set_checked`` by a Playwright element, which may be the box's label."""
        target, found, world = await self._adopt(cdp, element)
        box = await self._field(target, found)
        await self._check_box(target, found, box, world, checked, "the element", cdp)

    async def _check_box(
        self,
        target: _Target,
        pressed: str,
        box: str,
        world: int,
        checked: bool,
        name: str,
        main: Any,
    ) -> None:
        state = await self._call(target, box, _CHECKED)
        if state is None:
            raise RefError(f"{name} is not a checkbox or radio button")
        if state is checked:
            return
        if not checked and await self._call(target, box, _IS_RADIO):
            raise RefError(f"{name} is a radio button: check another one instead")
        await self._press(target, pressed, world, name, main)
        if await self._call(target, box, _CHECKED) is not checked:
            raise RefError(f"clicking {name} did not change it")

    async def file_input(self, ref: str) -> FileInput:
        target, element, _, _ = await self._resolve(ref)
        return await self._file_input(target, element)

    async def file_input_of(self, cdp: Any, element: Any) -> FileInput:
        """By a Playwright element of the top document, which may be the input's label."""
        target, found, _ = await self._adopt(cdp, element)
        field = await self._field(target, found)
        node = (await cdp.send("DOM.describeNode", {"objectId": field}))["node"]
        return await self._file_input(replace(target, node=node["backendNodeId"]), field)

    async def file_input_at(self, cdp: Any, frame: str, node: int) -> FileInput:
        """By the node of a file chooser the page opened."""
        found = (await frames_of(cdp)).get(frame)
        if found is None:
            raise RefError(_GONE_CHOOSER)
        target = _Target(cdp, frame, found[1]["loaderId"], node, "", "")
        try:
            element = await self._object(target, node, await _world(cdp, frame))
        except Exception as error:
            raise RefError(_GONE_CHOOSER) from error
        return await self._file_input(target, element)

    async def _file_input(self, target: _Target, element: str) -> FileInput:
        found = (await frames_of(target.cdp)).get(target.frame)
        if found is None or not self.in_scope(found[1]):
            raise RefError(f"the input is in {OUTSIDE}")
        kind = await self._call(target, element, _FILE_KIND)
        if kind == "folder":
            raise RefError("the input takes a folder: folders are not uploaded")
        if kind not in ("one", "many"):
            raise RefError("the element is not a file input that can be given a file")
        info = found[1]
        url = info["url"]
        if not url.startswith(("http:", "https:")):
            url = info["securityOrigin"]
        return FileInput(target, url, kind == "many")

    async def set_files(
        self, wanted: FileInput, paths: list[str], sending: Callable[[], None]
    ) -> None:
        """Give ``paths`` to the input, if it is still the one of the same document.

        ``sending`` is called right before: from then on the page may have the files, as its
        scripts run before Chrome answers.
        """
        target = wanted.target
        try:
            found = (await frames_of(target.cdp)).get(target.frame)
            if found is None or found[1]["loaderId"] != target.loader:
                raise RefError(_CHANGED_INPUT)
            element = await self._object(
                target, target.node, await _world(target.cdp, target.frame)
            )
            if not await self._call(target, element, "function () { return this.isConnected; }"):
                raise RefError(_CHANGED_INPUT)
            if (await self._file_input(target, element)).url != wanted.url:
                raise RefError(_CHANGED_INPUT)
        except RefError:
            raise
        except Exception as error:  # the node or its frame no longer exists
            raise RefError(_CHANGED_INPUT) from error
        sending()
        given = {"files": paths, "backendNodeId": target.node}
        await target.cdp.send("DOM.setFileInputFiles", given)

    async def type(self, ref: str, text: str) -> None:
        """Replace the content of a text field or editable element."""
        target, element, _, _ = await self._resolve(ref)
        await self._write(target, element, text, ref)

    async def _write(self, target: _Target, element: str, text: str, name: str) -> None:
        secret = (target.loader, target.node)
        if secret in self._secrets:
            raise RefError(TYPED_BY_PERSON)
        problem = await self._call(target, element, _WRITE, values=(text,))
        if problem == "password":
            self._secrets.add(secret)
            raise RefError(TYPED_BY_PERSON)
        if problem:
            raise RefError(f"cannot type into {name}: {problem}")
