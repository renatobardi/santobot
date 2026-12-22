"""MacBackend against a fake native layer: nothing is ever posted to the system."""

from __future__ import annotations

from typing import Any

import pytest

from santobot.computer import macos
from santobot.computer.backend import AppInfo, ComputerUnavailable

SHIFT, CTRL, ALT, CMD = 0x20000, 0x40000, 0x80000, 0x100000


class FakeNative:
    def __init__(self, *, trusted: bool = True) -> None:
        self.trusted = trusted
        self.posted: list[dict[str, Any]] = []
        self.app: tuple[str | None, str | None] = ("TextEdit", "com.apple.TextEdit")

    def frontmost_application(self) -> tuple[str | None, str | None]:
        return self.app

    def is_trusted(self) -> bool:
        return self.trusted

    def display_size(self) -> tuple[int, int]:
        return (1470, 956)

    def mouse_event(self, kind: int, x: int, y: int, button: int) -> dict[str, Any]:
        return {"mouse": kind, "at": (x, y), "button": button}

    def set_click_state(self, event: dict[str, Any], count: int) -> None:
        event["clicks"] = count

    def keyboard_event(self, keycode: int, down: bool) -> dict[str, Any]:
        return {"key": keycode, "down": down}

    def set_flags(self, event: dict[str, Any], flags: int) -> None:
        event["flags"] = flags

    def set_unicode(self, event: dict[str, Any], text: str) -> None:
        event["text"] = text

    def post(self, event: dict[str, Any]) -> None:
        self.posted.append(event)


def make(**kwargs: Any) -> tuple[macos.MacBackend, FakeNative]:
    native = FakeNative(**kwargs)
    return macos.MacBackend(native), native


def test_reads() -> None:
    backend, native = make()
    assert backend.frontmost_app() == AppInfo("TextEdit", "com.apple.TextEdit")
    assert backend.screen_size() == (1470, 956)
    assert backend.accessibility_granted() is True
    native.app = ("tool", None)
    assert backend.frontmost_app() == AppInfo("tool", None)


def test_no_frontmost_app() -> None:
    backend, native = make()
    native.app = (None, None)
    with pytest.raises(ComputerUnavailable):
        backend.frontmost_app()


def mouse(kind: int, button: int, clicks: int) -> dict[str, Any]:
    return {"mouse": kind, "at": (10, 20), "button": button, "clicks": clicks}


def test_left_click() -> None:
    backend, native = make()
    backend.click(10, 20)
    assert native.posted == [mouse(1, 0, 1), mouse(2, 0, 1)]


def test_right_click() -> None:
    backend, native = make()
    backend.click(10, 20, button="right")
    assert native.posted == [mouse(3, 1, 1), mouse(4, 1, 1)]


def test_double_click_raises_click_state() -> None:
    backend, native = make()
    backend.click(10, 20, double=True)
    assert native.posted == [mouse(1, 0, 1), mouse(2, 0, 1), mouse(1, 0, 2), mouse(2, 0, 2)]


def pair(keycode: int, flags: int = 0, text: str | None = None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for down in (True, False):
        event: dict[str, Any] = {"key": keycode, "down": down, "flags": flags}
        if text is not None:
            event["text"] = text
        events.append(event)
    return events


def test_type_unicode() -> None:
    backend, native = make()
    backend.type_text("olá {+}")
    assert native.posted == pair(0, text="olá {+}")


def test_type_in_chunks_of_20_utf16_units_without_splitting_pairs() -> None:
    backend, native = make()
    text = "a" * 19 + "😀" + "b" * 21
    backend.type_text(text)
    chunks = [e["text"] for e in native.posted if e["down"]]
    assert chunks == ["a" * 19, "😀" + "b" * 18, "bbb"]
    assert len(native.posted) == 6


def test_type_newline_and_tab_are_real_key_presses() -> None:
    backend, native = make()
    backend.type_text("a\r\nb\tc")
    assert native.posted == [
        *pair(0, text="a"),
        *pair(36),
        *pair(0, text="b"),
        *pair(48),
        *pair(0, text="c"),
    ]


@pytest.mark.parametrize(
    ("key", "code"),
    [
        ("enter", 36),
        ("escape", 53),
        ("backspace", 51),
        ("delete", 117),
        ("left", 123),
        ("f12", 111),
    ],
)
def test_press_special_key(key: str, code: int) -> None:
    backend, native = make()
    backend.press_key(key)
    assert native.posted == pair(code)


def test_every_special_key_has_a_keycode() -> None:
    backend, native = make()
    for key in macos.SPECIAL_KEYS:
        backend.press_key(key)
    assert len(native.posted) == 2 * len(macos.SPECIAL_KEYS)


def test_press_with_modifiers_sets_flags() -> None:
    backend, native = make()
    backend.press_key("c", ["cmd"])
    backend.press_key("A", ["ctrl", "alt", "shift"])
    assert native.posted == pair(8, CMD) + pair(0, CTRL | ALT | SHIFT)


def test_press_plain_character_uses_unicode() -> None:
    backend, native = make()
    backend.press_key("ç")
    assert native.posted == pair(0, text="ç")


def test_unmapped_character_with_modifier() -> None:
    backend, native = make()
    with pytest.raises(ValueError):
        backend.press_key("ç", ["cmd"])
    assert native.posted == []


def test_invalid_input_posts_nothing() -> None:
    backend, native = make()
    with pytest.raises(ValueError):
        backend.press_key("nope")
    with pytest.raises(ValueError):
        backend.click(1, 1, button="middle")
    assert native.posted == []


def test_without_accessibility_nothing_is_posted() -> None:
    backend, native = make(trusted=False)
    for action in (
        lambda: backend.click(1, 1),
        lambda: backend.type_text("x"),
        lambda: backend.press_key("enter"),
    ):
        with pytest.raises(ComputerUnavailable, match="Conceda Acessibilidade ao SantoBot"):
            action()
    assert native.posted == []


def test_constants_match_quartz() -> None:
    quartz = pytest.importorskip("Quartz")
    assert (quartz.kCGEventLeftMouseDown, quartz.kCGEventLeftMouseUp) == (1, 2)
    assert (quartz.kCGEventRightMouseDown, quartz.kCGEventRightMouseUp) == (3, 4)
    assert (quartz.kCGMouseButtonLeft, quartz.kCGMouseButtonRight) == (0, 1)
    assert quartz.kCGEventFlagMaskShift == SHIFT
    assert quartz.kCGEventFlagMaskControl == CTRL
    assert quartz.kCGEventFlagMaskAlternate == ALT
    assert quartz.kCGEventFlagMaskCommand == CMD


def test_real_native_builds_events_without_posting() -> None:
    """Creating a CGEvent object has no effect on the system until it is posted."""
    quartz = pytest.importorskip("Quartz")
    native = macos.PyObjCNative()
    event = native.keyboard_event(0, True)
    native.set_unicode(event, "a😀")
    native.set_flags(event, CMD)
    length, text = quartz.CGEventKeyboardGetUnicodeString(event, 10, None, None)
    assert (length, text) == (3, "a😀")
    assert quartz.CGEventGetFlags(event) & CMD
    click = native.mouse_event(1, 5, 6, 0)
    native.set_click_state(click, 2)
    assert quartz.CGEventGetIntegerValueField(click, quartz.kCGMouseEventClickState) == 2
    assert tuple(quartz.CGEventGetLocation(click)) == (5.0, 6.0)
