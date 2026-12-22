"""macOS input backend: AppKit for the frontmost app, Quartz events for input.

Every system call goes through ``PyObjCNative``, so tests inject a fake and nothing is posted.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from typing import Any

from santobot.computer.backend import (
    MISSING_EXTRA,
    SPECIAL_KEYS,
    AppInfo,
    ComputerUnavailable,
    validate_button,
    validate_key,
)

__all__ = ["SPECIAL_KEYS", "MacBackend", "PyObjCNative"]

ACCESSIBILITY_HELP = (
    "Conceda Acessibilidade ao SantoBot em Ajustes do Sistema › "  # noqa: RUF001
    "Privacidade e Segurança › Acessibilidade"  # noqa: RUF001
)

# CoreGraphics constants (checked against Quartz by the tests).
_MOUSE = {"left": (1, 2, 0), "right": (3, 4, 1)}  # down event, up event, button number
_FLAGS = {"shift": 0x20000, "ctrl": 0x40000, "alt": 0x80000, "cmd": 0x100000}
_UNICODE_CHUNK = 20  # UTF-16 units a single keyboard event reliably carries

# Virtual key codes (ANSI layout).
_KEYCODES = {
    "enter": 36, "tab": 48, "space": 49, "backspace": 51, "escape": 53, "delete": 117,
    "left": 123, "right": 124, "down": 125, "up": 126,
    "home": 115, "end": 119, "pageup": 116, "pagedown": 121,
    "f1": 122, "f2": 120, "f3": 99, "f4": 118, "f5": 96, "f6": 97,
    "f7": 98, "f8": 100, "f9": 101, "f10": 109, "f11": 103, "f12": 111,
    "a": 0, "s": 1, "d": 2, "f": 3, "h": 4, "g": 5, "z": 6, "x": 7, "c": 8, "v": 9,
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "o": 31, "u": 32,
    "i": 34, "p": 35, "l": 37, "j": 38, "k": 40, "n": 45, "m": 46,
    "1": 18, "2": 19, "3": 20, "4": 21, "5": 23, "6": 22, "7": 26, "8": 28, "9": 25, "0": 29,
    "=": 24, "-": 27, "]": 30, "[": 33, "'": 39, ";": 41, "\\": 42, ",": 43, "/": 44,
    ".": 47, "`": 50,
}  # fmt: skip


class PyObjCNative:
    """The real system calls, one method each."""

    def __init__(self) -> None:
        try:
            import AppKit
            import ApplicationServices
            import Quartz
        except ImportError as error:
            raise ComputerUnavailable(MISSING_EXTRA) from error
        self._appkit: Any = AppKit
        self._services: Any = ApplicationServices
        self._quartz: Any = Quartz

    def frontmost_application(self) -> tuple[str | None, str | None]:
        # NSWorkspace only refreshes when the run loop runs, which our server never does by
        # itself: without this a long-lived process keeps seeing a stale application.
        self._quartz.CFRunLoopRunInMode(self._quartz.kCFRunLoopDefaultMode, 0.01, False)
        app = self._appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return None, None
        return app.localizedName(), app.bundleIdentifier()

    def is_trusted(self) -> bool:
        # The variant without options: a background service must not open system dialogs.
        return bool(self._services.AXIsProcessTrusted())

    def display_size(self) -> tuple[int, int]:
        display = self._quartz.CGMainDisplayID()
        return (
            int(self._quartz.CGDisplayPixelsWide(display)),
            int(self._quartz.CGDisplayPixelsHigh(display)),
        )

    def mouse_event(self, kind: int, x: int, y: int, button: int) -> Any:
        return self._quartz.CGEventCreateMouseEvent(None, kind, (x, y), button)

    def set_click_state(self, event: Any, count: int) -> None:
        self._quartz.CGEventSetIntegerValueField(event, self._quartz.kCGMouseEventClickState, count)

    def keyboard_event(self, keycode: int, down: bool) -> Any:
        return self._quartz.CGEventCreateKeyboardEvent(None, keycode, down)

    def set_flags(self, event: Any, flags: int) -> None:
        self._quartz.CGEventSetFlags(event, flags)

    def set_unicode(self, event: Any, text: str) -> None:
        length = len(text.encode("utf-16-le")) // 2
        self._quartz.CGEventKeyboardSetUnicodeString(event, length, text)

    def post(self, event: Any) -> None:
        self._quartz.CGEventPost(self._quartz.kCGHIDEventTap, event)


def _chunks(text: str) -> Iterator[str]:
    """Split by UTF-16 length without breaking a surrogate pair."""
    chunk, units = "", 0
    for char in text:
        size = 2 if ord(char) > 0xFFFF else 1
        if units + size > _UNICODE_CHUNK:
            yield chunk
            chunk, units = "", 0
        chunk, units = chunk + char, units + size
    if chunk:
        yield chunk


class MacBackend:
    def __init__(self, native: Any = None) -> None:
        self._native: Any = native if native is not None else PyObjCNative()

    def frontmost_app(self) -> AppInfo:
        name, bundle_id = self._native.frontmost_application()
        if not (name or bundle_id):
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        return AppInfo(str(name or bundle_id), None if bundle_id is None else str(bundle_id))

    def accessibility_granted(self) -> bool:
        return bool(self._native.is_trusted())

    def screen_size(self) -> tuple[int, int]:
        width, height = self._native.display_size()
        return width, height

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        validate_button(button)
        self._require_accessibility()
        down, up, number = _MOUSE[button]
        for count in (1, 2) if double else (1,):
            for kind in (down, up):
                event = self._native.mouse_event(kind, x, y, number)
                self._native.set_click_state(event, count)
                self._native.post(event)

    def type_text(self, text: str) -> None:
        self._require_accessibility()
        # Apps expect real Return/Tab presses, not those characters inside a unicode event.
        lines = text.replace("\r\n", "\n").replace("\r", "\n")
        for line_index, line in enumerate(lines.split("\n")):
            if line_index:
                self._tap(_KEYCODES["enter"])
            for cell_index, cell in enumerate(line.split("\t")):
                if cell_index:
                    self._tap(_KEYCODES["tab"])
                for chunk in _chunks(cell):
                    self._tap(0, text=chunk)

    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> None:
        key, names = validate_key(key, modifiers)
        flags = sum(_FLAGS[name] for name in names)
        if key in SPECIAL_KEYS:
            keycode, text = _KEYCODES[key], None
        elif not names:
            keycode, text = 0, key  # independent of the keyboard layout
        elif key.lower() in _KEYCODES:
            keycode, text = _KEYCODES[key.lower()], None
        else:
            raise ValueError(f"key {key!r} cannot be combined with modifiers")
        self._require_accessibility()
        self._tap(keycode, flags=flags, text=text)

    def _require_accessibility(self) -> None:
        # Without it macOS drops the events silently.
        if not self.accessibility_granted():
            raise ComputerUnavailable(ACCESSIBILITY_HELP)

    def _tap(self, keycode: int, *, flags: int = 0, text: str | None = None) -> None:
        for down in (True, False):
            event = self._native.keyboard_event(keycode, down)
            # Always set, or the event inherits whatever modifiers are physically held.
            self._native.set_flags(event, flags)
            if text is not None:
                self._native.set_unicode(event, text)
            self._native.post(event)
