"""Asking about the screen: what is kept of it, and how it reaches the agent."""

from __future__ import annotations

import os
import stat

import pytest

from santobot import screen
from santobot.taskqueue import Task
from web import Site

PNG = b"\x89PNG-crop-of-the-screen"


@pytest.fixture
async def ana(site: Site) -> str:
    return site.core.create_agent("Ana").id


async def run_with_crop(site: Site, agent_id: str, crop_id: str) -> Task:
    task = site.core.send(agent_id, "o que é isto?", image=crop_id)
    await site.core.supervisor.wait_idle(agent_id)
    return site.core.queue.get(task.id)


async def test_the_queued_crop_goes_with_the_question(site: Site, ana: str) -> None:
    crop_id = screen.save_crop(site.core.agents.agent_dir(ana), PNG)
    task = await run_with_crop(site, ana, crop_id)
    assert task.status == "done"
    assert site.devin.last.prompts == ["o que é isto?"]
    assert site.devin.last.images == [PNG]
    (started,) = site.core.audit.list(agent_id=ana, kind="turn.started")
    assert started.payload["image"] == crop_id


async def test_a_request_whose_crop_is_gone_fails_clearly(site: Site, ana: str) -> None:
    folder = site.core.agents.agent_dir(ana)
    crop_id = screen.save_crop(folder, PNG)
    for path in folder.rglob("*.png"):
        path.unlink()
    task = await run_with_crop(site, ana, crop_id)
    assert (task.status, task.error) == (
        "failed",
        "O recorte da tela deste pedido não está mais guardado.",
    )
    assert site.devin.last.prompts == []


async def test_a_model_that_sees_no_images_is_sent_none(site: Site, ana: str) -> None:
    site.devin.model_in_use = ("fast", False)
    crop_id = screen.save_crop(site.core.agents.agent_dir(ana), PNG)
    task = await run_with_crop(site, ana, crop_id)
    assert task.status == "failed"
    assert "não recebe imagens" in (task.error or "")
    assert site.devin.last.prompts == []
    site.core.send(ana, "só texto")  # which it still takes
    await site.core.supervisor.wait_idle(ana)
    assert site.devin.last.prompts == ["só texto"]


async def test_only_the_last_crops_are_kept_and_only_their_owner_reads_them(
    site: Site, ana: str
) -> None:
    folder = site.core.agents.agent_dir(ana)
    made = [screen.save_crop(folder, bytes([number])) for number in range(screen.KEEP + 2)]
    assert len(list(folder.rglob("*.png"))) == screen.KEEP
    assert screen.read_crop(folder, made[-1]) == bytes([screen.KEEP + 1])
    with pytest.raises(screen.ScreenError):
        screen.read_crop(folder, made[1])
    if os.name == "posix":
        assert {stat.S_IMODE(p.stat().st_mode) for p in folder.rglob("*.png")} == {0o600}
        assert stat.S_IMODE((folder / "crops").stat().st_mode) == 0o700


async def test_a_crop_id_is_never_a_path(site: Site, ana: str) -> None:
    folder = site.core.agents.agent_dir(ana)
    (folder / "secret.png").write_bytes(PNG)
    for crop_id in ("../secret", str(folder / "secret")):
        with pytest.raises(screen.ScreenError):
            screen.read_crop(folder, crop_id)
