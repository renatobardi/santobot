"""Asking about the screen: what is kept of it, and how it reaches the agent."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import re
import stat
from pathlib import Path

import pytest

import screens
from santobot import screen
from santobot.computer import capture
from santobot.taskqueue import Task
from santobot.web import quiet
from web import CLI, Reply, Site, eventually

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


# --- the panel -------------------------------------------------------------------------------

BASE = "/agents/ana/screen"
QUERY = "&".join(f"{key}={value}" for key, value in screens.RECT.items())


class Screen:
    def __init__(self) -> None:
        self.grabs = 0

    def grab(self) -> tuple[bytes, int, int]:
        self.grabs += 1
        return screens.grab()


@pytest.fixture
async def fake(site: Site, ana: str, monkeypatch: pytest.MonkeyPatch) -> Screen:
    fake = Screen()
    monkeypatch.setattr(site.core.screen, "grab", fake.grab)
    return fake


async def take(site: Site) -> str:
    """The address of the capture just made."""
    reply = await site.post(BASE, hx=True)
    assert reply.status == 200, reply.text
    found = re.search(r'data-picture="(/agents/ana/screen/[\w-]+)"', reply.text)
    assert found
    return found[1]


async def send(site: Site, shot: str, prompt: str = "que erro é este?", **rect: int) -> Reply:
    return await site.post(f"{shot}/send", {"prompt": prompt, **screens.RECT, **rect}, hx=True)


def files(home: Path) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in home.rglob("*") if path.is_file()}


def pictures(home: Path) -> list[bytes]:
    return [data for data in files(home).values() if data.startswith(b"\x89PNG")]


async def test_only_the_crop_is_stored_and_sent(site: Site, fake: Screen) -> None:
    shot = await take(site)
    whole = await site.get(shot)
    assert whole.headers["Content-Type"] == "image/png"
    assert whole.headers["Cache-Control"] == "no-store"
    assert capture.png_size(whole.content) == (1280, 720)
    assert pictures(site.core.home) == []

    preview = await site.post(f"{shot}/crop", dict(screens.RECT), hx=True)
    assert f'data-picture="{shot}/crop?' in preview.text.replace("&amp;", "&")
    shown = (await site.get(f"{shot}/crop?{QUERY}")).content
    assert screens.decode(shown) == (600, 400, {screens.INSIDE})
    assert pictures(site.core.home) == []

    assert (await send(site, shot)).status == 200
    await site.core.supervisor.wait_idle("ana")
    assert site.devin.last.prompts == ["que erro é este?"]
    assert site.devin.last.images == [shown]
    assert pictures(site.core.home) == [shown]
    # Nothing of the whole screen, in whatever shape, anywhere in the data folder.
    traces = [whole.content, base64.b64encode(whole.content)[:200]]
    traces += [bytes((*screens.OUTSIDE,)) * 8, bytes((*screens.OUTSIDE[::-1], 255)) * 8]
    for path, data in files(site.core.home).items():
        assert not any(trace in data for trace in traces), path
    assert not site.core.screen.pending
    assert (await site.get(shot)).status == 404

    captured, sent = (
        site.core.audit.list(agent_id="ana", kind=kind)
        for kind in ("screen.captured", "screen.sent")
    )
    assert [event.payload for event in captured] == [{}]
    assert [event.payload for event in sent] == [
        {
            "width": 600,
            "height": 400,
            "bytes": len(shown),
            "sha256": hashlib.sha256(shown).hexdigest(),
        }
    ]


async def test_the_conversation_shows_the_crop_to_the_session_only(
    site: Site, fake: Screen
) -> None:
    await send(site, await take(site))
    await site.core.supervisor.wait_idle("ana")
    page = await site.get("/agents/ana")
    (address,) = re.findall(r'data-picture="(/agents/ana/crops/[\d-]+)"', page.text)
    assert screens.decode((await site.get(address)).content)[:2] == (600, 400)
    assert (await site.raw("GET", address)).status == 401
    assert (await site.raw("GET", address, site.session)).headers["Content-Type"] != "image/png"
    site.core.create_agent("Bia")
    assert (await site.get(address.replace("ana", "bia"))).status == 404


async def test_a_capture_is_used_once(site: Site, fake: Screen) -> None:
    shot = await take(site)
    assert (await send(site, shot)).status == 200
    assert (await send(site, shot)).status == 404
    assert len(site.core.queue.list("ana")) == 1


async def test_a_capture_expires(site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(screen, "TTL_S", 0.05)
    shot = await take(site)
    await eventually(lambda: not site.core.screen.pending)
    assert (await site.get(shot)).status == 404
    assert (await send(site, shot)).status == 404
    assert pictures(site.core.home) == [] and site.core.queue.list("ana") == []


async def test_cancelling_leaves_nothing(site: Site, fake: Screen) -> None:
    shot = await take(site)
    reply = await site.post(f"{shot}/cancel", hx=True)
    assert reply.status == 200 and "data-picture" not in reply.text
    assert not site.core.screen.pending
    assert (await site.get(shot)).status == 404
    assert (await send(site, shot)).status == 404
    assert pictures(site.core.home) == [] and site.core.queue.list("ana") == []


async def test_a_capture_belongs_to_one_agent_and_a_new_one_replaces_it(
    site: Site, fake: Screen
) -> None:
    site.core.create_agent("Bia")
    first = await take(site)
    assert (await site.get(first.replace("ana", "bia"))).status == 404
    second = await take(site)
    assert first != second
    assert (await site.get(first)).status == 404
    assert (await site.post(f"{first}/cancel", hx=True)).status == 200  # of the old one only
    assert (await site.get(second)).status == 200


async def test_only_the_persons_own_session_captures_or_sees(site: Site, fake: Screen) -> None:
    token = site.core.bridge_tokens.issue("ana")
    for headers, status in (
        ({}, 401),
        (site.session, 403),  # no CSRF token
        (site.session | {"Origin": site.origin}, 403),
        (site.reader | {"Origin": "http://127.0.0.1:1"}, 403),
        ({"Authorization": f"Bearer {token}", "Origin": site.origin}, 401),
        ({"Authorization": f"Bearer {CLI}", "Origin": site.origin}, 401),
    ):
        assert (await site.raw("POST", BASE, headers)).status == status, headers
    assert fake.grabs == 0
    shot = await take(site)
    assert (await site.raw("GET", shot)).status == 401
    assert not (await site.raw("GET", shot, site.session)).content.startswith(b"\x89PNG")
    assert (await site.raw("POST", f"{shot}/send", site.session)).status == 403
    # No tool for agents: the only one about the screen is their own, approved capture.
    assert not [t.name for t in site.core.tools.list() if re.search("_(ask|crop|region)", t.name)]


async def test_capturing_and_sending_wait_for_the_input_to_settle(
    site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    shot = await take(site)
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 999.0)
    assert (await site.post(BASE, hx=True)).status == 409
    assert (await send(site, shot)).status == 409
    assert fake.grabs == 1 and site.core.queue.list("ana") == []


@pytest.mark.parametrize(
    "rect",
    [
        {"x": -1},
        {"y": -1},
        {"width": 7},
        {"height": 0},
        {"width": -300},
        {"x": 981},
        {"y": 521},
        {"width": 10**30},
    ],
)
async def test_a_rectangle_off_the_picture_or_tiny_is_refused(
    site: Site, fake: Screen, rect: dict[str, int]
) -> None:
    shot = await take(site)
    for path in ("crop", "send"):
        reply = await site.post(f"{shot}/{path}", {"prompt": "?", **screens.RECT, **rect}, hx=True)
        assert reply.status == 422, path
    query = "&".join(f"{key}={value}" for key, value in (screens.RECT | rect).items())
    assert (await site.get(f"{shot}/crop?{query}")).status == 422
    assert pictures(site.core.home) == [] and site.core.queue.list("ana") == []
    assert site.core.screen.pending


async def test_what_cannot_be_sent_is_refused_and_the_capture_kept(
    site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    shot = await take(site)
    assert "Escreva a pergunta" in (await send(site, shot, "  ")).text
    monkeypatch.setattr(screen, "MAX_IMAGE_BYTES", 100)
    assert "grande demais" in (await send(site, shot)).text
    assert site.core.screen.pending and site.core.queue.list("ana") == []


async def test_a_model_known_to_see_no_images_gets_no_capture(site: Site, fake: Screen) -> None:
    site.devin.model_in_use = ("fast", False)
    site.core.send("ana", "oi")
    await site.core.supervisor.wait_idle("ana")
    reply = await site.post(BASE, hx=True)
    assert reply.status == 422 and "não recebe imagens" in reply.text
    assert fake.grabs == 0


async def test_a_refused_screen_recording_says_how_to_allow_it(
    site: Site, ana: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(capture, "screen_access_granted", lambda: False)  # before any grab
    reply = await site.post(BASE, hx=True)
    assert reply.status == 422
    assert "Gravação de Tela" in reply.text
    assert site.core.audit.list(kind="screen.captured") == []


async def test_the_command_line_lands_on_the_button_without_capturing(
    site: Site, fake: Screen
) -> None:
    page = await site.get("/agents/ana?view=screen")
    assert "data-highlight" in page.text and "Nada é capturado" in page.text
    assert "autofocus" not in page.text
    assert "data-highlight" not in (await site.get("/agents/ana")).text
    assert fake.grabs == 0


# --- counting down ---------------------------------------------------------------------------

COUNTDOWN = f"{BASE}/countdown"


async def test_the_countdown_only_asks_leave_and_captures_nothing(site: Site, fake: Screen) -> None:
    assert (await site.post(COUNTDOWN, hx=True)).status == 204
    assert fake.grabs == 0 and not site.core.screen.pending
    assert site.core.audit.list(kind="screen.captured") == []
    assert (await site.raw("POST", COUNTDOWN, site.session)).status == 403


async def test_a_countdown_cannot_be_started_by_synthetic_input(
    site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    # It ends when the quiet period does: checking only then would let an agent's click through.
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 999.0)
    assert (await site.post(COUNTDOWN, hx=True)).status == 409


async def test_no_countdown_for_a_model_known_to_see_no_images(site: Site, fake: Screen) -> None:
    site.devin.model_in_use = ("fast", False)
    site.core.send("ana", "oi")
    await site.core.supervisor.wait_idle("ana")
    reply = await site.post(COUNTDOWN, hx=True)
    assert reply.status == 422 and "não recebe imagens" in reply.text


# --- deleting the agent ----------------------------------------------------------------------


async def test_deleting_an_agent_deletes_its_crops_and_only_those(site: Site, fake: Screen) -> None:
    await send(site, await take(site))
    await site.core.supervisor.wait_idle("ana")
    folder = site.core.agents.agent_dir("ana")
    (folder / "workspace" / "keep.png").write_bytes(PNG)
    site.core.create_agent("Bia")
    other = screen.save_crop(site.core.agents.agent_dir("bia"), PNG)

    await site.core.delete_agent("ana")

    assert not (folder / "crops").exists()
    assert (folder / "workspace" / "keep.png").exists()
    assert screen.read_crop(site.core.agents.agent_dir("bia"), other) == PNG


async def test_cancelling_never_waits_for_the_input_to_settle(
    site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    shot = await take(site)
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 999.0)
    assert (await site.post(f"{shot}/cancel", hx=True)).status == 200
    assert not site.core.screen.pending


async def test_deleting_an_agent_drops_the_capture_being_marked(site: Site, fake: Screen) -> None:
    await take(site)
    await site.core.delete_agent("ana")
    assert not site.core.screen.pending


async def test_an_agent_deleted_while_the_screen_was_being_captured_keeps_nothing(
    site: Site, fake: Screen, monkeypatch: pytest.MonkeyPatch
) -> None:
    loop = asyncio.get_running_loop()

    def grab() -> tuple[bytes, int, int]:  # in a thread of its own
        asyncio.run_coroutine_threadsafe(site.core.delete_agent("ana"), loop).result(5)
        return screens.grab()

    monkeypatch.setattr(site.core.screen, "grab", grab)
    assert (await site.post(BASE, hx=True)).status == 404
    assert not site.core.screen.pending
    assert site.core.audit.list(kind="screen.captured") == []


async def test_a_linked_crops_folder_is_refused(site: Site, ana: str, tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    crop_id = f"{1:020d}-{1:06d}"
    (elsewhere / f"{crop_id}.png").write_bytes(PNG)
    folder = site.core.agents.agent_dir(ana)
    try:
        (folder / "crops").symlink_to(elsewhere, target_is_directory=True)
    except OSError:
        pytest.skip("cannot make links here")
    before = elsewhere.stat().st_mode
    with pytest.raises(screen.ScreenError):
        screen.save_crop(folder, PNG)
    with pytest.raises(screen.ScreenError):
        screen.read_crop(folder, crop_id)
    assert [p.name for p in elsewhere.iterdir()] == [f"{crop_id}.png"]
    assert elsewhere.stat().st_mode == before


async def test_a_linked_crop_is_not_read(site: Site, ana: str, tmp_path: Path) -> None:
    folder = site.core.agents.agent_dir(ana)
    screen.save_crop(folder, PNG)
    (tmp_path / "other").write_bytes(b"not a crop")
    crop_id = f"{1:020d}-{1:06d}"
    try:
        (folder / "crops" / f"{crop_id}.png").symlink_to(tmp_path / "other")
    except OSError:
        pytest.skip("cannot make links here")
    with pytest.raises(screen.ScreenError):
        screen.read_crop(folder, crop_id)


async def test_pruning_takes_only_crops(site: Site, ana: str) -> None:
    folder = site.core.agents.agent_dir(ana)
    screen.save_crop(folder, PNG)
    (folder / "crops" / "0-mine.png").write_bytes(PNG)
    for _ in range(screen.KEEP):
        screen.save_crop(folder, PNG)
    assert (folder / "crops" / "0-mine.png").exists()
    assert len(list((folder / "crops").glob("*.png"))) == screen.KEEP + 1


async def test_a_crop_that_cannot_be_kept_is_said(site: Site, fake: Screen, tmp_path: Path) -> None:
    shot = await take(site)
    try:
        (site.core.agents.agent_dir("ana") / "crops").symlink_to(tmp_path)
    except OSError:
        pytest.skip("cannot make links here")
    reply = await send(site, shot)
    assert reply.status == 422 and "não é uma pasta comum" in reply.text
    assert site.core.screen.pending and site.core.queue.list("ana") == []


async def blind_then_closed(site: Site) -> None:
    """A session said it sees no images, and it is over."""
    site.devin.model_in_use = ("fast", False)
    site.core.send("ana", "oi")
    await site.core.supervisor.wait_idle("ana")
    site.devin.last.closed = True


async def test_what_an_earlier_session_saw_only_warns(site: Site, fake: Screen) -> None:
    await blind_then_closed(site)
    assert (await site.post(COUNTDOWN, hx=True)).status == 204
    reply = await site.post(BASE, hx=True)
    assert reply.status == 200 and "Na última sessão" in reply.text
    site.devin.model_in_use = ("fast", True)  # it was out of date
    shot = re.search(r'data-picture="([^"]+)"', reply.text)
    assert shot and (await send(site, shot[1])).status == 200
    await site.core.supervisor.wait_idle("ana")
    assert len(site.devin.last.images) == 1
    assert "Na última sessão" not in (await site.post(BASE, hx=True)).text


async def test_a_session_of_the_old_model_does_not_refuse_the_new_one(
    site: Site, fake: Screen
) -> None:
    site.devin.model_in_use = ("fast", False)
    site.core.send("ana", "oi")
    await site.core.supervisor.wait_idle("ana")  # the session stays open
    site.core.agents.set_model("ana", "other")
    reply = await site.post(BASE, hx=True)
    assert reply.status == 200 and "Na última sessão" not in reply.text
