"""The notices that tell the person an agent needs them: preferences and what the stream says."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from fakes.fake_provider import FakeProvider
from web import Site, running_site
from web.test_sse import Stream, stream

SAVE = "/notices/preferences"
ALL = ["approvals", "requests", "routines"]


def ticked(page: str) -> list[str]:
    return re.findall(r'name="kinds" value="(\w+)"[^>]*checked', page)


async def test_every_notice_starts_on(site: Site) -> None:
    page = (await site.get("/approvals")).text
    assert ticked(page) == ALL
    assert "Ativar avisos" in page


@pytest.mark.parametrize("hx", [True, False])
async def test_the_choice_is_saved(site: Site, hx: bool) -> None:
    reply = await site.post(SAVE, {"kinds": ["requests"]}, hx=hx)
    assert reply.status == (200 if hx else 303)
    if hx:
        assert ticked(reply.text) == ["requests"] and "Preferências salvas." in reply.text
    assert ticked((await site.get("/approvals")).text) == ["requests"]
    assert (await site.post(SAVE, hx=hx)).status == (200 if hx else 303)  # nothing ticked
    assert ticked((await site.get("/approvals")).text) == []
    await site.post(SAVE, {"kinds": ALL}, hx=hx)
    assert ticked((await site.get("/approvals")).text) == ALL
    saved = [event.payload for event in site.core.audit.list(kind="notices.changed")]
    assert saved == [{"on": ["requests"]}, {"on": []}, {"on": ALL}]


async def test_the_choice_survives_a_restart(tmp_path: Path) -> None:
    home = tmp_path / "home"
    async with running_site(home) as first:
        await first.post(SAVE, {"kinds": ["routines"]})
    async with running_site(home) as second:
        assert ticked((await second.get("/approvals")).text) == ["routines"]


async def test_an_unknown_kind_saves_nothing(site: Site) -> None:
    reply = await site.post(SAVE, {"kinds": ["requests", "tudo"]}, hx=True)
    assert reply.status == 422 and "Tipo de aviso desconhecido." in reply.text
    assert ticked((await site.get("/approvals")).text) == ALL


async def test_saving_needs_our_own_page(site: Site) -> None:
    headers = site.session | {"Content-Type": "application/x-www-form-urlencoded"}
    assert (await site.raw("POST", SAVE, headers, b"")).status == 403
    assert ticked((await site.get("/approvals")).text) == ALL


# --- what the stream says ----------------------------------------------------------------------


async def next_of(events: Stream, *kinds: str) -> dict[str, Any]:
    while (found := await events.event())[0] not in kinds:
        pass
    return found[1]


async def fail(provider: FakeProvider, prompt: str) -> None:
    raise RuntimeError("segredo do erro")


async def test_a_pending_approval_is_told_without_its_content(site: Site) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as events:
        asking = asyncio.create_task(
            site.core.approvals.request(
                "ana",
                origin="tool",
                rule="Exec(regra)",
                title="título secreto",
                detail={"command": "comando secreto", "path": "/caminho/secreto"},
                reason="motivo secreto",
            )
        )
        notice = (await next_of(events, "approval.requested")).get("notice")
        asking.cancel()
    assert notice == {
        "text": "Ana pede aprovação",
        "url": "/approvals",
        "seen_on": ["/approvals", "/agents/ana"],
    }


@pytest.mark.parametrize(("script", "ending"), [(None, "concluído"), (fail, "falhou")])
async def test_the_end_of_the_persons_own_request_is_told(
    site: Site, script: Any, ending: str
) -> None:
    site.core.create_agent("Ana")
    if script:
        site.devin.script = script
    async with stream(site, "/events") as events:
        site.core.send("ana", "pedido secreto")
        notice = (await next_of(events, "task.finished")).get("notice")
    assert notice == {
        "text": f"Pedido para Ana {ending}",
        "url": "/agents/ana",
        "seen_on": ["/agents/ana"],
    }


async def test_a_request_from_the_command_line_is_the_persons_too(site: Site) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as events:
        site.core.send("ana", "oi", source="cli")
        notice = (await next_of(events, "task.finished")).get("notice")
    assert notice is not None and notice["text"] == "Pedido para Ana concluído"


@pytest.mark.parametrize("source", ["agent:bia", "routine:1", "channel:geral"])
async def test_what_others_asked_for_is_not_told(site: Site, source: str) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as events:
        site.core.supervisor.enqueue("ana", "oi", source=source)
        assert "notice" not in await next_of(events, "task.finished")


async def test_a_cancelled_request_is_not_told(site: Site) -> None:
    site.core.create_agent("Ana")
    site.core.supervisor.pause("ana")
    async with stream(site, "/events") as events:
        task = site.core.send("ana", "oi")
        await site.core.supervisor.cancel(task.id)
        assert "notice" not in await next_of(events, "task.finished")


@pytest.mark.parametrize("kind", ["routine.failed", "routine.timeout"])
async def test_a_failed_routine_is_told(site: Site, kind: str) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as events:
        payload = {"name": "rotina secreta", "error": "erro secreto"}
        site.core.audit.record(kind, agent_id="ana", payload=payload)
        notice = (await next_of(events, kind)).get("notice")
    assert notice == {
        "text": "Rotina de Ana falhou",
        "url": "/agents/ana",
        "seen_on": ["/routines"],
    }


async def test_a_kind_turned_off_is_not_told(site: Site) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as events:
        await site.post(SAVE, {"kinds": ["requests"]})  # read at once, without a reload
        site.core.audit.record("routine.failed", agent_id="ana")
        assert "notice" not in await next_of(events, "routine.failed")
        site.core.send("ana", "oi")
        assert "notice" in await next_of(events, "task.finished")


async def test_nothing_else_carries_a_notice(site: Site) -> None:
    site.core.create_agent("Ana")
    async with stream(site, "/events") as everyone, stream(site, "/agents/ana/events") as ana:
        site.core.audit.record("routine.finished", agent_id="ana")
        site.core.audit.record("routine.failed", agent_id="ana")
        assert "notice" not in await next_of(everyone, "routine.finished")
        assert "notice" in await next_of(everyone, "routine.failed")
        # The stream of one conversation only draws it.
        assert "notice" not in await next_of(ana, "routine.failed")
