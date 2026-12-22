from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from web import Site, running_site


@pytest.fixture
async def site(tmp_path: Path) -> AsyncIterator[Site]:
    async with running_site(tmp_path / "home") as running:
        yield running
