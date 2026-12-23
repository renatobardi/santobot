"""A made-up screen, so that no test ever captures the real one."""

from __future__ import annotations

import struct
import zlib

WIDTH, HEIGHT = 2560, 1440  # shown at half of it
OUTSIDE = (11, 22, 33)  # red, green, blue: what must never be kept
INSIDE = (200, 100, 50)
RECT = {"x": 100, "y": 50, "width": 300, "height": 200}  # in pixels of the picture shown


def _bgra(colour: tuple[int, int, int]) -> bytes:
    return bytes((colour[2], colour[1], colour[0], 255))


def grab() -> tuple[bytes, int, int]:
    """OUTSIDE everywhere but in RECT."""
    outside = _bgra(OUTSIDE) * WIDTH
    left, top, width, height = (RECT[key] * 2 for key in ("x", "y", "width", "height"))
    marked = bytearray(outside)
    marked[left * 4 : (left + width) * 4] = _bgra(INSIDE) * width
    rows = [bytes(marked) if top <= y < top + height else outside for y in range(HEIGHT)]
    return b"".join(rows), WIDTH, HEIGHT


def decode(png: bytes) -> tuple[int, int, set[tuple[int, ...]]]:
    """Size and colours of an RGB PNG written without filters, as ours are."""
    width, height = struct.unpack(">II", png[16:24])
    start = png.index(b"IDAT")
    length = struct.unpack(">I", png[start - 4 : start])[0]
    raw = zlib.decompress(png[start + 4 : start + 4 + length])
    stride = width * 3 + 1
    colours = set()
    for row in range(height):
        line = raw[row * stride + 1 : (row + 1) * stride]
        colours |= {tuple(line[i : i + 3]) for i in range(0, len(line), 3)}
    return width, height, colours
