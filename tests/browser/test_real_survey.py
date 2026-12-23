"""A page whose frames change while it is being surveyed; opt in with SANTOBOT_BROWSER_TESTS=1."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from browser.web import REAL, Web
from santobot.browser.channels import detect_channel
from santobot.browser.driver import BrowserError, BrowserSession, url_host
from santobot.browser.refs import WAITS

pytestmark = REAL

_GONE = "Protocol error (Page.createIsolatedWorld): No frame for given id found"


@pytest.fixture
async def framed(web: Web, tmp_path: Path) -> AsyncIterator[BrowserSession]:
    """A page with a frame of another site, both approved."""
    channel = detect_channel()
    if channel is None:
        pytest.skip("no Chrome or Edge installed")
    web.pages["/"] = "<title>Host</title><p>words</p><iframe src='{other}/inner'></iframe>"
    web.pages["/inner"] = "<input type=password id=pw aria-label=Secret>"
    session = BrowserSession(
        tmp_path / "profile",
        channel=channel,
        headless=True,
        is_allowed=lambda url: url_host(url) in ("127.0.0.1", "localhost"),
    )
    await session.goto(web.ok())
    yield session
    await session.close()


def _fails(session: BrowserSession, monkeypatch: pytest.MonkeyPatch, times: int) -> list[int]:
    """The next ``times`` uses of a frame find it gone."""
    assert session._selected is not None
    refs = session._selected.refs
    real = refs._evaluate_in
    failed: list[int] = []

    async def evaluate(*args: Any) -> Any:
        if len(failed) < times:
            failed.append(1)
            raise RuntimeError(_GONE)
        return await real(*args)

    monkeypatch.setattr(refs, "_evaluate_in", evaluate)
    return failed


async def test_a_frame_gone_while_surveyed_is_looked_up_again(
    framed: BrowserSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    failed = _fails(framed, monkeypatch, 3)
    page = await framed.screenshot()
    assert failed and page.png and "words" not in page.text


async def test_a_page_that_cannot_be_examined_counts_as_sealed(
    framed: BrowserSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    _fails(framed, monkeypatch, 10_000)
    assert framed._selected is not None
    framed._selected.refs.resurvey_s = 1
    with pytest.raises(BrowserError) as refused:
        await framed.screenshot()
    assert str(refused.value) == WAITS


async def test_a_frame_that_changed_process_during_the_survey_is_not_passed_over(
    framed: BrowserSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert framed._selected is not None
    refs = framed._selected.refs
    inner = next(f for f in framed._page.frames if "/inner" in f.url)
    await inner.fill("#pw", "hunter2")
    real = refs._every_frame
    listed: list[int] = []

    async def every(context: Any, page: Any, cdp: Any, sessions: list[Any]) -> Any:
        frames = await real(context, page, cdp, sessions)
        if not listed:  # as listed while the frame was between its two processes
            frames = dict([next(iter(frames.items()))])
        listed.append(1)
        return frames

    monkeypatch.setattr(refs, "_every_frame", every)
    assert await framed._survey()  # one look, which must not call the page clean
