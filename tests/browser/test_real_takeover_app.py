"""The takeover through the whole app: tools, audit, the agent's turn. Always windowless here."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import pytest

from browser import web as site
from browser.conftest import _channel
from browser.test_batch import App, step
from fakes.fake_provider import FakeDevin, FakeProvider
from santobot.core import Core, build_core

api = pytest.importorskip("playwright.async_api")

pytestmark = site.REAL

MARKER = "zq9marker7xv"
HOME = (
    "<title>Home</title><button id=go onclick=\"document.title='Done'\">go</button>"
    "<a id=out href='{other}/theirs'>out</a>"
)
THEIRS = "<title>Theirs</title><input id=q aria-label=Q><input type=password id=p>"


@pytest.fixture
async def app(tmp_path: Path, web: site.Web) -> AsyncIterator[App]:
    _channel()
    web.pages["/"] = HOME
    web.pages["/theirs"] = THEIRS
    devin = FakeDevin()
    core = build_core(
        tmp_path / "home",
        bridge_url="http://127.0.0.1:45678",
        provider_factory=devin.factory,
        env={},
    )
    core.browser._headless = True
    await core.start()
    agent = core.create_agent("Ana").id
    core.add_rule(agent, "allow", "Browser(domain:127.0.0.1)")
    yield App(core, devin, None, agent)  # type: ignore[arg-type]  # no fake browser here
    await core.stop()


class Turn:
    """A turn of the agent that lasts for as long as the test wants it."""

    def __init__(self, app: App, agent: str = "") -> None:
        self.app = app
        self.agent = agent or app.agent
        self._calls: asyncio.Queue[tuple[str, dict[str, Any], asyncio.Future[Any]] | None]
        self._calls = asyncio.Queue()

    async def __aenter__(self) -> Turn:
        running: set[asyncio.Task[None]] = set()
        started = asyncio.Event()

        async def one(name: str, arguments: dict[str, Any], answer: asyncio.Future[Any]) -> None:
            result = await self.app.core.tools.invoke(self.agent, name, arguments)
            answer.set_result(result)

        async def script(provider: FakeProvider, prompt: str) -> None:
            started.set()
            while asked := await self._calls.get():
                task = asyncio.create_task(one(*asked))  # as the bridge: it goes on by itself
                running.add(task)

        self.app.devin.script = script
        self.app.core.send(self.agent, "vai")
        async with asyncio.timeout(10):
            await started.wait()
        return self

    async def __aexit__(self, *_: object) -> None:
        self._calls.put_nowait(None)
        if self.app.core.agents.find(self.agent) is None:  # deleted: its worker went with it
            return
        async with asyncio.timeout(30):
            await self.app.core.supervisor.wait_idle(self.agent)

    def start(self, name: str, **arguments: Any) -> asyncio.Future[Any]:
        answer: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        full = name if name.startswith("santo_") else f"santo_browser_{name}"
        self._calls.put_nowait((full, arguments, answer))
        return answer

    async def ok(self, name: str, **arguments: Any) -> str:
        result, failed = await asyncio.wait_for(self.start(name, **arguments), 40)
        assert not failed, result
        return str(result)

    async def refused(self, name: str, **arguments: Any) -> str:
        result, failed = await asyncio.wait_for(self.start(name, **arguments), 40)
        assert failed, result
        return str(result)


def page(core: Core, agent: str) -> Any:
    """What the person has in front of them."""
    return core.browser._sessions[agent]._browser_context().pages[0]


async def settled(what: Callable[[], object]) -> None:
    async with asyncio.timeout(20):
        while not what():  # noqa: ASYNC110
            await asyncio.sleep(0.02)


def state(app: App) -> Any:
    return app.core.browser.takeover_state(app.agent)


def kinds(app: App, agent: str = "") -> list[str]:
    events = app.core.audit.list(agent_id=agent or app.agent, limit=1000)
    return [e.kind for e in events if e.kind.startswith("browser.take") or e.kind in _OURS]


_OURS = ("browser.handed_back", "browser.refused")


async def test_a_click_waits_and_runs_after_the_hand_back(app: App, web: site.Web) -> None:
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        assert state(app).holder == "person"
        click = turn.start("click", selector="#go")
        await asyncio.sleep(0.5)
        assert not click.done() and await page(app.core, app.agent).title() == "Home"
        await app.core.browser.hand_back(app.agent)
        result, failed = await click
        assert not failed and "Title: Done" in result
        assert "the person handed the browser back" in result
    assert kinds(app) == ["browser.taken", "browser.handed_back"]
    (back,) = app.core.audit.list(agent_id=app.agent, kind="browser.handed_back")
    assert set(back.payload) == {"seconds"}


async def test_the_wait_has_a_limit_and_a_clear_error(app: App, web: site.Web) -> None:
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        app.core.browser.control(app.agent).limit_s = 0.3
        assert "the person still has the browser" in await turn.refused("snapshot")
        assert "the person still has the browser" in await turn.refused("downloads")


async def test_nothing_the_person_does_reaches_the_agent_or_is_kept(
    app: App, web: site.Web, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    answers = []
    async with Turn(app) as turn:
        answers.append(await turn.ok("open", url=web.ok("/")))
        asked = turn.start("request_takeover", reason="Entre na sua conta")
        await settled(lambda: state(app).reason)
        await app.core.browser.take_over(app.agent)
        theirs = page(app.core, app.agent)
        await theirs.click("#out")  # to a site nobody approved
        await theirs.fill("#q", MARKER)
        await theirs.fill("#p", MARKER)
        await theirs.goto(f"{web.other('/theirs')}?code={MARKER}")
        await theirs.evaluate("name => document.title = name", MARKER)
        await app.core.browser.hand_back(app.agent)
        result, failed = await asked
        assert not failed
        answers.append(result)
        for name in ("snapshot", "tabs", "read", "back", "screenshot"):
            answers.append(str((await turn.start(name))[0]))
    assert "the person handed the browser back" in answers[1]
    assert MARKER not in "".join(answers)
    assert "localhost" not in "".join(answers[1:])
    database = app.core.db.query("SELECT payload FROM events") + app.core.db.query(
        "SELECT detail FROM approvals"
    )
    assert MARKER not in json.dumps([list(row) for row in database])
    for file in (tmp_path / "home" / "audit").iterdir():
        assert MARKER not in file.read_text()
    assert MARKER not in caplog.text
    # The hosts the person visited are not approved by it.
    assert app.core.browser._hosts[app.agent] == {f"127.0.0.1:{web.port}"}


async def test_the_agent_asks_and_the_person_refuses(app: App) -> None:
    async with Turn(app) as turn:
        asked = turn.start("request_takeover", reason="  Há um CAPTCHA  ")
        await settled(lambda: state(app).reason)
        assert (state(app).holder, state(app).reason) == ("agent", "Há um CAPTCHA")
        assert app.core.browser.requests() == [(app.agent, "Há um CAPTCHA")]
        assert "already" in await turn.refused("request_takeover", reason="outra vez")
        assert app.core.browser.refuse_takeover(app.agent) is True
        result, failed = await asked
        assert not failed and "refused" in result
        assert app.core.browser.requests() == []
        assert app.core.browser.refuse_takeover(app.agent) is False
    assert kinds(app) == ["browser.takeover_requested", "browser.refused"]


async def test_a_request_is_bounded_and_never_a_step_of_a_batch(app: App) -> None:
    async with Turn(app) as turn:
        assert "at most 300" in await turn.refused("request_takeover", reason="x" * 301)
        assert "must have" in await turn.refused("request_takeover", reason="")
        steps = [step("request_takeover", reason="x")]
        assert "must be a santo_browser_* tool" in await turn.refused("batch", steps=steps)


async def test_a_request_goes_with_its_turn(app: App) -> None:
    async with Turn(app) as turn:
        asked = turn.start("request_takeover", reason="login")
        await settled(lambda: state(app).reason)
        (running,) = app.core.queue.list(app.agent, statuses=["running"])
        await app.core.supervisor.cancel(running.id)
        result, failed = await asked
        assert failed and "cancelled or is over" in result
    assert app.core.browser.requests() == []


async def test_a_batch_pauses_at_its_next_step(app: App, web: site.Web) -> None:
    app.core.browser.batch_budget_s = 3.0
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        steps = [step("wait", timeout_s=1), step("click", selector="#go")]
        steps.insert(0, step("wait", text="never", timeout_s=1))
        running = turn.start("batch", steps=[step("wait", timeout_s=1), step("read")])
        await app.core.browser.take_over(app.agent)
        await asyncio.sleep(4)  # longer than all the work a batch may do
        assert not running.done()
        await app.core.browser.hand_back(app.agent)
        result, failed = await running
        assert not failed and "All 2 steps ran" in str(result), result


async def test_two_agents_are_independent(app: App, web: site.Web) -> None:
    other = app.core.create_agent("Bia").id
    app.core.add_rule(other, "allow", "Browser(domain:127.0.0.1)")
    async with Turn(app) as mine, Turn(app, other) as theirs:
        await mine.ok("open", url=web.ok("/"))
        await theirs.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        assert "Title: Done" in await theirs.ok("click", selector="#go")
        assert app.core.browser.takeover_state(other).holder == "agent"


@pytest.mark.parametrize("how", ["window", "pause", "delete"])
async def test_the_takeover_ends_cleanly(app: App, web: site.Web, how: str) -> None:
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        theirs = page(app.core, app.agent)
        click = turn.start("click", selector="#go")
        await asyncio.sleep(0.3)
        if how == "window":
            await theirs.close()
        elif how == "pause":
            app.core.supervisor.pause(app.agent)
        else:
            deleting = asyncio.create_task(app.core.delete_agent(app.agent))
        result, failed = await asyncio.wait_for(click, 20)
        said = {"window": "closed", "pause": "paused", "delete": "deleted"}[how]
        assert failed and said in result and "nothing was done" in result
        if how == "delete":
            await deleting
        else:
            await settled(lambda: state(app).holder == "agent")
        if how == "pause":  # pausing takes power: the rest of the turn gets no browser
            assert "paused" in await turn.refused("snapshot")
        elif how == "window":  # as closing it at any other time: the next call opens another
            assert "Title: Home" in await turn.ok("open", url=web.ok("/"))
    (ended,) = app.core.audit.list(agent_id=app.agent, kind="browser.takeover_ended")
    assert ended.payload["why"] == {"window": "closed", "pause": "paused", "delete": "deleted"}[how]
    if how == "pause":
        app.core.supervisor.resume(app.agent)
        async with Turn(app) as later:  # resumed, a new turn has it again
            await later.ok("snapshot")


async def test_the_screen_tools_wait_for_nothing_but_are_refused_meanwhile(app: App) -> None:
    await app.core.browser.take_over(app.agent)
    async with Turn(app) as turn:
        for name in ("santo_screen_capture", "santo_window_list"):
            assert "the person has the browser" in await turn.refused(name)


async def test_the_person_is_reminded_once_and_nothing_is_taken_back(app: App) -> None:
    app.core.browser.remind_s = 0.2
    await app.core.browser.take_over(app.agent)
    await settled(lambda: state(app).reminded)
    assert state(app).holder == "person"
    assert kinds(app) == ["browser.taken", "browser.takeover_reminder"]


async def test_the_browser_is_not_changed_while_the_person_has_it(app: App) -> None:
    await app.core.browser.take_over(app.agent)
    with pytest.raises(ValueError, match="devolva"):
        await app.core.set_browser_hidden(app.agent, True)


async def test_the_panel_says_that_the_agent_waits_for_a_password(app: App, web: site.Web) -> None:
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        theirs = page(app.core, app.agent)
        web.pages["/login"] = "<title>Login</title><input type=password>"
        await theirs.goto(web.ok("/login"))
        await theirs.fill("input", "secret")
        await app.core.browser.hand_back(app.agent)
        assert state(app).sealed
        assert "password is filled in" in await turn.ok("snapshot")
        assert state(app).sealed
        await turn.ok("open", url=web.ok("/"))
        assert not state(app).sealed


async def test_every_browser_tool_waits_while_the_person_has_it(app: App, web: site.Web) -> None:
    ref = {"selector": "#go"}
    arguments: dict[str, dict[str, Any]] = {
        "open": {"url": web.ok("/")},
        "tab_open": {"url": web.ok("/")},
        "read": {},
        "snapshot": {},
        "click": ref,
        "type": {**ref, "text": "x"},
        "wait": {},
        "scroll": {"direction": "down"},
        "key": {"key": "Enter"},
        "select": {**ref, "checked": True},
        "fill": {"fields": [{**ref, "text": "x"}]},
        "screenshot": {},
        "downloads": {},
        "download_cancel": {},
        "upload": {"paths": ["note.txt"]},
        "dialog": {"id": "d1", "accept": False},
        "tabs": {},
        "tab_select": {"id": "t1"},
        "tab_close": {"id": "t1"},
        "back": {},
        "forward": {},
        "reload": {},
    }
    names = {t.name.removeprefix("santo_browser_") for t in app.core.tools.list()}
    browser = {name for name in names if not name.startswith("santo_")}
    assert browser - {"batch", "request_takeover"} == set(arguments)
    (app.core.agents.get(app.agent).workspace / "note.txt").write_text("x")
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        app.core.browser.control(app.agent).limit_s = 0.05
        for name, given in arguments.items():
            assert "still has the browser" in await turn.refused(name, **given), name


@pytest.mark.parametrize("mode", ["ask", "full"])
@pytest.mark.parametrize("by", ["itself", "its popup"])
async def test_a_page_that_never_stops_navigating_tells_nothing_of_where_the_person_was(
    app: App, web: site.Web, mode: str, by: str
) -> None:
    """Every 5 ms, so that some navigation falls into every gap of the hand-back."""
    spin = f"setInterval(() => {{ %s = '{{other}}/{MARKER}' }}, 5)"
    web.pages[f"/{MARKER}"] = f"<title>{MARKER}</title><script>{spin % 'location.href'}</script>"
    web.pages["/opens"] = f"<title>Opens</title><script>{spin % 'opener.location.href'}</script>"
    web.pages["/"] = (
        "<title>Home</title><button onclick=\"window.open('{other}/opens')\">o</button>"
    )
    app.core.set_mode(app.agent, mode)
    for _ in range(4):
        async with Turn(app) as turn:
            await turn.ok("open", url=web.ok("/"))
            await app.core.browser.take_over(app.agent)
            theirs = page(app.core, app.agent)
            if by == "itself":
                await theirs.goto(web.other(f"/{MARKER}"), wait_until="commit")
            else:
                async with theirs.context.expect_page():
                    await theirs.click("button")
            await asyncio.sleep(0.3)
            before = app.core.audit.tail(limit=1)[0].id
            await app.core.browser.hand_back(app.agent)
            await asyncio.sleep(0.3)
            answers = []
            for name in ("tabs", "snapshot", "tabs"):
                call = turn.start(name)
                done, _ = await asyncio.wait({call}, timeout=10)
                assert done, app.core.approvals.pending()  # a question only a person ends
                answers.append(str(call.result()[0]))
            told = "".join(answers)
            assert MARKER not in told and "localhost" not in told, told
            since = app.core.audit.list(after_id=before, limit=1000)
            recorded = json.dumps([event.payload for event in since])
            assert MARKER not in recorded and "localhost" not in recorded, recorded
            assert app.core.browser._hosts[app.agent] <= {f"127.0.0.1:{web.port}"}


async def test_nothing_that_an_off_scope_page_does_at_the_hand_back_is_kept(
    app: App, web: site.Web
) -> None:
    web.pages["/loads"] = (
        f"<a id=a href=/{MARKER}.txt>x</a><script>setInterval(() => {{ a.click();"
        " confirm('hi') }, 5)</script>"
    )
    web.pages[f"/{MARKER}.txt"] = site.attachment(b"x", f"{MARKER}.txt")
    web.pages["/"] = "<title>Home</title>"
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/"))
        await app.core.browser.take_over(app.agent)
        theirs = page(app.core, app.agent)

        async def person_dismisses(dialog: Any) -> None:
            with contextlib.suppress(api.Error):  # its page may be gone by then
                await dialog.dismiss()

        theirs.on("dialog", person_dismisses)
        await theirs.goto(web.other("/loads"), wait_until="commit")
        await asyncio.sleep(0.5)
        before = app.core.audit.tail(limit=1)[0].id
        await app.core.browser.hand_back(app.agent)
        told = await turn.ok("downloads") + await turn.ok("tabs")
        assert MARKER not in told and "localhost" not in told, told
    since = app.core.audit.list(after_id=before, limit=1000)
    assert "localhost" not in json.dumps([event.payload for event in since])


async def test_where_the_browser_is_follows_the_page_while_the_request_waits(
    app: App, web: site.Web
) -> None:
    web.pages["/moves"] = (
        "<script>setTimeout(() => location.href = 'http://127.0.0.1:1/', 1000)</script>"
    )
    web.pages["/"] = "<title>Home</title>"
    told: list[str] = []
    publish = app.core.audit.publish_transient

    def noted(kind: str, **options: Any) -> None:
        told.append(kind)
        publish(kind, **options)

    app.core.audit.publish_transient = noted  # type: ignore[method-assign]
    async with Turn(app) as turn:
        await turn.ok("open", url=web.ok("/moves"))
        asked = turn.start("request_takeover", reason="login")
        await settled(lambda: state(app).reason)
        assert state(app).host == f"127.0.0.1:{web.port}"
        await settled(lambda: state(app).host != f"127.0.0.1:{web.port}")
        await settled(lambda: "browser.takeover_note" in told)
        await app.core.browser.take_over(app.agent)
        assert state(app).host == ""
        await app.core.browser.hand_back(app.agent)
        await asked
