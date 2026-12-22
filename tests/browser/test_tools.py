from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import pytest

from santobot.agents import AgentStore
from santobot.browser import tools as browser_tools
from santobot.browser.driver import (
    BrowserError,
    BrowserUnavailable,
    NavigationBlocked,
    PageSnapshot,
    url_host,
)
from santobot.browser.tools import BrowserManager, register_browser_tools
from santobot.db import Database
from santobot.permissions.rules import Action, RuleKind
from santobot.tools import ToolError, ToolRegistry

A = "https://a.example/"
B = "https://b.example/landing"
C = "https://c.example/"


class FakeGate:
    def __init__(self, log: list[str]) -> None:
        self.calls: list[tuple[str, Action, str, Mapping[str, Any] | None]] = []
        self.reject: set[str] = set()
        self.log = log

    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        self.calls.append((agent_id, action, title, detail))
        self.log.append(f"gate {action.target}")
        if action.target in self.reject:
            raise ToolError("rejected by the user")


class FakeSession:
    def __init__(
        self,
        profile_dir: Path,
        *,
        channel: str,
        headless: bool,
        is_allowed: Callable[[str], bool],
        world: World,
    ) -> None:
        self.profile_dir = profile_dir
        self.channel = channel
        self.headless = headless
        self.is_allowed = is_allowed
        self.world = world
        self.url = "about:blank"
        self.closed = False

    def _load(self, url: str) -> PageSnapshot:
        while True:
            if not self.is_allowed(url):
                raise NavigationBlocked(url)
            if url not in self.world.redirects:
                self.url = url
                return PageSnapshot(url, "Title", "body text")
            url = self.world.redirects[url]

    async def goto(self, url: str) -> PageSnapshot:
        if self.world.failure:
            raise self.world.failure
        self.world.log.append(f"goto {url}")
        return self._load(url)

    async def snapshot(self, selector: str | None = None) -> PageSnapshot:
        if self.world.failure:
            raise self.world.failure
        return PageSnapshot(self.url, "Title", selector or "body text")

    async def click(self, selector: str) -> PageSnapshot:
        self.world.log.append(f"click {selector}")
        return self._load(self.world.links.get(selector, self.url))

    async def type(self, selector: str, text: str) -> PageSnapshot:
        self.world.log.append(f"type {selector} {text}")
        return PageSnapshot(self.url, "Title", "typed")

    async def close(self) -> None:
        self.closed = True


class World:
    def __init__(self) -> None:
        self.log: list[str] = []
        self.redirects: dict[str, str] = {}
        self.links: dict[str, str] = {}
        self.sessions: list[FakeSession] = []
        self.failure: Exception | None = None
        self.gate = FakeGate(self.log)

    def factory(self, profile_dir: Path, **kwargs: Any) -> FakeSession:
        self.sessions.append(FakeSession(profile_dir, world=self, **kwargs))
        return self.sessions[-1]


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def agents(db: Database, tmp_path: Path) -> AgentStore:
    store = AgentStore(db, tmp_path / "home")
    store.create("alpha")
    store.create("beta")
    return store


@pytest.fixture
def manager(world: World, agents: AgentStore) -> BrowserManager:
    return BrowserManager(
        agents=agents,
        gate=world.gate,
        channel="chrome",
        headless=True,
        session_factory=world.factory,
    )


@pytest.fixture
def registry(manager: BrowserManager) -> ToolRegistry:
    registry = ToolRegistry()
    register_browser_tools(registry, manager)
    return registry


async def _open(registry: ToolRegistry, url: str, agent: str = "alpha") -> str:
    return await registry.call(agent, "santo_browser_open", {"url": url})


def test_tool_definitions(registry: ToolRegistry) -> None:
    tools = {tool.name: tool for tool in registry.list()}
    assert set(tools) == {
        "santo_browser_open",
        "santo_browser_read",
        "santo_browser_click",
        "santo_browser_type",
    }
    assert all(t.input_schema["additionalProperties"] is False for t in tools.values())
    assert [name for name, t in tools.items() if t.read_only] == ["santo_browser_read"]
    assert tools["santo_browser_type"].input_schema["properties"]["text"]["maxLength"] == 2000


async def test_open_asks_the_gate_before_navigating(
    registry: ToolRegistry, world: World, agents: AgentStore
) -> None:
    result = await _open(registry, A)
    assert result == f"Title: Title\nURL: {A}\n\nbody text"
    assert world.log == [f"gate {A}", f"goto {A}"]
    assert world.gate.calls == [
        ("alpha", Action(RuleKind.BROWSER, A), "Navegar para a.example", {"url": A})
    ]
    session = world.sessions[0]
    assert session.profile_dir == agents.agent_dir("alpha") / "browser-profile"
    assert (session.channel, session.headless) == ("chrome", True)


async def test_rejected_means_no_browser_and_no_navigation(
    registry: ToolRegistry, world: World
) -> None:
    world.gate.reject.add(A)
    with pytest.raises(ToolError, match="rejected"):
        await _open(registry, A)
    assert world.sessions == []
    assert world.log == [f"gate {A}"]


