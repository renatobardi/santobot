"""The page as an accessibility tree, its interactive elements numbered.

Everything goes through CDP: the reference table lives here, where the page's scripts cannot
reach it.
"""

from __future__ import annotations

import contextlib
import itertools
import json
from collections.abc import Callable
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


class RefError(Exception):
    """An element that cannot be found or used; the message is shown to the agent."""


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
