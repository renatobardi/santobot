"""The notices that tell the person an agent needs them: preferences and what the stream says."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from web import Site, running_site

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
