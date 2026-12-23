from __future__ import annotations

import struct
import sys
import zlib
from types import SimpleNamespace

import pytest

from santobot.computer import capture
from santobot.computer.backend import ComputerUnavailable
from santobot.computer.capture import (
    capture_png,
    downscale_bgra,
    png_size,
    screen_scale,
    to_screen,
)


def synthetic(width: int, height: int) -> bytes:
    """BGRA pixels that encode their own coordinates: R=x, G=y, B=7."""
    return b"".join(bytes((7, y, x, 255)) for y in range(height) for x in range(width))


def decode(png: bytes) -> tuple[int, int, list[list[tuple[int, int, int]]]]:
    width, height = struct.unpack(">II", png[16:24])
    length = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41 : 41 + length])
    stride = width * 3 + 1
    rows = [
        [tuple(raw[y * stride + 1 + x * 3 : y * stride + 4 + x * 3]) for x in range(width)]
        for y in range(height)
    ]
    return width, height, rows  # type: ignore[return-value]


def test_downscale_takes_every_nth_pixel() -> None:
    data, width, height = downscale_bgra(synthetic(5, 5), 5, 5, 2)
    assert (width, height) == (2, 2)
    assert data == b"".join(bytes((7, y, x, 255)) for y in (0, 2) for x in (0, 2))


def test_downscale_factor_one_is_identity() -> None:
    assert downscale_bgra(synthetic(3, 2), 3, 2, 1) == (synthetic(3, 2), 3, 2)


def test_capture_encodes_rgb_png() -> None:
    png = capture_png(grab=lambda: (synthetic(3, 2), 3, 2))
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    width, height, rows = decode(png)
    assert (width, height) == (3, 2)
    assert rows[1][2] == (2, 1, 7)  # RGB order


@pytest.mark.parametrize(
    ("real", "max_width", "expected"),
    [(8, 8, 8), (9, 8, 4), (16, 8, 8), (17, 8, 5), (30, 8, 7)],
)
def test_capture_respects_max_width(real: int, max_width: int, expected: int) -> None:
    png = capture_png(max_width=max_width, grab=lambda: (synthetic(real, 6), real, 6))
    assert png_size(png)[0] == expected


def test_scale_maps_image_coordinates_back() -> None:
    assert screen_scale(1470, 735) == 2.0
    assert to_screen(100, 50, 2.0) == (200, 100)
    assert to_screen(734, 0, screen_scale(1470, 735)) == (1468, 0)
    assert to_screen(3, 3, 1.5) == (4, 4)


def test_missing_mss(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "mss", None)
    with pytest.raises(ComputerUnavailable, match=r"santobot\[computer\]"):
        capture_png()


class FakeShot:
    bgra = synthetic(2, 1)
    width, height = 2, 1


def fake_mss(
    monkeypatch: pytest.MonkeyPatch, *, fail: bool = False, asleep: bool = False
) -> list[dict[str, object]]:
    mss = pytest.importorskip("mss")
    # Never consult the real permission of the machine running the tests.
    monkeypatch.setattr(capture, "_screen_access_granted", lambda: True)
    grabbed: list[dict[str, object]] = []

    class Screen:
        monitors = ({"n": 0},) if asleep else ({"n": 0}, {"n": 1}, {"n": 2, "is_primary": True})

        def __enter__(self) -> Screen:
            return self

        def __exit__(self, *_: object) -> None:
            pass

        def grab(self, monitor: dict[str, object]) -> FakeShot:
            if fail:
                raise mss.ScreenShotError("CGWindowListCreateImage() failed.")
            grabbed.append(monitor)
            return FakeShot()

    monkeypatch.setattr(mss, "MSS", Screen, raising=False)
    return grabbed


def test_on_linux_the_image_covers_the_whole_x_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    """X11 pointer coordinates span every monitor: a crop would put clicks elsewhere."""
    grabbed = fake_mss(monkeypatch)
    monkeypatch.setattr(sys, "platform", "linux")
    capture_png()
    assert grabbed == [{"n": 0}]


def test_grabs_the_primary_monitor(monkeypatch: pytest.MonkeyPatch) -> None:
    grabbed = fake_mss(monkeypatch)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert png_size(capture_png()) == (2, 1)
    assert grabbed == [{"n": 2, "is_primary": True}]


def test_grab_failure_explains_the_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mss(monkeypatch, fail=True)
    with pytest.raises(ComputerUnavailable, match="Gravação de Tela"):
        capture_png()


def test_no_active_display(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mss(monkeypatch, asleep=True)
    with pytest.raises(ComputerUnavailable, match="nenhum monitor ativo"):
        capture_png()


def test_without_screen_recording_permission_nothing_is_grabbed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    grabbed = fake_mss(monkeypatch)
    monkeypatch.setattr(capture, "_screen_access_granted", lambda: False)
    with pytest.raises(ComputerUnavailable, match="Gravação de Tela"):
        capture_png()
    assert grabbed == []


@pytest.mark.parametrize("granted", [True, False])
def test_macos_permission_is_only_queried(monkeypatch: pytest.MonkeyPatch, granted: bool) -> None:
    # The fake has no "request" function: asking for access would raise AttributeError.
    quartz = SimpleNamespace(CGPreflightScreenCaptureAccess=lambda: granted)
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(sys, "platform", "darwin")
    assert capture._screen_access_granted() is granted
