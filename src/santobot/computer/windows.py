"""Windows input backend: pywinauto for input, Win32 (ctypes) for the foreground process."""

from __future__ import annotations

import ctypes
import ntpath
import sys
import time
from collections.abc import Sequence
from typing import Any

from santobot.computer.backend import (
    MISSING_EXTRA,
    SPECIAL_KEYS,
    AppInfo,
    ComputerUnavailable,
    matches_shortcut,
    validate_button,
    validate_direction,
    validate_key,
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_GA_ROOT = 2
_MOUSEEVENTF_WHEEL, _MOUSEEVENTF_HWHEEL = 0x0800, 0x1000
_WHEEL_DELTA = 120  # one notch
# Notches as (horizontal, sign): positive is up and right.
_WHEEL = {"up": (False, 1), "down": (False, -1), "left": (True, -1), "right": (True, 1)}

# Task switching, Start menu, task manager and the security screen; "cmd" (Win) is always one.
_SYSTEM_SHORTCUTS = (
    (frozenset({"alt"}), "tab"),
    (frozenset({"alt"}), "escape"),
    (frozenset({"ctrl"}), "escape"),
    (frozenset({"ctrl", "alt"}), "delete"),
)

# pywinauto ``send_keys`` syntax.
_LITERALS = {char: "{" + char + "}" for char in "{}+^%~()"}
_TEXT = str.maketrans({**_LITERALS, " ": "{SPACE}", "\n": "{ENTER}", "\t": "{TAB}"})
_NAMED = {"escape": "{ESC}", "pageup": "{PGUP}", "pagedown": "{PGDN}"}
_PREFIXES = {"ctrl": "^", "shift": "+", "alt": "%"}  # "cmd" is the Windows key, held around


def escape_send_keys(text: str) -> str:
    """Make ``send_keys`` type ``text`` literally, including spaces, tabs and newlines."""
    return text.replace("\r\n", "\n").replace("\r", "\n").translate(_TEXT)


def send_keys_sequence(key: str, modifiers: Sequence[str] = ()) -> str:
    key, names = validate_key(key, modifiers)
    if key in SPECIAL_KEYS:
        body = _NAMED.get(key, "{" + key.upper() + "}")
    else:
        # With modifiers an upper-case letter would imply shift.
        body = escape_send_keys(key.lower() if names else key)
    body = "".join(_PREFIXES[name] for name in names if name != "cmd") + body
    if "cmd" in names:
        return "{VK_LWIN down}" + body + "{VK_LWIN up}"
    return body


def _process_name(window: int | None) -> str | None:
    """Exe name of the process that owns ``window``."""
    if sys.platform != "win32" or not window:
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    kernel32 = ctypes.WinDLL("kernel32")
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
    if not process:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if not kernel32.QueryFullProcessImageNameW(process, 0, path, ctypes.byref(size)):
            return None
        return ntpath.basename(path.value)
    finally:
        kernel32.CloseHandle(process)


class WindowsNative:
    """The real system calls, one method each."""

    def __init__(self) -> None:
        try:
            # Importing pywinauto also makes the process DPI aware (physical coordinates).
            from pywinauto import keyboard, mouse
        except ImportError as error:
            raise ComputerUnavailable(MISSING_EXTRA) from error
        self._keyboard: Any = keyboard
        self._mouse: Any = mouse

    def click(self, button: str, coords: tuple[int, int]) -> None:
        self._mouse.click(button=button, coords=coords)

    def double_click(self, button: str, coords: tuple[int, int]) -> None:
        self._mouse.double_click(button=button, coords=coords)

    def move(self, coords: tuple[int, int]) -> None:
        self._mouse.move(coords=coords)

    def press(self, coords: tuple[int, int]) -> None:
        self._mouse.press(button="left", coords=coords)

    def release(self, coords: tuple[int, int]) -> None:
        self._mouse.release(button="left", coords=coords)

    def wheel(self, delta: int, *, horizontal: bool) -> None:
        if sys.platform != "win32":
            return
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        dword = wintypes.DWORD
        user32.mouse_event.argtypes = [dword, dword, dword, wintypes.LONG, ctypes.c_void_p]
        user32.mouse_event.restype = None
        flag = _MOUSEEVENTF_HWHEEL if horizontal else _MOUSEEVENTF_WHEEL
        user32.mouse_event(flag, 0, 0, delta, None)

    def send_keys(self, keys: str, *, vk_packet: bool) -> None:
        self._keyboard.send_keys(keys, pause=0.01, vk_packet=vk_packet)

    def foreground_process_name(self) -> str | None:
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        # Private instance, so the signatures set here do not affect other users of the DLL.
        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        return _process_name(user32.GetForegroundWindow())

    def window_process_name_at(self, x: int, y: int) -> str | None:
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.WindowFromPoint.argtypes = [wintypes.POINT]
        user32.WindowFromPoint.restype = wintypes.HWND
        user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        user32.GetAncestor.restype = wintypes.HWND
        window = user32.WindowFromPoint(wintypes.POINT(x, y))
        return _process_name(user32.GetAncestor(window, _GA_ROOT) if window else None)

    def screen_size(self) -> tuple[int, int]:
        if sys.platform != "win32":
            raise ComputerUnavailable(MISSING_EXTRA)
        user32 = ctypes.WinDLL("user32")
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)  # SM_CXSCREEN, SM_CYSCREEN


class WindowsBackend:
    def __init__(self, native: Any = None) -> None:
        self._native: Any = native if native is not None else WindowsNative()

    def frontmost_app(self) -> AppInfo:
        name = self._native.foreground_process_name()
        if not name:
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        return AppInfo(str(name), None)

    def accessibility_granted(self) -> bool:
        return True

    def screen_size(self) -> tuple[int, int]:
        width, height = self._native.screen_size()
        return width, height

    def window_owner_at(self, x: int, y: int) -> str | None:
        name = self._native.window_process_name_at(x, y)
        return None if name is None else str(name)

    def is_system_shortcut(self, key: str, modifiers: Sequence[str] = ()) -> bool:
        return "cmd" in modifiers or matches_shortcut(_SYSTEM_SHORTCUTS, key, modifiers)

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        validate_button(button)
        action = self._native.double_click if double else self._native.click
        action(button, (x, y))

    def move(self, x: int, y: int) -> None:
        self._native.move((x, y))

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        validate_direction(direction)
        horizontal, sign = _WHEEL[direction]
        self.move(x, y)  # the wheel turns whatever is under the pointer
        self._native.wheel(sign * amount * _WHEEL_DELTA, horizontal=horizontal)

    def drag(self, path: Sequence[tuple[int, int]], duration: float) -> None:
        self._native.press(path[0])
        reached = path[0]
        try:
            for point in path[1:]:
                time.sleep(duration / (len(path) - 1))
                self._native.move(point)
                reached = point
        finally:
            self._native.release(reached)  # never leave the button held

    def type_text(self, text: str) -> None:
        self._native.send_keys(escape_send_keys(text), vk_packet=True)

    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> None:
        # Virtual keys, not unicode packets: shortcuts are only recognised this way.
        self._native.send_keys(send_keys_sequence(key, modifiers), vk_packet=False)
