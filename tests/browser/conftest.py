"""Fixtures of the tests that drive the installed browser."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest

from browser import web as site
from browser.test_batch import App
from fakes.fake_provider import FakeDevin
from santobot.browser.channels import detect_channel
from santobot.browser.driver import BrowserSession, url_host
from santobot.core import build_core


@pytest.fixture
def web() -> Iterator[site.Web]:
    yield from site.serve()


def _channel() -> str:
    channel = detect_channel()
    if channel is None:
        pytest.skip("no Chrome or Edge installed")
    return channel


@pytest.fixture
async def real(tmp_path: Path) -> AsyncIterator[BrowserSession]:
    session = BrowserSession(
        tmp_path / "profile",
        channel=_channel(),
        headless=True,  # never open a visible window
        is_allowed=lambda url: url_host(url) == "127.0.0.1",
    )
    yield session
    await session.close()


@pytest.fixture
async def whole(tmp_path: Path) -> AsyncIterator[App]:
    """The whole app, with a headless browser and no Devin: gate, approvals and audit are real."""
    _channel()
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
