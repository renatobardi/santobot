"""What the person shows an agent of their screen: only the marked crop is ever stored."""

from __future__ import annotations

import itertools
import os
import re
import time
from pathlib import Path

from santobot.paths import ensure_private_dir

KEEP = 20  # crops per agent

_ID = re.compile("[0-9]{20}-[0-9]{6}")  # what ``save_crop`` makes: never a path
_sequence = itertools.count()


class ScreenError(Exception):
    """Expected failure; the message is shown to the person."""


def save_crop(folder: Path, png: bytes) -> str:
    """Keep ``png`` in the agent's ``folder`` and return the id it is asked for by."""
    crops = ensure_private_dir(folder / "crops")
    # Fixed-width fields, so that name order is age order.
    crop_id = f"{time.time_ns():020d}-{next(_sequence):06d}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(crops / f"{crop_id}.png", flags, 0o600), "wb") as file:
        file.write(png)
    for old in sorted(crops.glob("*.png"))[:-KEEP]:
        old.unlink(missing_ok=True)
    return crop_id


def read_crop(folder: Path, crop_id: str) -> bytes:
    if _ID.fullmatch(crop_id):
        try:
            return (folder / "crops" / f"{crop_id}.png").read_bytes()
        except FileNotFoundError:
            pass
    raise ScreenError("O recorte da tela deste pedido não está mais guardado.")
