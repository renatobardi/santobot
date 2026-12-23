from __future__ import annotations

import sys

import pytest

from santobot.computer import linux, macos, windows
from santobot.computer.backend import (
    ComputerUnavailable,
    load_backend,
    validate_button,
    validate_key,
)

SPECIAL = [
    "enter",
    "tab",
    "escape",
    "backspace",
    "delete",
    "space",
    "up",
    "down",
    "left",
    "right",
    "home",
    "end",
    "pageup",
    "pagedown",
    *[f"f{n}" for n in range(1, 13)],
]


@pytest.mark.parametrize("key", [*SPECIAL, "a", "A", "7", "{", "ç", "€"])
def test_accepts_key(key: str) -> None:
    assert validate_key(key) == (key, ())


@pytest.mark.parametrize("key", ["", "ab", "f13", "f0", "Enter", "return", "\n", "\x00", "\x7f"])
def test_rejects_key(key: str) -> None:
    with pytest.raises(ValueError):
        validate_key(key)


def test_modifiers_are_deduplicated_in_order() -> None:
    assert validate_key("a", ["shift", "cmd", "shift"]) == ("a", ("shift", "cmd"))
    assert validate_key("a", ["ctrl", "alt"]) == ("a", ("ctrl", "alt"))


@pytest.mark.parametrize("modifier", ["super", "win", "Cmd", ""])
def test_rejects_modifier(modifier: str) -> None:
    with pytest.raises(ValueError):
        validate_key("a", [modifier])


def test_button() -> None:
    validate_button("left")
    validate_button("right")
    with pytest.raises(ValueError):
        validate_button("middle")


def test_unsupported_platform() -> None:
    with pytest.raises(ComputerUnavailable, match="não é suportado"):
        load_backend("freebsd14")


def test_linux_loads_x11_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(linux, "X11Native", object)
    assert isinstance(load_backend("linux"), linux.LinuxBackend)


def test_darwin_loads_mac_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(macos, "PyObjCNative", object)
    assert isinstance(load_backend("darwin"), macos.MacBackend)


def test_win32_loads_windows_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(windows, "WindowsNative", object)
    assert isinstance(load_backend("win32"), windows.WindowsBackend)


@pytest.mark.parametrize(("platform", "module"), [("darwin", "Quartz"), ("win32", "pywinauto")])
def test_missing_extra(monkeypatch: pytest.MonkeyPatch, platform: str, module: str) -> None:
    monkeypatch.setitem(sys.modules, module, None)  # makes the import raise ImportError
    with pytest.raises(ComputerUnavailable, match=r"santobot\[computer\]"):
        load_backend(platform)
