"""``santo_browser_batch``: several actions in one call, each exactly as if made alone."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from browser.test_tools import PNG, FakeSession, World
from fakes.fake_provider import FakeDevin, FakeProvider
from santobot.browser.driver import BrowserError, PageSnapshot
from santobot.browser.refs import WAITS
from santobot.core import Core, build_core
from santobot.tools import ToolResult

A = "https://a.example/"
B = "https://b.example/landing"
BATCH = "santo_browser_batch"
SNAPSHOT = "santo_browser_snapshot"


def step(tool: str, **arguments: Any) -> dict[str, Any]:
    return {"tool": f"santo_browser_{tool}", "arguments": arguments}


OPEN = step("open", url=A)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    click = FakeSession.click

    async def clicking(self: FakeSession, selector: str) -> PageSnapshot:
        if selector == "#missing":
            raise BrowserError("no element matched the selector in time")
        if selector == "#sealed":
            raise BrowserError(WAITS)
        return await click(self, selector)

    monkeypatch.setattr(FakeSession, "click", clicking)
    return World()


@dataclass
class App:
    core: Core
    devin: FakeDevin
    world: World
    agent: str

    async def start(self, *steps: Any) -> asyncio.Task[tuple[str | ToolResult, bool]]:
        """A batch during a turn, as the bridge makes it: the turn ending does not cancel it."""
        started: asyncio.Future[asyncio.Task[tuple[str | ToolResult, bool]]]
        started = asyncio.get_running_loop().create_future()

        async def script(provider: FakeProvider, prompt: str) -> None:
            arguments = {"steps": list(steps)}
            call = asyncio.create_task(self.core.tools.invoke(self.agent, BATCH, arguments))
            started.set_result(call)
            await asyncio.shield(call)

        self.devin.script = script
        self.core.send(self.agent, "vai")
        return await started

    async def during_turn(self, call: Callable[[], Awaitable[Any]]) -> Any:
        """``call`` while a turn of the agent is running, as the bridge takes calls."""
        done: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        async def script(provider: FakeProvider, prompt: str) -> None:
            async with asyncio.timeout(20):
                done.set_result(await call())

        self.devin.script = script
        self.core.send(self.agent, "vai")
        result = await done
        await self.core.supervisor.wait_idle(self.agent)
        return result

    async def run(self, *steps: Any) -> str:
        result, is_error = await (await self.start(*steps))
        await self.core.supervisor.wait_idle(self.agent)
        text = result.text if isinstance(result, ToolResult) else result
        assert not is_error, text
        return text

    async def pending(self) -> Any:
        async with asyncio.timeout(30):  # a real browser may be starting
            while not self.core.approvals.pending():  # noqa: ASYNC110
                await asyncio.sleep(0.005)
        (row,) = self.core.approvals.pending()
        return row

    def answer(self, row: Any, approve: bool = True) -> None:
        self.core.approvals.decide([row.id], approve=approve)

    def trail(self) -> list[tuple[str, str, Any]]:
        """(kind, tool, position in a batch) of the audit of tool calls, oldest first."""
        return [
            (e.kind, e.payload["tool"].removeprefix("santo_browser_"), e.payload.get("batch"))
            for e in self.core.audit.list(agent_id=self.agent, limit=1000)
            if e.kind in ("tool.invoked", "tool.returned")
        ]


@pytest.fixture
async def app(tmp_path: Path, world: World) -> AsyncIterator[App]:
    devin = FakeDevin()
    core = build_core(
        tmp_path / "home",
        bridge_url="http://127.0.0.1:45678",
        provider_factory=devin.factory,
        env={},
    )
    core.browser._factory = world.factory
    core.browser._channel = "chrome"  # nothing is launched
    await core.start()
    agent = core.create_agent("Ana").id
    core.add_rule(agent, "allow", "Browser(domain:a.example)")
    yield App(core, devin, world, agent)
    await core.stop()


async def test_the_steps_run_in_order_and_the_answer_ends_with_a_snapshot(app: App) -> None:
    text = await app.run(
        OPEN,
        step("click", selector="#one"),
        step("type", selector="#two", text="hi"),
        step("key", key="Enter"),
        step("scroll", direction="down"),
    )
    assert app.world.log == [
        f"goto {A}",
        "click #one",
        "type #two hi",
        "key Enter",
        "scroll down 600 |",
    ]
    assert text == "\n".join(
        [
            "All 5 steps ran.",
            "step 1 santo_browser_open: ok",
            "  Title: Title",
            f"  URL: {A}",
            "step 2 santo_browser_click: ok",
            "  Title: Title",
            f"  URL: {A}",
            "step 3 santo_browser_type: ok",
            "  typed",
            "step 4 santo_browser_key: ok",
            "  Title: Title",
            f"  URL: {A}",
            "step 5 santo_browser_scroll: ok",
            "  Title: Title",
            f"  URL: {A}",
            "snapshot of the selected tab:",
            "  Title: Title",
            f"  URL: {A}",
            "  ",
            "  - tree None",
        ]
    )


async def test_the_first_failure_stops_the_batch(app: App) -> None:
    text = await app.run(
        OPEN,
        step("read"),
        step("click", selector="#missing"),
        step("click", selector="#never"),
        step("click", selector="#never"),
    )
    assert text.startswith("Stopped at step 3. 2 step(s) not run.\n")
    assert "step 1 santo_browser_open: ok" in text
    assert "step 2 santo_browser_read: ok" in text and "  body text" in text
    assert (
        "step 3 santo_browser_click: failed\n"
        "  browser error: no element matched the selector in time\n"
        "snapshot of the selected tab:" in text
    )
    assert "step 4" not in text
    assert app.world.log == [f"goto {A}"]


async def test_reading_steps_are_given_in_full_and_the_others_briefly(app: App) -> None:
    text = await app.run(OPEN, step("tabs"), step("read", selector="h1"), step("reload"))
    assert text.count("body text") == 0  # open and reload say only where the page is
    assert "step 2 santo_browser_tabs: ok\n  t1 (selected)" in text
    assert "step 3 santo_browser_read: ok\n  Title: Title\n  URL: " in text
    assert "\n  h1\n" in text


async def test_no_second_snapshot_after_a_snapshot(app: App) -> None:
    text = await app.run(OPEN, step("snapshot"))
    assert text.count("- tree") == 1 and "snapshot of the selected tab" not in text
    assert [tool for kind, tool, _ in app.trail() if kind == "tool.invoked"] == [
        "batch",
        "open",
        "snapshot",
    ]


async def test_a_snapshot_that_fails_does_not_fail_the_batch(app: App) -> None:
    app.core.add_rule(app.agent, "deny", f"Mcp(mcp__santobot__{SNAPSHOT})")
    text = await app.run(OPEN)
    assert text.startswith("All 1 steps ran.")
    assert "no snapshot of the selected tab: Bloqueado por regra do agente." in text


async def test_a_sealed_page_stops_the_batch_without_a_snapshot(app: App) -> None:
    text = await app.run(OPEN, step("click", selector="#sealed"), step("reload"))
    assert "password is filled in" in text and "1 step(s) not run" in text
    assert "snapshot of the selected tab" not in text
    assert "snapshot" not in [tool for _, tool, _ in app.trail()]


@pytest.mark.parametrize(
    "bad",
    [
        {"tool": "santo_browser_batch", "arguments": {"steps": [OPEN]}},
        {"tool": "santo_memory_search", "arguments": {"query": "x"}},
        {"tool": "evaluate", "arguments": {}},
        {"arguments": {}},
        {"tool": 1},
        {"tool": "santo_browser_reload", "extra": 1},
        {"tool": "santo_browser_reload", "arguments": []},
        step("open"),
        step("reload", url=A),
        step("click"),
        step("click", ref="e1", selector="a"),
        step("type", ref="e1"),
        step("select", ref="e1"),
        step("wait", text="a", ref="e1"),
        step("scroll", direction="sideways"),
        step("screenshot", ref="e1", selector="a"),
        step("fill", fields=[]),
        step("fill", fields=[{"ref": "e1"}]),
    ],
)
async def test_a_malformed_step_is_refused_before_anything_runs(app: App, bad: Any) -> None:
    result, is_error = await (await app.start(OPEN, OPEN, OPEN, OPEN, bad))
    assert is_error and str(result).startswith("step 5: ")
    assert app.world.log == [] and app.world.sessions == []
    assert [tool for _, tool, _ in app.trail()] == ["batch", "batch"]


@pytest.mark.parametrize("count", [0, 21])
async def test_one_to_twenty_steps(app: App, count: int) -> None:
    result, is_error = await (await app.start(*[OPEN] * count))
    assert is_error and ("20" in str(result))
    assert app.world.log == []


async def test_twenty_steps_are_taken(app: App) -> None:
    assert (await app.run(*[OPEN] * 20)).startswith("All 20 steps ran.")


async def test_each_step_has_its_own_audit_pair(app: App) -> None:
    await app.run(OPEN, step("click", selector="#missing"), OPEN)
    first, second = {"step": 1, "of": 3}, {"step": 2, "of": 3}
    closing = {"step": "snapshot", "of": 3}
    assert app.trail() == [
        ("tool.invoked", "batch", None),
        ("tool.invoked", "open", first),
        ("tool.returned", "open", first),
        ("tool.invoked", "click", second),
        ("tool.returned", "click", second),
        ("tool.invoked", "snapshot", closing),
        ("tool.returned", "snapshot", closing),
        ("tool.returned", "batch", None),
    ]


async def test_a_step_to_another_site_asks_with_the_earlier_ones_done(app: App) -> None:
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    assert row.detail["target"] == B
    assert app.world.log == [f"goto {A}"]
    assert [(k, t) for k, t, _ in app.trail()] == [
        ("tool.invoked", "batch"),
        ("tool.invoked", "open"),
        ("tool.returned", "open"),
        ("tool.invoked", "open"),
    ]
    app.answer(row)
    result, _ = await call
    assert str(result).startswith("All 3 steps ran.")
    assert app.world.log == [f"goto {A}", f"goto {B}", "reload"]


async def test_a_refusal_stops_the_batch(app: App) -> None:
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    app.answer(await app.pending(), approve=False)
    result, is_error = await call
    assert not is_error
    assert "step 2 santo_browser_open: failed\n  Ação não aprovada" in str(result)
    assert "1 step(s) not run" in str(result)
    assert app.world.log == [f"goto {A}"]


async def test_a_deny_rule_for_one_tool_holds_for_it_as_a_step(app: App) -> None:
    app.core.add_rule(app.agent, "deny", "Mcp(mcp__santobot__santo_browser_click)")
    text = await app.run(OPEN, step("click", selector="#one"), step("reload"))
    assert "step 2 santo_browser_click: failed\n  Bloqueado por regra do agente." in text
    assert app.world.log == [f"goto {A}"]


@pytest.mark.parametrize("approve", [True, False])
async def test_an_ask_rule_for_one_tool_holds_for_it_as_a_step(app: App, approve: bool) -> None:
    app.core.add_rule(app.agent, "ask", "Mcp(mcp__santobot__santo_browser_click)")
    call = await app.start(OPEN, step("click", selector="#one"))
    row = await app.pending()
    assert row.title == "Passo 2 de 2: santo_browser_click"
    assert row.detail["arguments"] == {"selector": "#one"}
    app.answer(row, approve)
    result, _ = await call
    assert ("click #one" in app.world.log) is approve
    assert str(result).startswith("All 2 steps ran." if approve else "Stopped at step 2.")


async def test_a_deny_rule_naming_the_batch_refuses_it(app: App) -> None:
    app.core.add_rule(app.agent, "deny", f"Mcp(mcp__santobot__{BATCH})")
    result, is_error = await (await app.start(OPEN))
    assert is_error and result == "Bloqueado por regra do agente."
    assert app.world.log == []


async def test_an_ask_rule_naming_the_batch_asks_once_about_it(app: App) -> None:
    app.core.add_rule(app.agent, "ask", f"Mcp(mcp__santobot__{BATCH})")
    call = await app.start(OPEN, step("reload"))
    row = await app.pending()
    assert row.title == BATCH
    app.answer(row)
    result, _ = await call
    assert str(result).startswith("All 2 steps ran.")


async def test_a_step_outside_a_turn_is_refused_like_any_call(app: App) -> None:
    result, is_error = await app.core.tools.invoke(app.agent, BATCH, {"steps": [OPEN]})
    assert is_error and "Nenhum pedido em execução" in str(result)


async def test_news_of_a_step_is_kept_once(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async def with_news(self: FakeSession) -> PageSnapshot:
        return PageSnapshot(self.url, "Title", "body text", notes=("a popup was closed",))

    async def typed(self: FakeSession, selector: str, text: str) -> PageSnapshot:
        return PageSnapshot(self.url, "Title", "typed", notes=("a popup was closed",))

    monkeypatch.setattr(FakeSession, "reload", with_news)
    monkeypatch.setattr(FakeSession, "type", typed)
    text = await app.run(OPEN, step("reload"), step("type", selector="a", text="x"))
    assert text.count("  [a popup was closed]") == 2
    assert "  typed\n  [a popup was closed]\n" in text


async def test_pictures_follow_the_limit_of_a_result(app: App) -> None:
    result, _ = await (await app.start(OPEN, *[step("screenshot")] * 3))
    assert isinstance(result, ToolResult)
    assert [image.png for image in result.images] == [PNG, PNG]
    assert "1 image(s) not attached" in result.text
    returned = app.core.audit.list(agent_id=app.agent, kind="tool.returned")
    assert [len(e.payload.get("images", [])) for e in returned] == [0, 1, 1, 1, 0, 2]


async def test_the_answer_has_a_size_limit_that_spares_outcomes_and_snapshot(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def long(self: FakeSession, selector: str | None = None) -> PageSnapshot:
        return PageSnapshot(self.url, "Title", "x" * 20_000)

    monkeypatch.setattr(FakeSession, "snapshot", long)
    text = await app.run(OPEN, *[step("read")] * 6)
    assert len(text) <= 60_000
    assert "cut: the answer is at its size limit" in text
    assert text.count("santo_browser_read: ok") == 6
    assert text.endswith("- tree None")


# --- what happens meanwhile -------------------------------------------------------------------


Meanwhile = Callable[[], Awaitable[object]]


def during_reload(monkeypatch: pytest.MonkeyPatch, something: Meanwhile) -> None:
    """``something`` happens while a ``reload`` step is running."""
    reload = FakeSession.reload

    async def reloading(self: FakeSession) -> PageSnapshot:
        await something()
        return await reload(self)

    monkeypatch.setattr(FakeSession, "reload", reloading)


async def _stopped(app: App, monkeypatch: pytest.MonkeyPatch, something: Meanwhile) -> str:
    during_reload(monkeypatch, something)
    result, _ = await (await app.start(OPEN, step("reload"), step("key", key="Enter")))
    text = str(result)
    assert "step 2 santo_browser_reload: ok" in text and "1 step(s) not run" in text
    assert "snapshot of the selected tab" not in text  # it would have been one more step
    assert "key Enter" not in app.world.log
    assert [tool for _, tool, _ in app.trail()].count("snapshot") == 0
    return text


@pytest.mark.parametrize(
    "change",
    [
        lambda core, agent: core.set_mode(agent, "accept_edits"),
        lambda core, agent: core.add_rule(agent, "deny", "Browser(domain:c.example)"),
        lambda core, agent: core.set_categories(agent, []),
    ],
    ids=["mode", "rule", "categories"],
)
async def test_a_change_of_permissions_stops_the_batch(
    app: App, monkeypatch: pytest.MonkeyPatch, change: Callable[[Core, str], object]
) -> None:
    async def meanwhile() -> None:
        change(app.core, app.agent)

    text = await _stopped(app, monkeypatch, meanwhile)
    assert text.startswith("Stopped before step 3: your permissions changed or your browser")


async def test_removing_a_rule_stops_the_batch(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    rule = app.core.add_rule(app.agent, "deny", "Browser(domain:c.example)")

    async def meanwhile() -> None:
        app.core.remove_rule(app.agent, rule.id)

    assert "your permissions changed" in await _stopped(app, monkeypatch, meanwhile)


async def test_pausing_the_agent_stops_the_batch(app: App, monkeypatch: pytest.MonkeyPatch) -> None:
    async def meanwhile() -> None:
        app.core.supervisor.pause(app.agent)

    assert "the agent was paused" in await _stopped(app, monkeypatch, meanwhile)


async def test_pausing_while_a_step_waits_stops_the_batch_after_it(app: App) -> None:
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    app.core.supervisor.pause(app.agent)
    app.answer(row)
    result, _ = await call
    assert str(result).startswith("Stopped before step 3: the agent was paused.")


async def test_cancelling_the_turn_stops_the_batch(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def meanwhile() -> None:
        task = app.core.supervisor.turn(app.agent)
        assert task is not None
        cancel = asyncio.create_task(app.core.supervisor.cancel(task))
        app.world.cancel = cancel  # type: ignore[attr-defined]  # kept until it is over
        await asyncio.sleep(0.01)

    assert "the request was cancelled or is over" in await _stopped(app, monkeypatch, meanwhile)


async def test_closing_the_agents_browser_stops_the_batch(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def meanwhile() -> None:
        await app.core.browser.close_agent(app.agent)

    assert "your browser" in await _stopped(app, monkeypatch, meanwhile)
    assert len(app.world.sessions) == 1  # none was opened again


async def test_a_window_the_person_closed_stops_the_batch(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def meanwhile() -> None:
        app.world.sessions[0].closed = True

    assert "your browser was closed" in await _stopped(app, monkeypatch, meanwhile)


async def test_approving_for_good_is_an_answer_and_the_batch_goes_on(app: App) -> None:
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    app.core.approve_always(row.id, "Browser(domain:b.example)")
    result, _ = await call
    assert str(result).startswith("All 3 steps ran.")
    assert app.world.log[-1] == "reload"  # the address opens twice, as in a call made alone


async def test_other_browser_calls_are_refused_while_a_batch_runs(app: App) -> None:
    refused: list[str] = []
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    for tool, arguments in (
        ("santo_browser_tab_open", {"url": A}),
        ("santo_browser_reload", {}),
        (BATCH, {"steps": [OPEN]}),
    ):
        result, is_error = await app.core.tools.invoke(app.agent, tool, arguments)
        assert is_error
        refused.append(str(result))
    assert all("a batch of yours is running" in r or "another" in r for r in refused)
    assert app.world.log == [f"goto {A}"]
    app.answer(row)
    await call
    await app.core.supervisor.wait_idle(app.agent)
    assert (await app.run(OPEN)).startswith("All 1 steps ran.")  # over: nothing is held


async def test_a_batch_waits_for_no_other_call_it_is_refused(app: App) -> None:
    outcome: list[tuple[str | ToolResult, bool]] = []

    async def script(provider: FakeProvider, prompt: str) -> None:
        opening = app.core.tools.invoke(app.agent, "santo_browser_open", {"url": B})
        single = asyncio.create_task(opening)
        row = await app.pending()  # still in flight: it would move the page under the batch
        outcome.append(await app.core.tools.invoke(app.agent, BATCH, {"steps": [OPEN]}))
        app.answer(row)
        await single
        outcome.append(await app.core.tools.invoke(app.agent, BATCH, {"steps": [OPEN]}))

    app.devin.script = script
    app.core.send(app.agent, "vai")
    await app.core.supervisor.wait_idle(app.agent)
    (first, refused), (second, failed) = outcome
    assert refused and "another call" in str(first)
    assert not failed and str(second).startswith("All 1 steps ran.")


async def test_another_agent_is_not_held_by_a_batch(app: App) -> None:
    other = app.core.create_agent("Bia").id
    app.core.add_rule(other, "allow", "Browser(domain:a.example)")
    call = await app.start(OPEN, step("open", url=B))
    row = await app.pending()
    beside = App(app.core, app.devin, app.world, other)
    assert (await beside.run(OPEN)).startswith("All 1 steps ran.")
    app.answer(row)
    await call


async def test_the_work_of_a_batch_has_a_time_budget(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert app.core.browser.batch_budget_s == 120
    app.core.browser.batch_budget_s = 0.1
    during_reload(monkeypatch, lambda: asyncio.sleep(0.2))
    result, _ = await (await app.start(OPEN, step("reload"), OPEN, OPEN))
    text = str(result)
    assert text.startswith(
        "Stopped before step 3: the batch had worked for 0.1 s. 2 step(s) not run."
    )
    assert "step 2 santo_browser_reload: ok" in text  # a step under way is not cut short


async def test_waiting_for_the_person_is_not_work(app: App) -> None:
    app.core.browser.batch_budget_s = 0.3
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    await asyncio.sleep(0.5)
    app.answer(row)
    result, _ = await call
    assert str(result).startswith("All 3 steps ran.")


async def test_a_brief_keeps_the_address_and_stays_small(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def huge(self: FakeSession) -> PageSnapshot:
        notes = tuple(f"note {n} {'y' * 300}" for n in range(24))
        return PageSnapshot(self.url, "T" * 5000, "body text", notes=notes)

    monkeypatch.setattr(FakeSession, "reload", huge)
    text = await app.run(OPEN, *[step("reload")] * 19)
    assert text.count(f"  URL: {A}") >= 20
    assert len(text) <= 60_000
    assert text.endswith("- tree None")


async def test_an_interruption_after_the_last_step_says_why_there_is_no_snapshot(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def meanwhile() -> None:
        app.core.supervisor.pause(app.agent)

    during_reload(monkeypatch, meanwhile)
    result, _ = await (await app.start(OPEN, step("reload")))
    assert str(result).startswith("All 2 steps ran.")
    assert str(result).endswith("no snapshot of the selected tab: the agent was paused")


async def test_opening_an_address_that_ends_on_another_site_stops_the_batch(app: App) -> None:
    app.core.add_rule(app.agent, "allow", "Browser(domain:b.example)")
    app.world.redirects[A] = B
    result, _ = await (await app.start(OPEN, step("key", key="Enter")))
    assert str(result).startswith("Stopped after step 1: ")
    assert "key Enter" not in app.world.log


@pytest.mark.parametrize(
    ("asked", "ended", "goes_on"),
    [
        ("http://a.example/x", "https://a.example/x", True),
        ("https://a.example/", "https://www.a.example/", True),
        ("http://www.a.example/", "https://a.example/", True),
        ("https://a.example/", "http://a.example/", False),  # a downgrade is no usual redirect
        ("https://a.example/", "https://a.example:8443/", False),
        ("https://a.example/", "https://login.a.example/", False),
        ("https://a.example/", "https://wwwa.example/", False),
    ],
)
async def test_the_usual_redirects_of_an_address_are_no_other_site(
    app: App, asked: str, ended: str, goes_on: bool
) -> None:
    app.core.add_rule(app.agent, "allow", "Browser(domain:*)")
    app.world.redirects[asked] = ended
    open_it = step("open", url=asked)
    result, _ = await (await app.start(open_it, step("key", key="Enter")))
    assert ("key Enter" in app.world.log) is goes_on, str(result)


async def test_a_retry_of_the_task_does_not_carry_the_old_batch_on(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Devin dies in the middle of a batch: the retry runs under the same task."""
    calls: list[asyncio.Task[tuple[str | ToolResult, bool]]] = []
    retried, waiting = asyncio.Event(), asyncio.Event()

    async def script(provider: FakeProvider, prompt: str) -> None:
        if calls:
            retried.set()
            await waiting.wait()
            return
        arguments = {"steps": [OPEN, step("reload"), step("key", key="Enter")]}
        calls.append(asyncio.create_task(app.core.tools.invoke(app.agent, BATCH, arguments)))
        await asyncio.sleep(0.05)
        await provider.crash()

    during_reload(monkeypatch, retried.wait)
    app.devin.script = script
    app.core.send(app.agent, "vai")
    await asyncio.wait_for(retried.wait(), 10)
    result, _ = await calls[0]
    waiting.set()
    await app.core.supervisor.wait_idle(app.agent)
    assert str(result).startswith("Stopped before step 3: the request was cancelled or is over.")
    assert "key Enter" not in app.world.log


