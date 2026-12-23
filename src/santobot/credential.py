"""Where a running ``serve`` tells the CLI how to reach it: one private file in the data folder.

The token in it opens ``/api/v1/`` and nothing else, and dies with the server that made it.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_URL = re.compile(r"http://127\.0\.0\.1:([0-9]{1,5})")  # the token is never sent elsewhere


@dataclass(frozen=True)
class Credential:
    port: int
    token: str = field(repr=False)


def _file(home: Path) -> Path:
    return home / "cli.json"


def proof(token: str, nonce: str) -> str:
    """What only a server that holds the token can answer to ``nonce``."""
    return hmac.new(token.encode(), nonce.encode(), hashlib.sha256).hexdigest()


def write(home: Path, *, url: str, token: str) -> None:
    path = _file(home)
    path.unlink(missing_ok=True)  # a new file: neither old permissions nor a link survive
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as out:
        json.dump({"url": url, "token": token}, out)


def read(home: Path) -> Credential:
    """``FileNotFoundError`` when there is none; ``OSError``/``ValueError`` when unusable."""
    data = json.loads(_file(home).read_text(encoding="utf-8"))
    url, token = (data.get("url"), data.get("token")) if isinstance(data, dict) else (None, None)
    found = _URL.fullmatch(url) if isinstance(url, str) else None
    if found is None or not isinstance(token, str) or not token:
        raise ValueError("not a credential file")
    return Credential(int(found[1]), token)


def remove(home: Path, token: str) -> None:
    """Delete it if it is still ours: a later ``serve`` may have written its own."""
    with contextlib.suppress(OSError, ValueError):
        if read(home).token == token:
            _file(home).unlink()
