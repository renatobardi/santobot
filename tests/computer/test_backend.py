from __future__ import annotations

import sys
from collections.abc import Callable
from typing import Any

import pytest

from santobot.computer import backend, linux, macos, windows
from santobot.computer.backend import (
    ComputerUnavailable,
    launch_environment,
    load_backend,
    perform_drag,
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


# --- a drag, step by step ------------------------------------------------------------------------

PATH = [(1, 1), (2, 2), (3, 3)]


class Pointer:
    def __init__(self, *, bad: tuple[tuple[int, int], ...] = (), broken: str = "") -> None:
        self.log: list[tuple[str, tuple[int, int]]] = []
        self.bad: set[tuple[int, int]] = set(bad)
        self.broken = broken

    def check(self, point: tuple[int, int]) -> None:
        if point in self.bad:
            raise LookupError(point)

    def event(self, name: str) -> Callable[[tuple[int, int]], None]:
        def post(point: tuple[int, int]) -> None:
            if self.broken == name:
                raise RuntimeError(name)
            self.log.append((name, point))

        return post

    def drag(self, duration: float = 0.0) -> None:
        perform_drag(
            PATH,
            duration,
            check=self.check,
            press=self.event("press"),
            move=self.event("move"),
            release=self.event("release"),
        )


def test_drag_presses_moves_and_releases() -> None:
    pointer = Pointer()
    pointer.drag()
    assert pointer.log == [
        ("press", (1, 1)),
        ("move", (2, 2)),
        ("move", (3, 3)),
        ("release", (3, 3)),
    ]


def test_drag_releases_at_the_last_good_point_when_a_step_is_refused() -> None:
    pointer = Pointer(bad=((3, 3),))
    with pytest.raises(LookupError):
        pointer.drag()
    assert pointer.log == [("press", (1, 1)), ("move", (2, 2)), ("release", (2, 2))]


def test_drag_checks_the_drop_right_before_releasing() -> None:
    pointer = Pointer()
    move = pointer.event("move")

    def move_then_cover(point: tuple[int, int]) -> None:
        move(point)
        if point == (3, 3):  # a window appears over where the drop would be
            pointer.bad.add(point)

    with pytest.raises(LookupError):
        perform_drag(
            PATH,
            0.0,
            check=pointer.check,
            press=pointer.event("press"),
            move=move_then_cover,
            release=pointer.event("release"),
        )
    assert pointer.log[-2:] == [("move", (2, 2)), ("release", (2, 2))]


def test_drag_that_may_not_start_sends_nothing() -> None:
    pointer = Pointer(bad=((1, 1),))
    with pytest.raises(LookupError):
        pointer.drag()
    assert pointer.log == []


def test_drag_releases_even_if_the_press_fails() -> None:
    pointer = Pointer(broken="press")
    with pytest.raises(RuntimeError):
        pointer.drag()
    assert pointer.log == [("release", (1, 1))]


def test_drag_releases_when_a_move_fails() -> None:
    pointer = Pointer(broken="move")
    with pytest.raises(RuntimeError):
        pointer.drag()
    assert pointer.log == [("press", (1, 1)), ("release", (1, 1))]


def test_drag_takes_the_time_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(backend.time, "sleep", slept.append)
    Pointer().drag(0.5)
    assert slept == [0.25, 0.25]


# --- what a launched application inherits ---------------------------------------------------------

SECRETS = {
    "SANTOBOT_HOME": "/x",
    "SANTOBOT_BRIDGE_TOKEN": "t",
    "OPENAI_API_KEY": "k",
    "GITHUB_TOKEN": "g",
    "AWS_SECRET_ACCESS_KEY": "s",
    "SSH_AUTH_SOCK": "/s",
    "PYTHONPATH": "/p",
    "LD_PRELOAD": "/l",
}


@pytest.mark.parametrize("module", [macos, windows, linux])
def test_only_listed_variables_reach_a_launched_app(module: Any) -> None:
    env = {**SECRETS, "PATH": "/usr/bin", "HOME": "/home/a", "USERPROFILE": "C:/a"}
    passed = launch_environment(env, module.LAUNCH_ENVIRONMENT)
    assert passed and not set(passed) & set(SECRETS)
    assert not any(name.startswith("SANTOBOT") for name in module.LAUNCH_ENVIRONMENT)


def test_locale_variables_pass_and_names_ignore_case() -> None:
    env = {"LC_ALL": "pt_BR", "Path": "x", "lc_like": "y", "Lang": "z"}
    assert launch_environment(env, ("PATH", "LC_*")) == {
        "LC_ALL": "pt_BR",
        "Path": "x",
        "lc_like": "y",
    }


def test_drag_does_not_press_unless_the_first_step_may_be_taken() -> None:
    pointer = Pointer(bad=((2, 2),))
    with pytest.raises(LookupError):
        pointer.drag()
    assert pointer.log == []


@pytest.mark.parametrize("bad", [(), ((3, 3),)])
def test_a_release_that_fails_is_retried(
    bad: tuple[tuple[int, int], ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)
    pointer = Pointer(bad=bad)
    release, failures = pointer.event("release"), [RuntimeError("busy"), RuntimeError("busy")]

    def flaky(point: tuple[int, int]) -> None:
        if failures:
            raise failures.pop()
        release(point)

    def drag() -> None:
        perform_drag(
            PATH,
            0.0,
            check=pointer.check,
            press=pointer.event("press"),
            move=pointer.event("move"),
            release=flaky,
        )

    if bad:
        with pytest.raises(LookupError):
            drag()
    else:
        drag()
    assert pointer.log[-1][0] == "release" and not failures


@pytest.mark.parametrize("bad", [(), ((3, 3),)])
def test_a_button_that_may_be_stuck_is_said_out_loud(
    bad: tuple[tuple[int, int], ...], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(backend.time, "sleep", lambda seconds: None)
    pointer = Pointer(bad=bad, broken="release")
    with pytest.raises(ComputerUnavailable, match="pode ter ficado pressionado"):
        pointer.drag()
