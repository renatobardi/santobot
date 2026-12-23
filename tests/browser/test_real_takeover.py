"""The person taking the browser over, in the installed Chrome/Edge: always windowless here."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from browser import web as site
from browser.conftest import _channel
from browser.test_batch import App
from fakes.fake_provider import FakeDevin
from santobot.core import build_core

pytestmark = site.REAL


@pytest.fixture
async def app(tmp_path: Path) -> AsyncIterator[App]:
    """The whole app, wanting visible windows; the suite forces each launch to be windowless."""
    _channel()
    devin = FakeDevin()
    core = build_core(
        tmp_path / "home",
        bridge_url="http://127.0.0.1:45678",
        provider_factory=devin.factory,
        env={},
    )
    await core.start()
    agent = core.create_agent("Ana").id
    core.add_rule(agent, "allow", "Browser(domain:127.0.0.1)")
    yield App(core, devin, None, agent)  # type: ignore[arg-type]  # no fake browser here
    await core.stop()


async def use(app: App, name: str, agent: str = "", **arguments: object) -> str:
    """One tool call as the bridge makes it during a turn; the answer must not be an error."""
    result, failed = await app.during_turn(
        lambda: app.core.tools.invoke(agent or app.agent, f"santo_browser_{name}", arguments)
    )
    assert not failed, result
    return str(result)


async def test_switching_hidden_and_visible_keeps_the_cookies(
    app: App, web: site.Web, asked_headless: list[bool]
) -> None:
    web.pages["/login"] = (
        200,
        {"Content-Type": "text/html", "Set-Cookie": "session=abc; Max-Age=3600"},
        b"<title>In</title>",
    )
    web.pages["/me"] = "<title>Me</title><script>document.write(document.cookie)</script>"
    await use(app, "open", url=web.ok("/login"))
    await app.core.set_browser_hidden(app.agent, True)
    assert "session=abc" in await use(app, "open", url=web.ok("/me"))
    assert asked_headless == [False, True]
    events = app.core.audit.list(agent_id=app.agent, kind="agent.browser_changed")
    assert [event.payload for event in events] == [{"hidden": True}]