TOKEN = "ghp_" + "a1B2c3D4" * 5


def straddling(limit: int) -> str:
    """A token that a cut at ``limit`` characters would leave the start of."""
    return f"{'x' * (limit - 12)} {TOKEN}"


@pytest.mark.parametrize(
    "where",
    ["a failure", "a title", "a note", "a reading"],
)
async def test_a_secret_is_redacted_before_anything_is_cut(
    app: App, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    async def reload(self: FakeSession) -> PageSnapshot:
        if where == "a failure":
            raise BrowserError(straddling(2000 - len("browser error: ")))
        title = straddling(200 - len("Title: ")) if where == "a title" else "Title"
        notes = (straddling(600 - 2),) if where == "a note" else ()
        return PageSnapshot(self.url, title, "body", notes=notes)

    async def read(self: FakeSession, selector: str | None = None) -> PageSnapshot:
        # The room of the last reading ends inside the token, wherever that room is.
        return PageSnapshot(self.url, "Title", f"{TOKEN} " * 1500)

    monkeypatch.setattr(FakeSession, "reload", reload)
    monkeypatch.setattr(FakeSession, "snapshot", read)
    steps = [OPEN, step("reload")]
    if where == "a reading":
        steps = [OPEN, *[step("read")] * 3]
    result, _ = await (await app.start(*steps))
    assert "ghp_" not in str(result).replace(TOKEN, "")  # whole, as a call alone would give it
    for event in app.core.audit.list(agent_id=app.agent, kind="tool.returned"):
        assert "ghp_" not in event.payload["text"]


async def _asked_or_answered(app: App, call: asyncio.Task[Any]) -> list[str]:
    """The approvals pending once the call is over, or once it asks for one."""
    async with asyncio.timeout(10):
        while not call.done() and not app.core.approvals.pending():  # noqa: ASYNC110
            await asyncio.sleep(0.005)
    return [row.title for row in app.core.approvals.pending()]


@pytest.mark.parametrize("steps", [[OPEN] * 300, [OPEN, step("click")]], ids=["300", "malformed"])
async def test_nobody_is_asked_about_a_batch_that_would_be_refused(app: App, steps: Any) -> None:
    app.core.add_rule(app.agent, "ask", f"Mcp(mcp__santobot__{BATCH})")
    call = await app.start(*steps)
    assert await _asked_or_answered(app, call) == []
    _, is_error = await call
    assert is_error


async def test_nobody_is_asked_about_a_batch_while_another_call_runs(app: App) -> None:
    app.core.add_rule(app.agent, "ask", f"Mcp(mcp__santobot__{BATCH})")
    seen: list[object] = []

    async def script(provider: FakeProvider, prompt: str) -> None:
        opening = app.core.tools.invoke(app.agent, "santo_browser_open", {"url": B})
        single = asyncio.create_task(opening)
        await app.pending()
        arguments = {"steps": [OPEN]}
        batch = asyncio.create_task(app.core.tools.invoke(app.agent, BATCH, arguments))
        async with asyncio.timeout(10):
            while not batch.done() and len(app.core.approvals.pending()) < 2:  # noqa: ASYNC110
                await asyncio.sleep(0.005)
        seen.append(len(app.core.approvals.pending()))
        app.core.approvals.decide([r.id for r in app.core.approvals.pending()], approve=True)
        seen.append((await batch)[1])
        await single

    app.devin.script = script
    app.core.send(app.agent, "vai")
    await app.core.supervisor.wait_idle(app.agent)
    assert seen == [1, True]


async def test_the_approval_a_step_needs_says_which_step_and_what_it_does(app: App) -> None:
    call = await app.start(OPEN, step("open", url=B), step("reload"))
    row = await app.pending()
    assert row.title == "Passo 2 de 3: Navegar para b.example"
    assert row.detail["passo"] == {"tool": "santo_browser_open", "arguments": {"url": B}}
    app.answer(row)
    await call


async def test_a_step_does_not_spend_a_grant_given_for_one_call(app: App) -> None:
    tool = "mcp__santobot__santo_browser_click"
    app.core.add_rule(app.agent, "ask", f"Mcp({tool})")
    arguments = {"steps": [OPEN, step("click", selector="#one")]}

    async def script(provider: FakeProvider, prompt: str) -> None:
        asking = asyncio.create_task(provider.permission(tool))  # Devin, about one click
        app.answer(await app.pending())
        await asking
        batch = asyncio.create_task(app.core.tools.invoke(app.agent, BATCH, arguments))
        # The step asks, whatever was granted to a call.
        assert await _asked_or_answered(app, batch) == ["Passo 2 de 2: santo_browser_click"]
        app.answer(await app.pending())
        await batch
        await app.core.tools.invoke(app.agent, "santo_browser_click", {"selector": "#two"})

    app.devin.script = script
    task = app.core.send(app.agent, "vai")
    await app.core.supervisor.wait_idle(app.agent)
    assert app.core.queue.get(task.id).status == "done"
    assert app.world.log == [f"goto {A}", "click #one", "click #two"]
    assert app.core.approvals.pending() == []  # the grant was still there for its call


async def test_the_closing_snapshot_is_work_within_the_budget(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    app.core.browser.batch_budget_s = 0.1
    during_reload(monkeypatch, lambda: asyncio.sleep(0.2))
    result, _ = await (await app.start(OPEN, step("reload")))
    assert str(result).endswith("no snapshot of the selected tab: the batch had worked for 0.1 s")
    assert "snapshot" not in [tool for _, tool, _ in app.trail()]


async def test_pictures_that_cannot_be_returned_are_counted_and_dropped(app: App) -> None:
    result, _ = await (await app.start(OPEN, *[step("screenshot")] * 5))
    assert isinstance(result, ToolResult)
    assert len(result.images) == 2
    assert "3 image(s) not attached" in result.text.partition("\n")[0]


async def test_the_size_limit_holds_whatever_is_in_the_answer(
    app: App, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def huge(self: FakeSession, selector: str | None = None) -> PageSnapshot:
        return PageSnapshot(self.url, "Title", "line\n" * 30_000)

    monkeypatch.setattr(FakeSession, "accessibility_tree", huge)
    text = await app.run(OPEN)
    assert len(text) <= 60_000
    assert text.startswith("All 1 steps ran.") and "step 1 santo_browser_open: ok" in text
    assert text.endswith("…[cut: the answer is at its size limit]")


async def test_the_description_has_no_word_left_over(app: App) -> None:
    (tool,) = [t for t in app.core.tools.list() if t.name == BATCH]
    assert "refused. refused." not in tool.description
