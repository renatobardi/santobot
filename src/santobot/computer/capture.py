"""Screen capture as PNG: the primary monitor, or the whole X screen on Linux."""

from __future__ import annotations

import itertools
import math
import re
import struct
import sys
from collections.abc import Callable, Sequence

from santobot.computer.backend import MISSING_EXTRA, ComputerUnavailable

Bounds = tuple[int, int, int, int]  # left, top, width, height
Grab = Callable[[], tuple[bytes, int, int]]  # () -> (BGRA pixels, width, height)
View = Callable[[bytes, int, int], tuple[bytes, int, int]]  # what of a grab goes on

_CAPTURE_FAILED = (
    "Não foi possível capturar a tela. No macOS, conceda Gravação de Tela ao SantoBot em "
    "Ajustes do Sistema › Privacidade e Segurança › Gravação de Tela"  # noqa: RUF001
)


def downscale_bgra(bgra: bytes, width: int, height: int, factor: int) -> tuple[bytes, int, int]:
    """Keep every ``factor``-th pixel of every ``factor``-th row."""
    new_width, new_height = width // factor, height // factor
    pixels = memoryview(bgra).cast("I")  # one item per 4-byte pixel
    rows = (
        pixels[y * width : y * width + new_width * factor : factor].tobytes()
        for y in range(0, new_height * factor, factor)
    )
    return b"".join(rows), new_width, new_height


def png_size(png: bytes) -> tuple[int, int]:
    width, height = struct.unpack(">II", png[16:24])  # IHDR
    return width, height


def screen_scale(real_width: int, image_width: int) -> float:
    return real_width / image_width


def to_screen(x: int, y: int, scale: float) -> tuple[int, int]:
    """Map screenshot coordinates to screen coordinates."""
    return round(x * scale), round(y * scale)


class WindowView:
    """Cuts a screen grab down to the windows of one application.

    ``layers`` lists what is on the screen front to back: bounds in the coordinates of clicks,
    and whether it is that application's. The picture is the rectangle around its windows, black
    wherever one of them is not what is seen.
    """

    def __init__(
        self,
        layers: Sequence[tuple[Bounds, bool]],
        *,
        screen_width: int,
        grab_size: tuple[int, int] | None = None,
    ) -> None:
        """``grab_size``: what the grab must measure, where it is not scaled."""
        self._layers = layers
        self._screen_width = screen_width
        self._grab_size = grab_size
        self.origin = (0.0, 0.0)  # of the picture, on the screen
        self._scale = 1.0  # points per pixel of the grab
        self._width = 0

    def points_per_pixel(self, image_width: int) -> float:
        """For an image of the cut picture, which may have been downscaled to ``image_width``."""
        return self._scale * self._width / image_width

    def __call__(self, bgra: bytes, width: int, height: int) -> tuple[bytes, int, int]:
        if self._grab_size not in (None, (width, height)):
            raise ComputerUnavailable("O tamanho da tela não confere com a captura; tente de novo.")
        self._scale = screen_scale(self._screen_width, width)
        boxes = [self._box(bounds, own, width, height) for bounds, own in self._layers]
        mine = [box for box in boxes if box[4] and box[0] < box[2] and box[1] < box[3]]
        left, top = (min((b[i] for b in mine), default=0) for i in (0, 1))
        right, bottom = (max((b[i] for b in mine), default=0) for i in (2, 3))
        new_width, new_height = right - left, bottom - top
        picture = bytearray(new_width * new_height * 4)  # black until a window shows through
        seen = False
        # Between two horizontal edges every row is cut the same way.
        edges = sorted({min(max(y, top), bottom) for box in boxes for y in (box[1], box[3])})
        for first, last in itertools.pairwise(edges):
            row = bytearray(new_width)
            for x0, y0, x1, y1, own in reversed(boxes):  # back to front
                start, end = max(x0, left) - left, min(x1, right) - left
                if y0 <= first and last <= y1 and start < end:
                    row[start:end] = bytes([own]) * (end - start)
            for run in re.finditer(rb"\x01+", row):
                seen = True
                for y in range(first, last):
                    source = (y * width + left + run.start()) * 4
                    target = ((y - top) * new_width + run.start()) * 4
                    size = len(run[0]) * 4
                    picture[target : target + size] = bgra[source : source + size]
        if not seen:
            raise ComputerUnavailable("Nenhuma janela do app está visível na tela.")
        self.origin = (left * self._scale, top * self._scale)
        self._width = new_width
        return bytes(picture), new_width, new_height

    def _box(
        self, bounds: Bounds, own: bool, width: int, height: int
    ) -> tuple[int, int, int, int, bool]:
        """(x0, y0, x1, y1, own) in pixels of the grab. In doubt, a pixel is hidden."""
        left, top, across, down = (value / self._scale for value in bounds)
        low, high = (math.ceil, math.floor) if own else (math.floor, math.ceil)
        return (
            min(max(low(left), 0), width),
            min(max(low(top), 0), height),
            min(max(high(left + across), 0), width),
            min(max(high(top + down), 0), height),
            own,
        )


def capture_png(
    *, max_width: int = 1280, grab: Grab | None = None, view: View | None = None
) -> bytes:
    try:
        import mss  # noqa: F401  # fail here, with a helpful message, if the extra is missing
        from mss.tools import to_png
    except ImportError as error:
        raise ComputerUnavailable(MISSING_EXTRA) from error
    bgra, width, height = (grab or _grab_primary)()
    if view is not None:
        bgra, width, height = view(bgra, width, height)
    if width > max_width:
        bgra, width, height = downscale_bgra(bgra, width, height, math.ceil(width / max_width))
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    # Annotated: without the extra installed the import is untyped.
    png: bytes | None = to_png(bytes(rgb), (width, height))
    assert png is not None  # only None when writing to a file
    return png


def screen_access_granted() -> bool:
    """Without it macOS silently returns the wallpaper only. Querying does not prompt."""
    if sys.platform != "darwin":
        return True
    try:
        import Quartz
    except ImportError as error:
        raise ComputerUnavailable(MISSING_EXTRA) from error
    return bool(Quartz.CGPreflightScreenCaptureAccess())


def _grab_primary() -> tuple[bytes, int, int]:
    import mss

    if not screen_access_granted():
        raise ComputerUnavailable(_CAPTURE_FAILED)
    factory = getattr(mss, "MSS", None) or mss.mss  # "mss.mss" is deprecated since 10.2
    try:
        with factory() as screen:
            monitors = screen.monitors[1:]  # [0] is all monitors together
            if not monitors:
                raise ComputerUnavailable(
                    "Não há nenhum monitor ativo (tela desligada ou bloqueada)."
                )
            primary = next((m for m in monitors if m.get("is_primary")), monitors[0])
            if sys.platform == "linux":
                # X11 pointer coordinates span all monitors, so the image has to as well.
                primary = screen.monitors[0]
            shot = screen.grab(primary)
            return bytes(shot.bgra), shot.width, shot.height
    except mss.ScreenShotError as error:
        raise ComputerUnavailable(_CAPTURE_FAILED) from error