@pytest.mark.parametrize("url", ["file:///etc/passwd", "javascript:alert(1)", "a.example"])
async def test_non_http_url_is_rejected_before_the_gate(
    registry: ToolRegistry, world: World, url: str
) -> None:
    with pytest.raises(ToolError, match="URL"):
        await _open(registry, url)
    assert world.gate.calls == []
    assert world.sessions == []


async def test_redirect_off_scope_asks_and_retries_once(
    registry: ToolRegistry, world: World
) -> None:
    world.redirects[A] = B
    result = await _open(registry, A)
    assert f"URL: {B}" in result
    assert world.log == [f"gate {A}", f"goto {A}", f"gate {B}", f"goto {B}"]
    assert world.gate.calls[1][2] == "Navegar para b.example"


async def test_rejected_redirect_is_not_followed(registry: ToolRegistry, world: World) -> None:
    world.redirects[A] = B
    world.gate.reject.add(B)
    with pytest.raises(ToolError, match="rejected"):
        await _open(registry, A)
    assert world.log == [f"gate {A}", f"goto {A}", f"gate {B}"]


async def test_second_block_is_an_error(registry: ToolRegistry, world: World) -> None:
    world.redirects = {A: B, B: C}
    with pytest.raises(ToolError, match=r"c\.example"):
        await _open(registry, A)
    assert [c[1].target for c in world.gate.calls] == [A, B]


async def test_redirect_to_non_http_never_reaches_the_gate(
    registry: ToolRegistry, world: World
) -> None:
    world.redirects[A] = "data:text/html,x"
    with pytest.raises(ToolError, match="URL"):
        await _open(registry, A)
    assert len(world.gate.calls) == 1


async def test_approved_hosts_are_per_agent_and_one_session_each(
    registry: ToolRegistry, world: World
) -> None:
    await _open(registry, B)
    await _open(registry, A)
    world.links["a"] = B
    await registry.call("alpha", "santo_browser_click", {"selector": "a"})
    assert [c[1].target for c in world.gate.calls] == [B, A]  # b.example remembered
    assert len(world.sessions) == 1

    await _open(registry, A, "beta")
    await registry.call("beta", "santo_browser_click", {"selector": "a"})
    assert [(c[0], c[1].target) for c in world.gate.calls[2:]] == [("beta", A), ("beta", B)]
    assert len(world.sessions) == 2


async def test_click_and_type(registry: ToolRegistry, world: World) -> None:
    await _open(registry, A)
    world.links["a"] = C
    clicked = await registry.call("alpha", "santo_browser_click", {"selector": "a"})
    assert f"URL: {C}" in clicked
    assert world.log[-3:] == ["click a", f"gate {C}", f"goto {C}"]
    typed = await registry.call("alpha", "santo_browser_type", {"selector": "i", "text": "hi"})
    assert typed.endswith("typed")
    assert world.log[-1] == "type i hi"
    with pytest.raises(ToolError):
        await registry.call("alpha", "santo_browser_type", {"selector": "i", "text": "x" * 2001})


async def test_read(registry: ToolRegistry, world: World) -> None:
    await _open(registry, A)
    assert (await registry.call("alpha", "santo_browser_read", {})).endswith("body text")
    result = await registry.call("alpha", "santo_browser_read", {"selector": "h1"})
    assert result.endswith("\n\nh1")
    assert len(world.gate.calls) == 1


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("santo_browser_read", {}),
        ("santo_browser_click", {"selector": "a"}),
        ("santo_browser_type", {"selector": "a", "text": "x"}),
    ],
)
async def test_no_page_open(
    registry: ToolRegistry, world: World, tool: str, arguments: dict[str, str]
) -> None:
    with pytest.raises(ToolError, match="santo_browser_open"):
        await registry.call("alpha", tool, arguments)
    assert world.sessions == []


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (BrowserUnavailable("instale o Chrome"), "instale o Chrome"),
        (BrowserError("Timeout 30000ms exceeded."), "Timeout 30000ms"),
        (ValueError("bad selector"), "bad selector"),
    ],
)
async def test_driver_failures_become_tool_errors(
    registry: ToolRegistry, world: World, failure: Exception, message: str
) -> None:
    world.failure = failure
    with pytest.raises(ToolError, match=message):
        await _open(registry, A)


async def test_no_browser_installed(
    world: World, agents: AgentStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(browser_tools, "detect_channel", lambda: None)
    registry = ToolRegistry()
    register_browser_tools(
        registry, BrowserManager(agents=agents, gate=world.gate, session_factory=world.factory)
    )
    with pytest.raises(ToolError, match="Edge"):
        await _open(registry, A)


async def test_close_forgets_session_and_approvals(
    registry: ToolRegistry, manager: BrowserManager, world: World
) -> None:
    await _open(registry, A)
    await _open(registry, A, "beta")
    await manager.close_agent("alpha")
    await manager.close_agent("alpha")
    assert [s.closed for s in world.sessions] == [True, False]
    assert not world.sessions[0].is_allowed(A)
    assert url_host(A) == "a.example"
    await manager.close_all()
    assert all(s.closed for s in world.sessions)
    await _open(registry, A)
    assert len(world.sessions) == 3
