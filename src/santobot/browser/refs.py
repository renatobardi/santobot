"""The page as an accessibility tree, and acting on the elements it numbers.

Everything goes through CDP: the reference table lives here, where the page's scripts cannot
reach it, and the little script that touches an element runs in an isolated world.
"""

from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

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

_CONTAINS = """function (node) {
  for (; node; node = node.parentNode || node.host) if (node === this) return true;
  return false;
}"""
_VISIBLE = """function () {
  const box = this.getBoundingClientRect();
  return box.width > 0 && box.height > 0 && getComputedStyle(this).visibility === 'visible';
}"""
_HELD = """function () {
  if (this.type === 'password') return null;
  return this.value ?? this.innerText;
}"""
_CHECKED = """function () {
  if (this.matches('input[type=checkbox], input[type=radio]')) return this.checked;
  const state = this.getAttribute('aria-checked');
  return state === null ? null : state === 'true';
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
# Focus and select everything, so that the typed text replaces it.
_PREPARE = """function () {
  if (this.matches(':disabled') || this.readOnly) return 'the element is disabled or read-only';
  const types = ['text', 'search', 'email', 'url', 'tel', 'password', 'number'];
  const field = this instanceof HTMLTextAreaElement
    || (this instanceof HTMLInputElement && types.includes(this.type));
  if (!field && !this.isContentEditable) return 'the element does not take text';
  if (this.type === 'password') return 'password';
  this.focus();
  if (this.getRootNode().activeElement !== this) return 'the element did not take the focus';
  if (this.type === 'password') return 'password';  // some pages switch the type on focus
  if (field) this.select(); else this.ownerDocument.getSelection().selectAllChildren(this);
  return '';
}"""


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
        self._sessions: list[Any] = []  # one per out-of-process frame

    def clear(self) -> None:
        self._targets = {}

    async def _detach(self) -> None:
        sessions, self._sessions = self._sessions, []
        for session in sessions:
            with contextlib.suppress(Exception):  # the frame is gone, and its session with it
                await session.detach()

    def _in_scope(self, frame: dict[str, Any]) -> bool:
        # The origin is what counts: about:blank and srcdoc inherit it, sandboxed and
        # data: documents have none. The URL is checked too, for path deny rules.
        url = frame["url"]
        web = url.startswith(("http:", "https:"))
        return self._allowed(frame["securityOrigin"]) and (not web or self._allowed(url))

    async def snapshot(self, context: Any, page: Any, cdp: Any, selector: str | None) -> str:
        """Render the tree and replace the reference table with its elements."""
        self.clear()
        await self._detach()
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
        while stack:
            frame_id, nodes, node, depth, inside, said = stack.pop()
            session, frame = frames[frame_id]
            backend = node.get("backendDOMNodeId")
            inside = inside or (frame_id == main and backend in (selected or ()))
            role, name = _value(node, "role"), _value(node, "name")
            children: list[Any] = []
            line = ""
            shown = inside and not node.get("ignored")
            if shown and role == "Iframe":
                line = "- iframe [out of scope]"
                described = await session.send("DOM.describeNode", {"backendNodeId": backend})
                child = described["node"].get("frameId")
                if child not in frames and not remote:
                    remote = True
                    frames |= await self._remote_frames(context, page)
                if child in frames and self._in_scope(frames[child][1]):
                    content = await document(child, depth + 1, True)
                    if content:
                        line, children = "- iframe", content
            elif shown:
                interactive = role in _INTERACTIVE or _properties(node).get("focusable") is True
                value = _value(node, "value")
                if role == "StaticText":
                    line = "" if " ".join(name.split()) in said else f"- text {_quote(name)}"
                elif role not in _HIDDEN and (interactive or name or role not in _PLAIN):
                    line = f"- {role}" + (f" {_quote(name)}" if name else "")
                    if interactive and backend:
                        ref = f"e{next(self._numbers)}"
                        targets[ref] = _Target(
                            session, frame_id, frame["loaderId"], backend, role, name
                        )
                        line += f" [{ref}]"
                    if value:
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
            if not children:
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
        described = await cdp.send(
            "DOM.describeNode", {"nodeId": found["nodeId"], "depth": -1, "pierce": True}
        )
        pending, ids = [described["node"]], set()
        while pending:
            node = pending.pop()
            ids.add(node["backendNodeId"])
            for key in ("children", "shadowRoots", "pseudoElements"):
                pending.extend(node.get(key, []))
        return ids

    async def _remote_frames(
        self, context: Any, page: Any
    ) -> dict[str, tuple[Any, dict[str, Any]]]:
        frames: dict[str, tuple[Any, dict[str, Any]]] = {}
        for frame in page.frames:
            if frame is page.main_frame:
                continue
            try:
                session = await context.new_cdp_session(frame)
            except Exception:  # noqa: S112 - same process as its parent, or detached
                continue
            self._sessions.append(session)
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
            world = await target.cdp.send("Page.createIsolatedWorld", {"frameId": target.frame})
            element = await self._object(target, target.node, world["executionContextId"])
            if not await self._call(target, element, "function () { return this.isConnected; }"):
                raise _stale(ref)
        except RefError:
            raise
        except Exception as error:  # the node or its frame no longer exists
            raise _stale(ref) from error
        return target, element, world["executionContextId"], node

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
            left, top = await self._offset(target.cdp)
        except Exception as error:
            raise RefError(f"element {ref} is not visible on the page") from error
        xs, ys = quad[0::2], quad[1::2]
        return {
            "x": left + min(xs),
            "y": top + min(ys),
            "width": max(xs) - min(xs),
            "height": max(ys) - min(ys),
        }

    async def _offset(self, cdp: Any) -> tuple[float, float]:
        """Where the viewport of ``cdp``'s process sits in the top page's viewport."""
        left = top = 0.0
        while cdp is not self._main:  # out-of-process frames measure from their own corner
            root = (await cdp.send("Page.getFrameTree"))["frameTree"]["frame"]
            for parent in (self._main, *self._sessions):
                if parent is not cdp and root["parentId"] in await _frames(parent):
                    break
            owner = await parent.send("DOM.getFrameOwner", {"frameId": root["id"]})
            node = {"backendNodeId": owner["backendNodeId"]}
            content = (await parent.send("DOM.getBoxModel", node))["model"]["content"]
            left, top, cdp = left + content[0], top + content[1], parent
        return left, top

    async def click(self, ref: str) -> None:
        """A real mouse click on the middle of the element, if nothing is on top of it."""
        target, element, world, node = await self._resolve(ref)
        if _properties(node).get("disabled"):
            raise RefError(f"element {ref} is disabled")
        cdp = target.cdp
        try:
            await cdp.send("DOM.scrollIntoViewIfNeeded", {"backendNodeId": target.node})
            quad = (await cdp.send("DOM.getContentQuads", {"backendNodeId": target.node}))["quads"]
            x, y = sum(quad[0][0::2]) / 4, sum(quad[0][1::2]) / 4
            view = (await cdp.send("Page.getLayoutMetrics"))["cssVisualViewport"]
            hit = await cdp.send(
                "DOM.getNodeForLocation",
                {"x": int(x + view["pageX"]), "y": int(y + view["pageY"])},
            )
            covered = hit["frameId"] != target.frame or not await self._call(
                target, element, _CONTAINS, await self._object(target, hit["backendNodeId"], world)
            )
        except Exception as error:
            raise RefError(f"element {ref} is not visible on the page") from error
        if covered:
            raise RefError(f"element {ref} is covered by another element")
        for kind in ("mousePressed", "mouseReleased"):
            await cdp.send(
                "Input.dispatchMouseEvent",
                {"type": kind, "x": x, "y": y, "button": "left", "clickCount": 1},
            )

    async def select(self, ref: str, wanted: str, *, by_label: bool) -> None:
        target, element, _, _ = await self._resolve(ref)
        problem = await self._call(target, element, _SELECT, values=(wanted, by_label))
        if problem:
            raise RefError(f"cannot select in {ref}: {problem}")

    async def set_checked(self, ref: str, checked: bool) -> None:
        target, element, _, _ = await self._resolve(ref)
        state = await self._call(target, element, _CHECKED)
        if state is None:
            raise RefError(f"element {ref} is not a checkbox or radio button")
        if state is checked:
            return
        if target.role == "radio" and not checked:
            raise RefError(f"element {ref} is a radio button: check another one instead")
        await self.click(ref)
        if await self._call(target, element, _CHECKED) is not checked:
            raise RefError(f"clicking {ref} did not change it")

    async def type(self, ref: str, text: str) -> Callable[[], Awaitable[str | None]]:
        """Replace the content of a text field or editable element.

        Returns how to read what it holds afterwards: ``None`` for a password field.
        """
        target, element, _, _ = await self._resolve(ref)
        problem = await self._call(target, element, _PREPARE)
        if problem == "password":
            raise RefError(TYPED_BY_PERSON)
        if problem:
            raise RefError(f"cannot type into {ref}: {problem}")
        if text:
            await target.cdp.send("Input.insertText", {"text": text})
        else:
            for kind in ("keyDown", "keyUp"):  # inserting nothing would keep the old content
                await target.cdp.send(
                    "Input.dispatchKeyEvent",
                    {"type": kind, "key": "Delete", "code": "Delete", "windowsVirtualKeyCode": 46},
                )

        async def held() -> str | None:
            value = await self._call(target, element, _HELD)
            return None if value is None else str(value)

        return held
