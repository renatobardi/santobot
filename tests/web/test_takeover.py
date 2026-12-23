"""The panel of who has an agent's browser: the pages, the changes and what is told."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from santobot.browser.driver import BrowserUnavailable
from santobot.web import quiet
from web import Reply, Site, eventually
from web.test_notices import next_of
from web.test_sse import stream

REASON = 'Entre na conta <script>alert("x")</script>'


class StubSession:
    """The part of a browser session that a takeover uses; nothing is ever launched."""

    failure: Exception | None = None
    reloads = False
    sealed = False
    page = ""

    def address(self, tab: str = "") -> str:
        return self.page

    def __init__(self, profile_dir: Path, **options: Any) -> None:
        self.headless = options["headless"]
        self.selected_id = "t1"
        self.closed = False

    async def take_over(self, tab: str = "") -> bool:
        if self.failure:
            raise self.failure
        return self.reloads

    async def hand_back(self) -> bool:
        return self.sealed

    async def dismiss(self) -> None:
        pass

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
async def ana(site: Site, monkeypatch: pytest.MonkeyPatch) -> Site:
    monkeypatch.setattr(site.core.browser, "_factory", StubSession)
    monkeypatch.setattr(site.core.browser, "_channel", "chrome")
    for name in ("failure", "reloads", "sealed", "page"):
        monkeypatch.setattr(StubSession, name, getattr(StubSession, name))
    monkeypatch.setattr(site.core.browser, "_turn", lambda agent_id: 1)  # a turn is under way
    site.core.create_agent("Ana")
    return site


@pytest.fixture
async def asked(ana: Site) -> AsyncIterator[asyncio.Task[str]]:
    """Ana waits for somebody to take her browser over."""
    asking = asyncio.create_task(ana.core.browser.request_takeover("ana", REASON))
    await eventually(lambda: bool(ana.core.browser.requests()))
    yield asking
    asking.cancel()


def holder(site: Site) -> str:
    return site.core.browser.takeover_state("ana").holder


async def change(site: Site, what: str, **form: str) -> Reply:
    return await site.post(f"/agents/ana/browser/{what}", dict(form), hx=True)


async def test_the_person_takes_the_browser_and_hands_it_back(ana: Site) -> None:
    page = (await ana.get("/agents/ana")).text
    assert "Com o agente" in page and "Assumir o navegador" in page
    taken = await change(ana, "take")
    assert taken.status == 200 and taken.text.lstrip().startswith('<section id="navegador"')
    assert "Com você" in taken.text and "Devolver ao agente" in taken.text
    assert "Assumir o navegador" not in taken.text
    back = await change(ana, "return", takeover="1")
    assert "Com o agente" in back.text and holder(ana) == "agent"
    # Without HTMX the page comes again.
    assert (await ana.post("/agents/ana/browser/take")).status == 303
    assert holder(ana) == "person"


async def test_a_request_shows_its_reason_escaped_in_both_places(
    ana: Site, asked: asyncio.Task[str]
) -> None:
    for path in ("/agents/ana", "/approvals"):
        page = (await ana.get(path)).text
        assert "Entre na conta &lt;script&gt;" in page and "<script>alert" not in page
        assert "Assumir o navegador" in page and "Recusar" in page
        assert "Nada esperando por você" not in page
        assert 'data-count="1"' in page
    reply = await change(ana, "refuse", page="approvals")
    assert reply.text.lstrip().startswith('<div id="aprovacoes"')
    assert "Entre na conta" not in reply.text
    assert "refused" in await asked


async def test_approving_in_a_batch_never_takes_the_browser(
    ana: Site, asked: asyncio.Task[str]
) -> None:
    await ana.post("/approvals/decide", {"decision": "approve", "ids": [1]}, hx=True)
    assert holder(ana) == "agent" and not asked.done()


async def test_the_panel_says_what_happened_to_the_pages(ana: Site) -> None:
    StubSession.reloads, StubSession.sealed = True, True
    ana.core.agents.set_browser_hidden("ana", True)
    assert "reabre com janela" in (await ana.get("/agents/ana")).text
    assert "recarregadas" in (await change(ana, "take")).text
    assert "espera até ela ser enviada ou limpa" in (await change(ana, "return", takeover="1")).text


async def test_a_long_wait_is_shown(ana: Site) -> None:
    ana.core.browser.remind_s = 0.05
    await change(ana, "take")
    await eventually(lambda: ana.core.browser.takeover_state("ana").reminded)
    assert "Faz tempo" in (await ana.get("/agents/ana")).text


async def test_a_browser_that_cannot_be_opened_is_explained(ana: Site) -> None:
    StubSession.failure = BrowserUnavailable("Não foi possível abrir o navegador.")
    reply = await change(ana, "take")
    assert reply.status == 422 and "Não foi possível abrir o navegador." in reply.text
    assert holder(ana) == "agent"


async def test_the_browser_can_be_hidden(ana: Site) -> None:
    reply = await change(ana, "visibility", hidden="on")
    assert '<option value="on" selected>' in reply.text
    assert ana.core.agents.get("ana").browser_hidden
    await change(ana, "take")
    refused = await change(ana, "visibility", hidden="off")
    assert refused.status == 422 and "devolva o navegador" in refused.text
    assert ana.core.agents.get("ana").browser_hidden
    assert (await change(ana, "visibility", hidden="maybe")).status == 422
    assert (await ana.post("/agents/nobody/browser/take")).status == 404


@pytest.mark.parametrize(
    ("kind", "text"),
    [
        ("browser.takeover_requested", "Ana pede que você assuma o navegador"),
        ("browser.takeover_reminder", "O navegador de Ana continua com você"),
    ],
)
async def test_the_person_is_told(ana: Site, kind: str, text: str) -> None:
    async with stream(ana, "/events") as events:
        ana.core.audit.record(kind, agent_id="ana", payload={})
        notice = (await next_of(events, kind)).get("notice")
    assert notice == {"text": text, "url": "/approvals", "seen_on": ["/approvals", "/agents/ana"]}


# --- while an agent may be the one clicking -----------------------------------------------------


@pytest.fixture
def clicked(monkeypatch: pytest.MonkeyPatch, ana: Site) -> None:
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(ana.core.computer, "last_input_at", lambda: 999.0)


async def test_taking_over_is_never_held_back_and_handing_back_is(ana: Site, clicked: None) -> None:
    assert (await change(ana, "take")).status == 200
    assert (await change(ana, "return")).status == 409
    assert holder(ana) == "person"
    assert (await change(ana, "visibility", hidden="on")).status == 409


async def test_refusing_is_never_held_back(
    ana: Site, asked: asyncio.Task[str], clicked: None
) -> None:
    assert (await change(ana, "refuse")).status == 200
    assert "refused" in await asked


CHECK = "Confira o endereço na janela antes de digitar uma senha."


@pytest.mark.parametrize(
    ("address", "shown"),
    [
        ("https://user:pw@login.example.com/x?token=abc#f", "login.example.com"),
        ("http://127.0.0.1:8000/entrar", "127.0.0.1:8000"),
        ("https://bücher.example/", "xn--bcher-kva.example"),
        ("about:blank", "nenhuma página aberta"),
        ("", "nenhuma página aberta"),
    ],
)
async def test_a_request_says_from_us_where_the_browser_is(
    ana: Site, asked: asyncio.Task[str], address: str, shown: str
) -> None:
    StubSession.page = address
    ana.core.browser._sessions["ana"] = StubSession(Path("x"), headless=False)  # type: ignore[assignment]
    for path in ("/agents/ana", "/approvals"):
        page = (await ana.get(path)).text
        assert f"O navegador está em: <code>{shown}</code>" in page, path
        assert CHECK in page and "token" not in page and "pw@" not in page


async def test_no_address_is_shown_once_the_person_has_the_browser(
    ana: Site, asked: asyncio.Task[str]
) -> None:
    StubSession.page = "https://login.example.com/"
    await change(ana, "take")
    for path in ("/agents/ana", "/approvals"):
        page = (await ana.get(path)).text
        assert "login.example.com" not in page and "O navegador está em" not in page
    assert CHECK in (await ana.get("/agents/ana")).text


async def test_a_hand_back_of_an_earlier_takeover_does_nothing(ana: Site) -> None:
    def number(reply: Reply) -> str:
        found = re.search(r'name="takeover" value="(\d+)"', reply.text)
        assert found, reply.text
        return found[1]

    first = number(await change(ana, "take"))
    await change(ana, "return", takeover=first)
    second = number(await change(ana, "take"))
    assert second != first
    for stale in ({"takeover": first}, {}):  # a form of an old page, in another tab
        reply = await change(ana, "return", **stale)
        assert reply.status == 200 and holder(ana) == "person"
        assert number(reply) == second  # it is refreshed
    await change(ana, "return", takeover=second)
    assert holder(ana) == "agent"


async def test_the_panel_says_that_a_screen_action_has_not_finished(ana: Site) -> None:
    async def left(agent_id: str) -> str:
        return "left"

    ana.core.browser.screen_settled = left
    said = "Uma ação de tela do agente ainda não terminou"
    taken = await change(ana, "take")
    assert holder(ana) == "person" and said in taken.text
    assert said not in (await change(ana, "return", takeover="1")).text
