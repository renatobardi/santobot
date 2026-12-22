from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from santobot.db import Database


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database.open(tmp_path / "santobot.db")
    yield database
    database.close()
