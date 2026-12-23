"""Screen capture as PNG: the primary monitor, or the whole X screen on Linux."""

from __future__ import annotations

import math
import struct
import sys
from collections.abc import Callable

from santobot.computer.backend import MISSING_EXTRA, ComputerUnavailable

Grab = Callable[[], tuple[bytes, int, int]]  # () -> (BGRA pixels, width, height)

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


def capture_png(*, max_width: int = 1280, grab: Grab | None = None) -> bytes:
    try:
        import mss  # noqa: F401  # fail here, with a helpful message, if the extra is missing
        from mss.tools import to_png
    except ImportError as error:
        raise ComputerUnavailable(MISSING_EXTRA) from error
    bgra, width, height = (grab or _grab_primary)()
    if width > max_width:
        bgra, width, height = downscale_bgra(bgra, width, height, math.ceil(width / max_width))
    rgb = bytearray(width * height * 3)
    rgb[0::3], rgb[1::3], rgb[2::3] = bgra[2::4], bgra[1::4], bgra[0::4]
    # Annotated: without the extra installed the import is untyped.
    png: bytes | None = to_png(bytes(rgb), (width, height))
    assert png is not None  # only None when writing to a file
    return png


def _screen_access_granted() -> bool:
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

    if not _screen_access_granted():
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
