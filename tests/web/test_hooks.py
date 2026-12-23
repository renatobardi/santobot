"""The webhook route: the one address that needs no session, only the routine's token."""

from __future__ import annotations

import asyncio

import pytest

from fakes.fake_provider import FakeProvider
from santobot.web import quiet
from web import CSRF, Reply, Site

HEADER = "X-SantoBot-Hook-Token"
LIMIT = 16 * 1024


async def never(provider: FakeProvider, prompt: str) -> None:
    await asyncio.Event().wait()


@pytest.fixture
async def ana(site: Site) -> None:
    site.core.create_agent("Ana")
    site.devin.script = never  # fired tasks stay pending


def hook(site: Site) -> tuple[int, str]:
    routine = site.core.routines.create(
        "ana", name="gancho", prompt="olhe", schedule_kind="webhook", schedule_expr=""
    )
    assert routine.token is not None
    return routine.id, routine.token


async def call(
    site: Site,
    routine_id: int | str,
    token: str | None,
    body: bytes = b"",
    **headers: str,
) -> Reply:
    sent = dict(headers) if token is None else {HEADER: token, **headers}
    return await site.raw("POST", f"/hooks/{routine_id}", sent, body)


def shape(reply: Reply) -> tuple[int, str, str]:
    return reply.status, reply.text, reply.headers["Content-Type"]


async def test_the_token_alone_fires_it(site: Site, ana: None) -> None:
    routine_id, token = hook(site)
    reply = await call(site, routine_id, token, "push na main ç\\xff".encode() + b"\xff")
    assert reply.status == 202
    (task,) = site.core.queue.list("ana")
    assert "push na main ç" in task.prompt and "\ufffd" in task.prompt
    soon = await call(site, routine_id, token)
    # The interval is counted in whole seconds from a clock that is not ours: one may have gone.
    assert soon.status == 429 and soon.headers["Retry-After"] in ("29", "30")
    assert "text/plain" in soon.headers["Content-Type"]
    wrong = await call(site, routine_id, "wrong")
    assert shape(wrong) == shape(await call(site, 999, "wrong")) and wrong.status == 404
    assert "Retry-After" not in wrong.headers
    past = "2000-01-01T00:00:00+00:00"
    site.core.db.execute("UPDATE routines SET last_run_at = ?", (past,))
    assert (await call(site, routine_id, token)).status == 409  # one pending at a time
    assert len(site.core.queue.list("ana")) == 1


async def test_every_refusal_looks_the_same(site: Site, ana: None) -> None:
    routine_id, token = hook(site)
    other_id, other_token = hook(site)
    off_id, off_token = hook(site)
    site.core.routines.set_enabled(off_id, False)
    timed = site.core.routines.create(
        "ana", name="t", prompt="p", schedule_kind="interval", schedule_expr="1h"
    )
    replies = [
        await call(site, routine_id, None),
        await call(site, routine_id, ""),
        await call(site, routine_id, other_token),
        await call(site, other_id, token),
        await call(site, off_id, off_token),
        await call(site, timed.id, token),
        await call(site, 999, token),
        await call(site, "abc", token),
        await call(site, "9" * 40, token),
        await call(site, routine_id, None, Cookie=site.session["Cookie"]),
    ]
    assert {shape(reply) for reply in replies} == {shape(replies[0])}
    assert replies[0].status == 404 and "text/plain" in replies[0].headers["Content-Type"]
    assert site.core.queue.list("ana") == []


async def test_a_request_from_a_web_page_is_refused(site: Site, ana: None) -> None:
    routine_id, token = hook(site)
    for origin in (site.origin, "http://evil.example", "null", ""):
        reply = await call(site, routine_id, token, Origin=origin)
        assert reply.status == 403, origin
    ours = await call(site, routine_id, token, Origin=site.origin, **{"X-CSRF-Token": CSRF})
    assert ours.status == 403
    assert site.core.queue.list("ana") == []


async def test_a_body_over_16_kib_is_refused_whatever_the_routine(site: Site, ana: None) -> None:
    routine_id, token = hook(site)
    big = b"x" * (LIMIT + 1)
    replies = [
        await call(site, routine_id, token, big),
        await call(site, routine_id, "wrong", big),
        await call(site, 999, None, big),
    ]
    assert {shape(reply) for reply in replies} == {shape(replies[0])}
    assert replies[0].status == 413
    chunked = await site.raw(
        "POST",
        f"/hooks/{routine_id}",
        {HEADER: token, "Transfer-Encoding": "chunked"},
        b"%x\r\n%b\r\n0\r\n\r\n" % (len(big), big),
    )
    assert chunked.status == 413
    assert site.core.queue.list("ana") == []
    assert (await call(site, routine_id, token, b"x" * LIMIT)).status == 202


async def test_only_that_one_address_and_method_need_no_session(site: Site, ana: None) -> None:
    routine_id, token = hook(site)
    for method, path in (
        ("GET", f"/hooks/{routine_id}"),
        ("PUT", f"/hooks/{routine_id}"),
        ("POST", "/hooks"),
        ("POST", "/hooks/"),
        ("POST", f"/hooks/{routine_id}/"),
        ("POST", f"/hooks/{routine_id}/x"),
        ("POST", "/routines"),
    ):
        reply = await site.raw(method, path, {HEADER: token})
        assert reply.status == 401, (method, path)
    foreign = await site.raw("POST", f"/hooks/{routine_id}", {HEADER: token, "Host": "evil.test"})
    assert foreign.status == 400
    assert site.core.queue.list("ana") == []


async def test_a_webhook_waits_for_the_input_to_settle(
    site: Site, ana: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    routine_id, token = hook(site)
    monkeypatch.setattr(quiet, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(site.core.computer, "last_input_at", lambda: 998.5)
    reply = await call(site, routine_id, token)
    assert (reply.status, reply.headers["Retry-After"]) == (409, "4")
    # A script gets words, not a page that tells it about the panel.
    assert "text/plain" in reply.headers["Content-Type"]
    assert shape(await call(site, 999, None)) == shape(reply)
    assert site.core.queue.list("ana") == []


async def test_the_token_is_in_no_log_line(
    site: Site, ana: None, caplog: pytest.LogCaptureFixture
) -> None:
    routine_id, token = hook(site)
    with caplog.at_level("DEBUG"):
        for _ in range(2):
            await call(site, routine_id, token, b"x")
    assert token not in caplog.text
    assert all(token not in log.read_text() for log in (site.core.home / "audit").iterdir())
