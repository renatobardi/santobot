"""What the person shows an agent of their screen: only the marked crop is ever stored."""

from __future__ import annotations

import asyncio
import functools
import itertools
import os
import re
import secrets
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from santobot.computer.backend import ComputerUnavailable
from santobot.computer.capture import Grab, capture_png, png_size
from santobot.paths import ensure_private_dir
from santobot.tools import MAX_IMAGE_BYTES

KEEP = 20  # crops per agent

_ID = re.compile("[0-9]{20}-[0-9]{6}")  # what ``save_crop`` makes: never a path
_sequence = itertools.count()


TTL_S = 120.0  # how long the whole picture waits, in memory, to be marked
MIN_SIDE = 8  # of a marked area, in pixels of the picture shown
_CROP_WIDTH = 2000  # wider crops are scaled down


class ScreenError(Exception):
    """Expected failure; the message is shown to the person."""


class CaptureGone(ScreenError):
    """No such capture, or not any more."""


def save_crop(folder: Path, png: bytes) -> str:
    """Keep ``png`` in the agent's ``folder`` and return the id it is asked for by."""
    crops = ensure_private_dir(_crops(folder))  # checked first: it changes modes
    # Fixed-width fields, so that name order is age order.
    crop_id = f"{time.time_ns():020d}-{next(_sequence):06d}"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(crops / f"{crop_id}.png", flags, 0o600), "wb") as file:
        file.write(png)
    ours = [path for path in crops.glob("*.png") if _ID.fullmatch(path.stem)]
    for old in sorted(ours)[:-KEEP]:
        old.unlink(missing_ok=True)
    return crop_id


def _crops(folder: Path) -> Path:
    """Where the crops of ``folder`` go: never through a link, which an agent could have left."""
    crops = folder / "crops"
    # Resolved, so that a junction of Windows is caught as well.
    if crops.is_symlink() or crops.resolve() != folder.resolve() / "crops":
        raise ScreenError("A pasta dos recortes deste agente não é uma pasta comum.")
    return crops


def delete_crops(folder: Path) -> None:
    """For an agent that is going away. Its folder stays, as the workspace may be in it."""
    shutil.rmtree(folder / "crops", ignore_errors=True)  # absent, or a link: left alone


def read_crop(folder: Path, crop_id: str) -> bytes:
    if _ID.fullmatch(crop_id):
        path = _crops(folder) / f"{crop_id}.png"
        if not path.is_symlink() and path.is_file():
            return path.read_bytes()
    raise ScreenError("O recorte da tela deste pedido não está mais guardado.")


@dataclass(frozen=True)
class Capture:
    """The whole screen. It only ever lives in memory."""

    id: str
    agent_id: str
    shown: bytes  # PNG, scaled down: what the person marks on
    pixels: bytes  # BGRA, as grabbed: what is cut
    width: int


class ScreenAsks:
    """The one capture waiting to be marked: used once, replaced, cancelled or expired."""

    def __init__(self) -> None:
        self.grab: Grab | None = None  # instead of the primary screen
        self._capture: Capture | None = None
        self._expiry: asyncio.TimerHandle | None = None

    @property
    def pending(self) -> bool:
        return self._capture is not None

    async def capture(self, agent_id: str) -> Capture:
        grabbed: list[tuple[bytes, int]] = []

        def keep(bgra: bytes, width: int, height: int) -> tuple[bytes, int, int]:
            grabbed.append((bgra, width))
            return bgra, width, height

        try:
            shown = await asyncio.to_thread(
                functools.partial(capture_png, grab=self.grab, view=keep)
            )
        except ComputerUnavailable as exc:
            raise ScreenError(str(exc)) from exc
        ((pixels, width),) = grabbed
        self.drop()
        self._capture = Capture(secrets.token_urlsafe(16), agent_id, shown, pixels, width)
        self._expiry = asyncio.get_running_loop().call_later(TTL_S, self.drop)
        return self._capture

    def get(self, agent_id: str, capture_id: str) -> Capture:
        found = self._capture
        if found is None or (found.agent_id, found.id) != (agent_id, capture_id):
            raise CaptureGone("Esta captura não está mais disponível. Capture a tela de novo.")
        return found

    def crop(
        self, agent_id: str, capture_id: str, *, x: int, y: int, width: int, height: int
    ) -> bytes:
        """The PNG of a rectangle marked on the picture shown."""
        capture = self.get(agent_id, capture_id)
        shown_width, shown_height = png_size(capture.shown)
        if not (
            MIN_SIDE <= width <= shown_width - x
            and MIN_SIDE <= height <= shown_height - y
            and x >= 0
            and y >= 0
        ):
            raise ScreenError(
                f"Marque uma área dentro da imagem, de pelo menos {MIN_SIDE} por {MIN_SIDE} pixels."
            )
        factor = capture.width // shown_width
        left, top, across, down = (value * factor for value in (x, y, width, height))
        rows = (
            capture.pixels[start : start + across * 4]
            for start in range(
                (top * capture.width + left) * 4,
                ((top + down) * capture.width + left) * 4,
                capture.width * 4,
            )
        )
        pixels = b"".join(rows)
        png = capture_png(grab=lambda: (pixels, across, down), max_width=_CROP_WIDTH)
        if len(png) > MAX_IMAGE_BYTES:
            raise ScreenError("A área marcada é grande demais para enviar: marque uma menor.")
        return png

    def forget_agent(self, agent_id: str) -> None:
        if self._capture is not None and self._capture.agent_id == agent_id:
            self.drop()

    def drop(self, capture_id: str | None = None) -> None:
        """Forget the capture; with ``capture_id``, only if it is still that one."""
        if capture_id is not None and (self._capture is None or self._capture.id != capture_id):
            return
        self._capture = None
        if self._expiry is not None:
            self._expiry.cancel()
            self._expiry = None
