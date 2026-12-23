"""Walks an accessibility tree and writes it down, within hard limits.

Everything here comes from the application: it is redacted, escaped and cut before it is shown.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from dataclasses import dataclass

from santobot.computer.backend import (
    ComputerUnavailable,
    Element,
    ElementGone,
    ElementSource,
    clean_name,
)
from santobot.redact import redact, redact_obj

MAX_NODES = 500
MAX_DEPTH = 25
MAX_TEXT = 200  # of each name and value
WALK_SECONDS = 5.0  # for a whole tree
CALL_TIMEOUT_S = 8.0  # for one job in a thread, whatever it is stuck on
_ROLE = re.compile(r"[A-Za-z]{1,40}")  # the application picks it, and it is printed bare
_SCANNED = 10_000  # characters the redaction looks at: far more than are shown

# (left, top, width, height) as clicks take it, in the coordinates the agent uses.
Place = Callable[[tuple[int, int, int, int]], tuple[int, int, int, int]]


@dataclass(frozen=True)
class Node:
    depth: int
    handle: object
    element: Element
    parent: bool  # has children, shown or not


def walk(source: ElementSource, top: object) -> tuple[list[Node], list[str]]:
    """The tree under ``top`` in reading order, and why it is incomplete, if it is."""
    deadline = time.monotonic() + WALK_SECONDS
    found: list[Node] = []
    cut: dict[str, None] = {}
    pending = [(0, top)]
    while pending:
        if len(found) >= MAX_NODES:
            cut["limite de elementos"] = None
            break
        if time.monotonic() >= deadline:
            cut["limite de tempo"] = None
            break
        depth, handle = pending.pop()
        try:
            element = source.read(handle)
            children = []
            if not element.secure:  # what is inside one may mirror what was typed
                children = list(source.children(handle, MAX_NODES - len(found), deadline))
        except ElementGone:
            continue
        except ComputerUnavailable:
            if not found:
                raise
            cut["o app parou de responder"] = None
            break
        if time.monotonic() >= deadline:  # the listing may have stopped short
            cut["limite de tempo"] = None
        found.append(Node(depth, handle, element, bool(children)))
        if children and depth >= MAX_DEPTH:
            cut["limite de profundidade"] = None
            continue
        pending += [(depth + 1, child) for child in reversed(children)]
    return found, list(cut)


def quoted(text: str, limit: int = MAX_TEXT) -> str:
    """As JSON, so that it cannot pass for another line or field."""
    return clean_name(json.dumps(_cut(redact(text[:_SCANNED]), limit), ensure_ascii=False))


def role_of(element: Element) -> str:
    return element.role if _ROLE.fullmatch(element.role) else "elemento"


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def describe(element: Element, place: Place) -> str:
    """One element, without its reference. A secure field says nothing about its content."""
    parts = [role_of(element), quoted(element.name)]
    if element.secure:
        parts.append("campo seguro")
    else:
        if element.value:
            # With its name, which may be what says that it is a secret.
            pair = {"name": element.name, "value": element.value[:_SCANNED]}
            parts.append(f"value={quoted(redact_obj(pair)['value'])}")
        if element.states:
            parts.append(f"({', '.join(element.states)})")
    if element.bounds is not None:
        left, top, width, height = place(element.bounds)
        parts.append(f"at {left},{top} {width}x{height}")
    return " ".join(parts)
