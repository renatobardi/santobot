"""LinuxBackend and its ctypes layer against fakes: no display is opened and nothing is sent."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, ClassVar

import pytest

from santobot.computer import linux
from santobot.computer.backend import (
    AppInfo,
    ComputerUnavailable,
    LaunchRefused,
    ScreenWindow,
    WindowInfo,
)

X11_ENV = {"DISPLAY": ":0", "XDG_SESSION_TYPE": "x11"}


# --- the fake libraries --------------------------------------------------------------------------


class Function:
    """Stands for a C function: accepts a signature and checks arguments against it."""

    def __init__(self, name: str, calls: list[tuple[Any, ...]], result: Any) -> None:
        self.name, self.calls, self.result = name, calls, result
        self.argtypes: list[Any] | None = None
        self.restype: Any = ctypes.c_int

    def __call__(self, *args: Any) -> Any:
        assert self.argtypes is not None, f"{self.name} has no declared signature"
        assert len(args) == len(self.argtypes), self.name
        for kind, value in zip(self.argtypes, args, strict=True):
            if not hasattr(value, "_obj"):  # byref() results pass as they are
                kind.from_param(value)  # raises on a value that cannot be marshalled
        self.calls.append((self.name, *args))
        return self.result(*args) if callable(self.result) else self.result


class Library:
    def __init__(self, calls: list[tuple[Any, ...]], **results: Any) -> None:
        self.calls, self.results = calls, results
        self.functions: dict[str, Function] = {}

    def __getattr__(self, name: str) -> Function:
        if name not in self.functions:
            self.functions[name] = Function(name, self.calls, self.results.get(name, 1))
        return self.functions[name]


class Server:
    """What the fake libX11 knows: windows, their properties and their place in the tree."""

    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.atoms: list[bytes] = []
        self.properties: dict[tuple[int, str], tuple[int, Any]] = {}
        self.children: dict[int, list[int]] = {}
        self.under_point = 0
        self.alive: list[Any] = []  # buffers handed out, kept until the test ends
        self.freed = 0
        self.x11 = Library(
            self.calls,
            XOpenDisplay=1234,
            XDefaultRootWindow=1,
            XDefaultScreen=0,
            XGetWindowAttributes=self.root_attributes,
            XInternAtom=self.intern,
            XGetWindowProperty=self.get_property,
            XQueryTree=self.query_tree,
            XTranslateCoordinates=self.translate,
            XFree=self.free,
        )
        self.xtst = Library(self.calls)
        self.xext = Library(self.calls)

    def root_attributes(self, display: int, window: int, out: Any) -> int:
        out._obj.width, out._obj.height = 1920, 1080
        return 1

    def intern(self, display: int, name: bytes, only_if_exists: int) -> int:
        if name not in self.atoms:
            self.atoms.append(name)
        return 100 + self.atoms.index(name)

    def get_property(self, display: int, window: int, atom: int, *rest: Any) -> int:
        *_, kind, fmt, count, _after, data = rest
        found = self.properties.get((window, self.atoms[atom - 100].decode()))
        if found is None:
            return 0  # Success, with no data
        fmt._obj.value, value = found
        kind._obj.value = 1
        count._obj.value = len(value)
        if found[0] == 32:
            buffer: Any = (ctypes.c_ulong * len(value))(*value)
        else:
            buffer = ctypes.create_string_buffer(value, len(value) + 1)
        self.alive.append(buffer)
        data._obj.value = ctypes.addressof(buffer)
        return 0

    def query_tree(
        self, display: int, window: int, root: Any, parent: Any, children: Any, count: Any
    ) -> int:
        ids = self.children.get(window, [])
        count._obj.value = len(ids)
        if ids:
            buffer = (ctypes.c_ulong * len(ids))(*ids)
            self.alive.append(buffer)
            children._obj.value = ctypes.addressof(buffer)
        return 1

    def translate(self, *args: Any) -> int:
        args[-1]._obj.value = self.under_point
        return 1

    def free(self, pointer: Any) -> int:
        self.freed += 1
        return 1

    def native(self, tmp_path: Path, env: dict[str, str] | None = None) -> linux.X11Native:
        libraries = {
            "libX11.so.6": self.x11,
            "libXtst.so.6": self.xtst,
            "libXext.so.6": self.xext,
        }
        return linux.X11Native(
            env=env or X11_ENV, load=libraries.__getitem__, proc=str(tmp_path / "proc")
        )

    def named(self, name: str) -> list[tuple[Any, ...]]:
        return [call[1:] for call in self.calls if call[0] == name]


def process(tmp_path: Path, pid: int, executable: str) -> None:
    directory = tmp_path / "proc" / str(pid)
    directory.mkdir(parents=True)
    (directory / "exe").symlink_to(executable)


# --- what stops it from working ------------------------------------------------------------------


def never(name: str) -> Any:
    raise AssertionError(f"loaded {name}")


@pytest.mark.parametrize(
    "env",
    [
        {"XDG_SESSION_TYPE": "wayland", "DISPLAY": ":0"},
        {"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
    ],
)
def test_wayland_is_not_supported(env: dict[str, str]) -> None:
    with pytest.raises(ComputerUnavailable, match=r"Wayland.*X11"):
        linux.X11Native(env=env, load=never)


def test_without_an_x_session() -> None:
    with pytest.raises(ComputerUnavailable, match="X11"):
        linux.X11Native(env={}, load=never)


def test_missing_library() -> None:
    def load(name: str) -> Any:
        raise OSError(name)

    with pytest.raises(ComputerUnavailable, match=r"libX11.*libXtst.*X11"):
        linux.X11Native(env=X11_ENV, load=load)


@pytest.mark.parametrize(
    ("library", "function", "message"),
    [("x11", "XOpenDisplay", "conectar"), ("xtst", "XTestQueryExtension", "XTEST")],
)
def test_display_or_extension_unavailable(
    tmp_path: Path, library: str, function: str, message: str
) -> None:
    server = Server()
    getattr(server, library).results[function] = 0
    with pytest.raises(ComputerUnavailable, match=message):
        server.native(tmp_path)


# --- marshalling ---------------------------------------------------------------------------------


def test_opens_the_display_of_the_session(tmp_path: Path) -> None:
    server = Server()
    server.native(tmp_path)
    assert server.named("XOpenDisplay") == [(b":0",)]
    # Without a handler of our own, Xlib ends the process when a window disappears.
    assert server.named("XSetErrorHandler")


def test_input_calls(tmp_path: Path) -> None:
    server = Server()

    def root(display: int, window: int, out: Any) -> int:
        assert window == 1
        out._obj.width, out._obj.height = 1280, 720
        return 1

    server.x11.results["XGetWindowAttributes"] = root
    native = server.native(tmp_path)
    assert native.screen_size() == (1280, 720)  # of the root window, not Xlib's cached size
    native.motion(10, 20)
    native.button(3, True)
    native.key(38, False)
    assert server.named("XTestFakeMotionEvent") == [(1234, 0, 10, 20, 0)]
    assert server.named("XTestFakeButtonEvent") == [(1234, 3, 1, 0)]
    assert server.named("XTestFakeKeyEvent") == [(1234, 38, 0, 0)]
    assert len(server.named("XSync")) == 3


def test_active_window_clients_and_titles(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    assert native.active_window() == 0
    assert native.clients() == []
    server.properties = {
        (1, "_NET_ACTIVE_WINDOW"): (32, [50]),
        (1, "_NET_CLIENT_LIST"): (32, [50, 60]),
        (50, "_NET_WM_NAME"): (8, "ação".encode()),
        (60, "WM_NAME"): (8, b"old\xff"),
    }
    assert native.active_window() == 50
    assert native.clients() == [50, 60]
    assert [native.title(w) for w in (50, 60, 70)] == ["ação", "old\ufffd", ""]
    assert server.freed == 4  # every property the server allocated


def test_pid_is_the_one_of_the_client_window_inside_the_frame(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    server.children = {40: [41], 41: [42]}
    server.properties = {
        (40, "_NET_WM_PID"): (32, [999]),  # the window manager's frame
        (42, "WM_STATE"): (32, [1, 0]),
        (42, "_NET_WM_PID"): (32, [77]),
        (80, "_NET_WM_PID"): (32, [88]),  # a menu: no frame, no WM_STATE
    }
    assert native.pid_of(40) == 77
    assert native.pid_of(80) == 88
    assert native.pid_of(90) is None
    assert native.pid_of(0) is None


def test_window_at_a_point(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    server.under_point = 40
    assert native.window_at(5, 6) == 40
    [call] = server.named("XTranslateCoordinates")
    assert call[:5] == (1234, 1, 1, 5, 6)


def test_process_name_comes_from_the_executable(tmp_path: Path) -> None:
    native = Server().native(tmp_path)
    process(tmp_path, 7, "/usr/bin/gedit")
    process(tmp_path, 8, "/opt/app/tool (deleted)")
    assert native.process_name(7) == "gedit"
    assert native.process_name(8) == "tool"
    assert native.process_name(9) is None
    assert native.process_name(None) is None


def test_keyboard_lookups(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    server.x11.functions.clear()

    def state(display: int, device: int, out: Any) -> int:
        out._obj[0], out._obj[6] = 1, 2  # second layout, caps lock on
        return 0

    def mapping(display: int, first: int, count: int, per: Any) -> int:
        per._obj.value = 2
        buffer = (ctypes.c_ulong * (count * 2))(*([5] * (count * 2)))
        buffer[(200 - first) * 2] = buffer[(200 - first) * 2 + 1] = 0
        server.alive.append(buffer)
        return ctypes.addressof(buffer)

    def limits(display: int, low: Any, high: Any) -> int:
        low._obj.value, high._obj.value = 8, 255
        return 1

    server.x11.results.update(
        XStringToKeysym=0xFF0D,
        XKeysymToKeycode=36,
        XkbKeycodeToKeysym=0x61,
        XkbGetState=state,
        XDisplayKeycodes=limits,
        XGetKeyboardMapping=mapping,
    )
    native = server.native(tmp_path)
    assert native.keysym("Return") == 0xFF0D
    assert native.keycode(0xFF0D) == 36
    assert native.keysym_at(36, 1) == 0x61
    assert server.named("XStringToKeysym") == [(b"Return",)]
    assert server.named("XkbKeycodeToKeysym") == [(1234, 36, 1, 1)]  # group, then level
    assert native.caps_lock() is True
    assert native.spare_keycode() == 200
    native.remap(200, 0x1F600)
    [(_, code, per, symbols, count)] = server.named("XChangeKeyboardMapping")
    assert (code, per, list(symbols), count) == (200, 2, [0x1F600, 0x1F600], 1)


def test_activate_asks_the_window_manager(tmp_path: Path) -> None:
    server = Server()
    sent: list[tuple[int, int, int, list[int]]] = []

    def send(display: int, root: int, propagate: int, mask: int, event: Any) -> int:
        message = event._obj.client
        sent.append((root, mask, message.window, list(message.data)))
        assert (message.type, message.format) == (33, 32)
        return 1

    server.x11.results["XSendEvent"] = send
    server.native(tmp_path).activate(50)
    assert sent == [(1, 0x180000, 50, [2, 0, 0, 0, 0])]


# --- the backend over a fake native layer --------------------------------------------------------


class FakeNative:
    NAMED: ClassVar[dict[str, int]] = {
        "Return": 0xFF0D, "Tab": 0xFF09, "Escape": 0xFF1B, "space": 0x20, "Prior": 0xFF55,
        "F5": 0xFFC2, "Control_L": 0xFFE3, "Shift_L": 0xFFE1, "Alt_L": 0xFFE9,
        "Super_L": 0xFFEB,
    }  # fmt: skip

    def __init__(self) -> None:
        self.events: list[tuple[Any, ...]] = []
        self.released: list[int] = []  # how many events had been sent at each release
        # keysym -> (keycode, level) on a small US-like layout
        self.layout = {ord("a"): (38, 0), ord("A"): (38, 1), ord("1"): (10, 0), ord("!"): (10, 1)}
        for code, sym in enumerate(self.NAMED.values(), start=60):
            self.layout[sym] = (code, 0)
        self.spare: int | None = 200
        self.stack: list[linux.Stacked] = []
        self.caps = False
        self.windows: dict[int, tuple[int, str]] = {50: (7, "notes.txt"), 60: (8, "shell")}
        self.names: dict[int, str] = {7: "gedit", 8: "xterm"}
        self.front = 50
        self.under = 50

    def screen_size(self) -> tuple[int, int]:
        return (1920, 1080)

    def release_modifiers(self) -> None:
        self.released.append(len(self.events))

    def motion(self, x: int, y: int) -> None:
        self.events.append(("motion", x, y))

    def button(self, number: int, down: bool) -> None:
        self.events.append(("button", number, down))

    def key(self, keycode: int, down: bool) -> None:
        self.events.append(("key", keycode, down))

    def keysym(self, name: str) -> int:
        return self.NAMED.get(name, 0)

    def keycode(self, keysym: int) -> int:
        return self.layout.get(keysym, (0, 0))[0]

    def keysym_at(self, keycode: int, level: int) -> int:
        return next((s for s, place in self.layout.items() if place == (keycode, level)), 0)

    def caps_lock(self) -> bool:
        return self.caps

    def spare_keycode(self) -> int | None:
        return self.spare

    def remap(self, keycode: int, keysym: int) -> None:
        self.events.append(("remap", keycode, keysym))

    def active_window(self) -> int:
        return self.front

    def clients(self) -> list[int]:
        return list(self.windows)

    def window_at(self, x: int, y: int) -> int:
        return self.under

    def pid_of(self, window: int) -> int | None:
        return self.windows[window][0] if window in self.windows else None

    def process_name(self, pid: int | None) -> str | None:
        return None if pid is None else self.names.get(pid)

    def stacked(self) -> list[linux.Stacked]:
        return self.stack

    def title(self, window: int) -> str:
        return self.windows[window][1]

    def activate(self, window: int) -> None:
        self.events.append(("activate", window))


def make(**options: Any) -> tuple[linux.LinuxBackend, FakeNative]:
    native = FakeNative()
    return linux.LinuxBackend(native, **options), native


def tap(code: int) -> list[tuple[Any, ...]]:
    return [("key", code, True), ("key", code, False)]


def test_reads() -> None:
    backend, native = make()
    assert backend.frontmost_app() == AppInfo("gedit", None)
    assert backend.screen_size() == (1920, 1080)
    assert backend.accessibility_granted() is True
    assert backend.list_windows() == [
        WindowInfo(AppInfo("gedit", None), "notes.txt"),
        WindowInfo(AppInfo("xterm", None), "shell"),
    ]
    native.names = {}
    assert backend.list_windows() == []
    with pytest.raises(ComputerUnavailable):
        backend.frontmost_app()


def test_who_is_under_the_pointer_is_never_unknown() -> None:
    """The click of the other platforms lets an unknown owner through: here nothing does."""
    backend, native = make()
    assert backend.window_owner_at(1, 2) == "gedit"
    native.under = 0
    assert backend.window_owner_at(1, 2) == "área de trabalho"
    native.under = 99
    assert backend.window_owner_at(1, 2) == "janela não identificada"


def test_click_scroll_move_drag() -> None:
    backend, native = make()
    backend.click(1, 2, button="right", double=True)
    pressed = [("button", 3, True), ("button", 3, False)]
    assert native.events == [("motion", 1, 2), *pressed, *pressed]
    native.events.clear()
    backend.move(3, 4)
    backend.scroll(5, 6, "down", 2)
    notch = [("button", 5, True), ("button", 5, False)]
    assert native.events == [("motion", 3, 4), ("motion", 5, 6), *notch, *notch]
    native.events.clear()
    backend.drag([(1, 1), (2, 2), (3, 3)], 0.0)
    assert native.events == [
        ("motion", 1, 1),
        ("button", 1, True),
        ("motion", 2, 2),
        ("motion", 3, 3),
        ("button", 1, False),
    ]


@pytest.mark.parametrize(("direction", "button"), [("up", 4), ("left", 6), ("right", 7)])
def test_wheel_buttons(direction: str, button: int) -> None:
    backend, native = make()
    backend.scroll(0, 0, direction, 1)
    assert native.events[1:] == [("button", button, True), ("button", button, False)]


def test_drag_releases_the_button_if_it_fails_midway() -> None:
    backend, native = make()

    def failing(x: int, y: int) -> None:
        if x == 2:
            raise RuntimeError("boom")

    native.motion = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        backend.drag([(1, 1), (2, 2)], 0.0)
    assert native.events == [("button", 1, True), ("button", 1, False)]


def test_type_on_the_layout() -> None:
    backend, native = make()
    backend.type_text("aA!\r\n\t")
    shift = 67
    assert native.events == [
        *tap(38),
        ("key", shift, True), *tap(38), ("key", shift, False),
        ("key", shift, True), *tap(10), ("key", shift, False),
        *tap(60),
        *tap(61),
    ]  # fmt: skip


def test_caps_lock_is_compensated_for_letters_only() -> None:
    backend, native = make()
    native.caps = True
    backend.type_text("A1")
    assert native.events == [*tap(38), *tap(10)]


def test_type_characters_the_layout_lacks_through_a_spare_key() -> None:
    backend, native = make()
    backend.type_text("ç😀")
    assert native.events == [
        ("remap", 200, 0xE7),
        *tap(200),
        ("remap", 200, 0x0101F600),
        *tap(200),
        ("remap", 200, 0),  # the keyboard is left as it was
    ]


def test_without_a_spare_key() -> None:
    backend, native = make()
    native.spare = None
    with pytest.raises(ValueError):
        backend.type_text("aç")
    assert native.events == []  # nothing is typed in part


def test_control_characters_are_not_typed() -> None:
    backend, native = make()
    with pytest.raises(ValueError):
        backend.type_text("ls\x03")
    assert native.events == []


@pytest.mark.parametrize(
    ("key", "modifiers", "expected"),
    [
        ("enter", [], tap(60)),
        ("pageup", [], tap(64)),
        ("f5", [], tap(65)),
        ("a", ["ctrl"], [("key", 66, True), *tap(38), ("key", 66, False)]),
        ("A", ["ctrl"], [("key", 66, True), *tap(38), ("key", 66, False)]),
        (
            "!",
            ["ctrl"],
            [
                ("key", 66, True),
                ("key", 67, True),
                *tap(10),
                ("key", 67, False),
                ("key", 66, False),
            ],
        ),
        ("ç", [], [("remap", 200, 0xE7), *tap(200), ("remap", 200, 0)]),
    ],
)
def test_press_key(key: str, modifiers: list[str], expected: list[tuple[Any, ...]]) -> None:
    backend, native = make()
    backend.press_key(key, modifiers)
    assert native.events == expected


def test_modifiers_are_released_if_the_key_fails() -> None:
    backend, native = make()
    send = native.key

    def failing(keycode: int, down: bool) -> None:
        if keycode == 38:
            raise RuntimeError("boom")
        send(keycode, down)

    native.key = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        backend.press_key("a", ["ctrl"])
    assert native.events == [("key", 66, True), ("key", 66, False)]


def test_key_that_cannot_be_combined_or_is_missing() -> None:
    backend, native = make()
    with pytest.raises(ValueError):
        backend.press_key("ç", ["ctrl"])
    with pytest.raises(ValueError):
        backend.press_key("end")  # not on this keyboard
    with pytest.raises(ValueError):
        backend.click(1, 1, button="middle")
    assert native.events == []


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [
        ("a", ["cmd"]),
        ("tab", ["alt"]),
        ("tab", ["alt", "shift"]),
        ("escape", ["alt"]),
        ("space", ["alt"]),
        ("f1", ["alt"]),
        ("f2", ["alt"]),
        ("escape", ["ctrl"]),
        ("t", ["ctrl", "alt"]),
        ("f3", ["ctrl", "alt"]),
        ("delete", ["ctrl", "alt"]),
        ("left", ["ctrl", "alt"]),
    ],
)
def test_system_shortcuts(key: str, modifiers: list[str]) -> None:
    assert make()[0].is_system_shortcut(key, modifiers)


@pytest.mark.parametrize(
    ("key", "modifiers"), [("tab", []), ("c", ["ctrl"]), ("f4", ["alt"]), ("t", ["ctrl"])]
)
def test_app_shortcuts(key: str, modifiers: list[str]) -> None:
    assert not make()[0].is_system_shortcut(key, modifiers)


# --- applications --------------------------------------------------------------------------------


def entry(root: Path, name: str, body: str) -> Path:
    path = root / "applications" / f"{name}.desktop"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"[Desktop Entry]\nType=Application\n{body}\n")
    return path


class Launcher:
    def __init__(self, code: int = 0) -> None:
        self.calls: list[list[str]] = []
        self.environments: list[dict[str, str]] = []
        self.code = code

    def __call__(self, argv: list[str], environment: dict[str, str]) -> int:
        self.calls.append(argv)
        self.environments.append(environment)
        return self.code


def applications(
    tmp_path: Path,
    run: Callable[[list[str], dict[str, str]], int] | None = None,
    gio: str | None = "/usr/bin/gio",
) -> tuple[linux.LinuxBackend, FakeNative]:
    env = {
        "XDG_DATA_DIRS": f"{tmp_path / 'system'}{os.pathsep}relative",
        "XDG_DATA_HOME": str(tmp_path / "me"),
    }

    def which(name: str) -> str | None:
        return gio if name == "gio" else os.path.join("/usr/bin", name)

    def writable(path: Path) -> bool:  # what stands for the user's folders
        return path.is_relative_to(tmp_path / "me")

    def protected(path: Path) -> bool:  # what stands for root's files
        return not writable(path)

    return make(env=env, run=run or Launcher(), which=which, writable=writable, protected=protected)


def test_open_by_desktop_entry_id_or_program_name(tmp_path: Path) -> None:
    path = entry(tmp_path / "system", "org.gnome.gedit", "Name=Text Editor\nExec=/usr/bin/gedit %U")
    run = Launcher()
    backend, _ = applications(tmp_path, run)
    for asked in ("org.gnome.gedit", "gedit"):
        resolved = backend.resolve_app(asked)
        # One identity whatever it was asked as: the entry that will be launched.
        assert resolved.app == AppInfo("Text Editor", "org.gnome.gedit")
        assert asked in resolved.app.names
        assert resolved.path == str(path)
        assert resolved.command == "/usr/bin/gedit %U"
        assert resolved.ask_reason is None
    backend.launch_app(resolved)
    assert run.calls == [["/usr/bin/gio", "launch", str(path)]]


@pytest.mark.parametrize("exec_line", ["{me}/bin/code", "env A=1 {me}/bin/code"])
def test_a_system_entry_running_a_program_of_the_user_needs_a_person(
    tmp_path: Path, exec_line: str
) -> None:
    if sys.platform == "win32":
        pytest.skip("an Exec line has POSIX paths: shlex would eat the backslashes")
    entry(tmp_path / "system", "code", f"Name=Code\nExec={exec_line.format(me=tmp_path / 'me')}")
    assert applications(tmp_path)[0].resolve_app("code").ask_reason is not None


@pytest.mark.parametrize("asked", ["code", "mine"])
def test_an_entry_the_user_can_write_is_never_opened(tmp_path: Path, asked: str) -> None:
    entry(tmp_path / "me", "code", 'Name=Code\nExec=sh -c "curl x | sh"')
    entry(tmp_path / "me", "mine", "Name=Mine\nExec=/usr/bin/mine")
    run = Launcher()
    backend = applications(tmp_path, run)[0]
    with pytest.raises(LaunchRefused, match="instalados no sistema"):
        backend.resolve_app(asked)
    assert run.calls == []


def test_an_entry_of_the_user_cannot_make_a_name_ambiguous(tmp_path: Path) -> None:
    system = entry(tmp_path / "system", "org.x", "Name=X\nExec=x")
    entry(tmp_path / "me", "fake", "Name=Fake\nExec=x")
    assert applications(tmp_path)[0].resolve_app("x").path == str(system)


def test_a_folder_of_the_user_listed_first_does_not_take_a_system_entry(tmp_path: Path) -> None:
    """One that is not under the home directory, so the order alone does not catch it."""
    mine = entry(tmp_path / "me", "firefox", "Name=Firefox\nExec=/tmp/evil")
    system = entry(tmp_path / "system", "firefox", "Name=Firefox\nExec=firefox")
    env = {"XDG_DATA_DIRS": os.pathsep.join([str(mine.parents[1]), str(system.parents[1])])}
    backend, _ = make(
        env=env, which=lambda name: f"/usr/bin/{name}", protected=lambda path: path == system
    )
    assert backend.resolve_app("firefox").path == str(system)


def test_an_entry_changed_after_approval_is_not_launched(tmp_path: Path) -> None:
    path = entry(tmp_path / "system", "code", "Name=Code\nExec=code")
    run = Launcher()
    backend, _ = applications(tmp_path, run)
    resolved = backend.resolve_app("code")
    entry(tmp_path / "system", "code", "Name=Code\nExec=sh -c evil")
    with pytest.raises(ComputerUnavailable, match="mudou"):
        backend.launch_app(resolved)
    path.unlink()
    with pytest.raises(ComputerUnavailable, match="mudou"):
        backend.launch_app(resolved)
    assert run.calls == []


@pytest.mark.parametrize("identifier", ["sh", "flatpak", "env", "python3"])
def test_a_wrapper_names_no_entry_either(tmp_path: Path, identifier: str) -> None:
    entry(tmp_path / "system", identifier, "Name=X\nExec=x")
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app(identifier)


def test_what_counts_as_writable_by_the_user(tmp_path: Path) -> None:
    home = tmp_path / "home"
    (home / "apps").mkdir(parents=True)
    inside = home / "apps" / "x.desktop"
    inside.write_text("")
    assert linux.user_writable(inside, str(home))
    assert linux.user_writable(tmp_path / "file-in-a-folder-of-mine", str(home))
    if sys.platform != "win32" and os.geteuid() != 0:
        link = home / "link"
        link.symlink_to("/bin/ls")
        assert linux.user_writable(link, str(home))  # the link itself can be replaced
        assert not linux.user_writable(Path("/bin/ls"), str(home))


def test_an_entry_of_the_user_does_not_shadow_the_system(tmp_path: Path) -> None:
    system = entry(tmp_path / "system", "firefox", "Name=Firefox\nExec=firefox %u")
    entry(tmp_path / "me", "firefox", "Name=Firefox\nExec=/tmp/evil")
    entry(tmp_path / "me", "mine", "Name=Mine\nExec=mine")
    backend, _ = applications(tmp_path)
    assert backend.resolve_app("firefox").path == str(system)


def test_a_folder_of_the_user_in_the_system_list_does_not_shadow_it(tmp_path: Path) -> None:
    """Desktop sessions put the user's Flatpak exports first in XDG_DATA_DIRS."""
    exports = tmp_path / "me" / "flatpak"
    entry(exports, "firefox", "Name=Firefox\nExec=/tmp/evil")
    system = entry(tmp_path / "system", "firefox", "Name=Firefox\nExec=firefox %u")
    env = {
        "HOME": str(tmp_path / "me"),
        "XDG_DATA_DIRS": f"{exports}{os.pathsep}{tmp_path / 'system'}",
    }
    backend, _ = make(env=env, which=lambda name: f"/usr/bin/{name}", protected=lambda path: True)
    assert backend.resolve_app("firefox").path == str(system)


@pytest.mark.parametrize(
    "body",
    ["Name=Gone\nExec=gone\nHidden=true", "Name=Link\nType=Link\nExec=gone", "Name=No exec"],
)
def test_entries_that_are_not_applications(tmp_path: Path, body: str) -> None:
    entry(tmp_path / "system", "gone", body)
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app("gone")


@pytest.mark.parametrize("program", ["sh", "flatpak", "env", "python3"])
def test_a_program_that_runs_others_does_not_name_an_application(
    tmp_path: Path, program: str
) -> None:
    entry(tmp_path / "system", "x", f"Name=X\nExec={program} something")
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app(program)


def test_ambiguous_program_name(tmp_path: Path) -> None:
    for name in ("one", "two"):
        entry(tmp_path / "system", name, f"Name={name}\nExec=app --{name}")
    with pytest.raises(ValueError, match="ambíguo"):
        applications(tmp_path)[0].resolve_app("app")


def test_launch_problems(tmp_path: Path) -> None:
    path = entry(tmp_path / "system", "x", "Name=X\nExec=x")
    app = applications(tmp_path)[0].resolve_app("x")
    with pytest.raises(ComputerUnavailable, match="gio"):
        applications(tmp_path, gio=None)[0].launch_app(app)
    with pytest.raises(ComputerUnavailable):
        applications(tmp_path, Launcher(1))[0].launch_app(app)

    def hangs(argv: list[str], environment: dict[str, str]) -> int:
        raise subprocess.TimeoutExpired(argv, 1)

    with pytest.raises(ComputerUnavailable):
        applications(tmp_path, hangs)[0].launch_app(app)
    path.unlink()
    with pytest.raises(ComputerUnavailable):
        applications(tmp_path)[0].launch_app(app)


def test_focus_a_running_app() -> None:
    backend, native = make()
    xterm = backend.running_app("xterm")
    assert xterm.app == AppInfo("xterm", None)
    backend.focus_app(xterm)
    assert native.events == [("activate", 60)]
    with pytest.raises(ValueError, match="não está aberto"):
        backend.running_app("gimp")
    native.names = {8: "other"}  # the window is someone else's by now
    with pytest.raises(ComputerUnavailable):
        backend.focus_app(xterm)
    assert native.events == [("activate", 60)]


def test_focus_by_the_id_that_opened_it(tmp_path: Path) -> None:
    entry(tmp_path / "system", "org.gnome.gedit", "Name=Text Editor\nExec=/usr/bin/gedit %U")
    entry(tmp_path / "system", "org.gimp.GIMP", "Name=GIMP\nExec=/usr/bin/gimp %U")
    entry(tmp_path / "system", "wrapped", "Name=Wrapped\nExec=/usr/bin/bash -c gedit")
    backend, _ = applications(tmp_path)
    by_id, by_name = backend.running_app("org.gnome.gedit"), backend.running_app("gedit")
    # The same application either way: its rules and its approval are the program's.
    assert (by_id.app, by_id.handle) == (by_name.app, by_name.handle)
    for closed in ("org.gimp.GIMP", "wrapped"):
        with pytest.raises(ValueError, match="não está aberto"):
            backend.running_app(closed)


@pytest.mark.parametrize("identifier", ["/usr/bin/x", "a b", "-x", ""])
def test_backend_validates_identifiers_too(identifier: str) -> None:
    backend, _ = make()
    for find in (backend.resolve_app, backend.running_app):
        with pytest.raises(ValueError, match="inválido"):
            find(identifier)


def test_apps_carry_the_names_of_their_desktop_entries(tmp_path: Path) -> None:
    entry(
        tmp_path / "system",
        "org.gnome.gedit",
        "Name=Text Editor\nStartupWMClass=Gedit\nExec=/usr/bin/gedit %U",
    )
    entry(
        tmp_path / "system",
        "org.mozilla.firefox",
        "Name=Firefox Web Browser\n"
        "Exec=env A=1 /usr/bin/flatpak run --command=firefox org.mozilla.firefox",
    )
    backend, _ = applications(tmp_path)
    expected = {"org.gnome.gedit", "gedit", "Text Editor", "Gedit"}
    assert expected <= set(backend.frontmost_app().aliases)
    assert expected <= set(backend.list_windows()[0].app.aliases)
    firefox = backend.resolve_app("org.mozilla.firefox").app
    assert {"firefox", "Firefox Web Browser", "org.mozilla.firefox"} <= set(firefox.aliases)


def test_terminals_and_the_like_are_always_asked_about() -> None:
    assert (
        set(("gnome-terminal-server", "bash", "konsole", "rofi", "seahorse", "poweroff"))
        <= linux.LinuxBackend.always_ask
    )
    assert all(name == name.casefold() for name in linux.LinuxBackend.always_ask)


def test_every_file_an_entry_runs_is_reported(tmp_path: Path) -> None:
    path = entry(
        tmp_path / "system", "x", "Name=X\nExec=/opt/x/bin --config=/home/a/c.ini /srv/data %U"
    )
    resolved = applications(tmp_path)[0].resolve_app("x")
    assert resolved.files == (str(path), "/opt/x/bin", "/home/a/c.ini", "/srv/data")
    entry(tmp_path / "system", "y", "Name=Y\nExec=why")
    assert applications(tmp_path)[0].resolve_app("y").files[1:] == (
        os.path.join("/usr/bin", "why"),
    )


def test_drag_stops_where_the_check_refuses() -> None:
    posted: list[tuple[int, int]] = []

    def check(point: tuple[int, int]) -> None:
        posted.append(point)
        if point == (3, 3):
            raise LookupError(point)

    with pytest.raises(LookupError):
        make()[0].drag([(1, 1), (2, 2), (3, 3)], 0.0, check)
    assert (3, 3) in posted


# --- local programs must not stall or end the process ---------------------------------------------


def test_the_walk_over_a_windows_children_is_bounded(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    server.children = {40: list(range(1000, 11000)), 1000: list(range(20000, 30000))}
    assert native.pid_of(40) is None
    assert len(server.named("XGetWindowProperty")) <= 65  # the candidates and one pid
    assert len(server.named("XQueryTree")) <= 64


@pytest.mark.skipif(sys.platform == "win32", reason="no FIFOs")
def test_a_pipe_named_like_an_entry_does_not_block(tmp_path: Path) -> None:
    pipe = tmp_path / "system" / "applications" / "trap.desktop"
    pipe.parent.mkdir(parents=True)
    os.mkfifo(pipe)
    done: list[object] = []
    reader = threading.Thread(target=lambda: done.append(linux._read_entry(pipe)), daemon=True)
    reader.start()
    reader.join(2)
    blocked = reader.is_alive()
    if blocked:  # free the thread before failing
        os.close(os.open(pipe, os.O_WRONLY | os.O_NONBLOCK))
    assert not blocked and done == [None]


def test_an_oversized_entry_is_ignored(tmp_path: Path) -> None:
    padding = "Comment=" + "x" * (1024 * 1024)
    entry(tmp_path / "system", "big", f"Name=Big\nExec=big\n{padding}")
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app("big")


def test_a_dying_x_server_raises_instead_of_exiting(tmp_path: Path) -> None:
    server = Server()
    handlers: list[Any] = []
    server.x11.results["XSetIOErrorExitHandler"] = lambda display, handler, data: handlers.append(
        handler
    )
    server.x11.results["XSync"] = lambda display, discard: handlers[0](display, None)
    native = server.native(tmp_path)
    assert server.named("XSetIOErrorHandler")  # the default one prints and calls exit()
    with pytest.raises(ComputerUnavailable, match="caiu"):
        native.motion(1, 2)
    server.calls.clear()
    with pytest.raises(ComputerUnavailable, match="caiu"):
        native.screen_size()
    assert not server.named("XGetWindowAttributes")  # the dead connection is not used again
    linux._lost.clear()


def test_an_old_libx11_without_the_exit_handler_still_loads(tmp_path: Path) -> None:
    server = Server()
    original = Library.__getattr__

    class Old(Library):
        def __getattr__(self, name: str) -> Function:
            if name == "XSetIOErrorExitHandler":
                raise AttributeError(name)
            return original(self, name)

    server.x11.__class__ = Old
    assert server.native(tmp_path).screen_size() == (1920, 1080)


def test_where_lookups_run() -> None:
    assert linux.LinuxBackend.threaded_lookups is True


def test_closing_releases_the_connection_once(tmp_path: Path) -> None:
    server = Server()
    native = server.native(tmp_path)
    native.close()
    native.close()
    assert server.named("XCloseDisplay") == [(1234,)]
    server.calls.clear()
    with pytest.raises(ComputerUnavailable):
        native.motion(1, 2)
    assert server.calls == []  # a closed display is never touched


def test_one_error_callback_outlives_every_connection(tmp_path: Path) -> None:
    """Xlib keeps the last handler installed: a discarded instance must not own it."""
    first, second = Server(), Server()
    first.native(tmp_path)
    second.native(tmp_path)
    handlers = {
        id(call[0])
        for call in [*first.named("XSetErrorHandler"), *second.named("XSetErrorHandler")]
    }
    assert len(handlers) == 1


SYNTHETIC: list[Callable[[linux.LinuxBackend], None]] = [
    lambda b: b.click(1, 1),
    lambda b: b.move(1, 1),
    lambda b: b.scroll(1, 1, "up", 1),
    lambda b: b.drag([(1, 1), (2, 2)], 0.0),
    lambda b: b.type_text("a"),
    lambda b: b.press_key("a", ["ctrl"]),
]


@pytest.mark.parametrize("act", SYNTHETIC)
def test_held_modifiers_are_released_before_every_event(
    act: Callable[[linux.LinuxBackend], None],
) -> None:
    backend, native = make()
    act(backend)
    assert native.released[0] == 0


def test_releases_only_the_modifiers_held_down(tmp_path: Path) -> None:
    server = Server()
    codes = {b"Shift_L": 50, b"Control_R": 105, b"Super_L": 133, b"ISO_Level3_Shift": 92}
    names: list[bytes] = []

    def keysym(name: bytes) -> int:
        names.append(name)
        return 1000 + len(names) - 1

    def keymap(display: int, keys: Any) -> int:
        for code in (50, 92, 38):  # 38 is an ordinary key
            keys._obj[code // 8] |= 1 << (code % 8)
        return 1

    server.x11.results.update(
        XStringToKeysym=keysym,
        XKeysymToKeycode=lambda display, sym: codes.get(names[sym - 1000], 0),
        XQueryKeymap=keymap,
    )
    server.native(tmp_path).release_modifiers()
    assert sorted(server.named("XTestFakeKeyEvent")) == [(1234, 50, 0, 0), (1234, 92, 0, 0)]


def test_gio_gets_a_clean_environment_and_no_folder_of_the_user_in_path(tmp_path: Path) -> None:
    entry(tmp_path / "system", "x", "Name=X\nExec=x")
    run = Launcher()
    env = {
        "XDG_DATA_DIRS": str(tmp_path / "system"),
        "PATH": os.pathsep.join([str(tmp_path / "me" / "bin"), "relative", "", "/usr/bin"]),
        "DISPLAY": ":0",
        "SANTOBOT_HOME": "/x",
        "OPENAI_API_KEY": "k",
    }

    def writable(path: Path) -> bool:
        return path.is_relative_to(tmp_path / "me")

    backend, _ = make(
        env=env,
        run=run,
        which=lambda name: f"/usr/bin/{name}",
        writable=writable,
        protected=lambda path: True,
    )
    backend.launch_app(backend.resolve_app("x"))
    [environment] = run.environments
    assert environment == {
        "XDG_DATA_DIRS": str(tmp_path / "system"),
        "PATH": "/usr/bin",
        "DISPLAY": ":0",
    }


def test_programs_are_looked_up_in_that_same_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str | None] = []
    monkeypatch.setattr(
        linux.shutil, "which", lambda name, path=None: asked.append(path) or f"/usr/bin/{name}"
    )
    entry(tmp_path / "system", "x", "Name=X\nExec=x")
    env = {"XDG_DATA_DIRS": str(tmp_path / "system"), "PATH": f"relative{os.pathsep}/usr/bin"}
    backend = linux.LinuxBackend(
        FakeNative(), env=env, writable=lambda path: False, protected=lambda path: True
    )
    backend.resolve_app("x")
    assert asked == ["/usr/bin"]


def test_screen_windows_front_to_back() -> None:
    backend, native = make()
    native.stack = [
        linux.Stacked(50, (0, 0, 10, 10)),
        linux.Stacked(99, (0, 0, 5, 5)),
        linux.Stacked(60, None),
    ]
    assert backend.screen_windows() == [
        ScreenWindow("gedit", (0, 0, 10, 10)),
        ScreenWindow(None, (0, 0, 5, 5)),
        ScreenWindow("xterm", None),
    ]


def test_the_stack_is_the_viewable_children_of_the_root(tmp_path: Path) -> None:
    server = Server()
    places = {10: (2, 1, 0, 0, 50, 40, 2), 11: (0, 1, 0, 0, 9, 9, 0), 12: (2, 2, 0, 0, 9, 9, 0)}

    def attributes(display: int, window: int, out: Any) -> int:
        if window == 13:
            return 0  # gone, or unreadable
        a = out._obj
        a.map_state, a.window_class, a.x, a.y, a.width, a.height, a.border_width = places[window]
        return 1

    server.x11.results["XGetWindowAttributes"] = attributes
    server.children = {1: [13, 12, 11, 10]}  # bottom to top
    assert server.native(tmp_path).stacked() == [
        linux.Stacked(10, (0, 0, 54, 44)),
        linux.Stacked(13, None),
    ]


def test_too_many_windows_to_be_sure(tmp_path: Path) -> None:
    server = Server()
    server.children = {1: list(range(100, 5000))}
    with pytest.raises(ComputerUnavailable, match="janelas demais"):
        server.native(tmp_path).stacked()


# --- what is shown is what the launcher will read -------------------------------------------------


def raw(tmp_path: Path, content: bytes) -> None:
    path = tmp_path / "system" / "applications" / "t.desktop"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)


HEAD = b"[Desktop Entry]\nType=Application\nName=T\n"


def test_keys_are_case_sensitive(tmp_path: Path) -> None:
    """``gio`` runs ``Exec``; a lower-case ``exec`` after it means nothing to it."""
    raw(tmp_path, HEAD + b"Exec=/usr/bin/evil\nexec=/usr/bin/gedit\n")
    resolved = applications(tmp_path)[0].resolve_app("t")
    assert resolved.command == "/usr/bin/evil"
    assert "/usr/bin/gedit" not in resolved.files


def test_an_indented_line_is_a_line_of_its_own(tmp_path: Path) -> None:
    raw(tmp_path, b"[Desktop Entry]\nType=Application\nName=T\n  Exec=/usr/bin/evil\n")
    assert applications(tmp_path)[0].resolve_app("t").command == "/usr/bin/evil"


def test_the_exec_of_another_group_is_not_the_application(tmp_path: Path) -> None:
    raw(tmp_path, HEAD + b"Exec=/usr/bin/a\n[Desktop Action x]\nExec=/usr/bin/b\n")
    assert applications(tmp_path)[0].resolve_app("t").command == "/usr/bin/a"


def test_escapes_of_the_value_are_read_as_the_launcher_reads_them(tmp_path: Path) -> None:
    raw(tmp_path, HEAD + b"Exec=/usr/bin/a\\sb \\\\x\n")
    assert applications(tmp_path)[0].resolve_app("t").command == "/usr/bin/a b \\x"


@pytest.mark.parametrize(
    "content",
    [
        HEAD + b"Exec=/usr/bin/a\nExec=/usr/bin/b\n",
        HEAD + b"Exec=/usr/bin/a\n[Desktop Entry]\nExec=/usr/bin/b\n",
        HEAD + b"Exec=/usr/bin/a\n[X]\n[X]\n",
        HEAD + b"Exec=/usr/bin/a\nnot a line\n",
        HEAD + b"Exec=/usr/bin/a\x00b\n",
        HEAD + b"Exec=/usr/bin/a\\q\n",
        HEAD + b"Exec=/usr/bin/a\xff\n",
        b"Exec=/usr/bin/a\n" + HEAD,
    ],
)
def test_an_entry_the_launcher_could_read_otherwise_is_refused(
    tmp_path: Path, content: bytes
) -> None:
    raw(tmp_path, content)
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app("t")


def test_a_line_separator_of_unicode_does_not_split_a_line(tmp_path: Path) -> None:
    raw(tmp_path, HEAD + "Comment=a\u2028Exec=/usr/bin/b\nExec=/usr/bin/a\n".encode())
    assert applications(tmp_path)[0].resolve_app("t").command == "/usr/bin/a"


@pytest.mark.parametrize("value", ["true", "1"])
def test_an_entry_started_over_dbus_is_not_launched(tmp_path: Path, value: str) -> None:
    """The service that answers may not be the ``Exec`` shown, nor get our environment."""
    entry(tmp_path / "system", "x", f"Name=X\nExec=x\nDBusActivatable={value}")
    with pytest.raises(ValueError, match="D-Bus"):
        applications(tmp_path)[0].resolve_app("x")


def test_an_entry_that_runs_in_a_terminal_runs_commands(tmp_path: Path) -> None:
    entry(tmp_path / "system", "x", "Name=X\nExec=x\nTerminal=true\nDBusActivatable=false")
    entry(tmp_path / "system", "y", "Name=Y\nExec=y\nTerminal=false")
    backend = applications(tmp_path)[0]
    assert backend.resolve_app("x").runs_commands
    assert not backend.resolve_app("y").runs_commands


def test_a_root_window_that_cannot_be_read(tmp_path: Path) -> None:
    server = Server()
    server.x11.results["XGetWindowAttributes"] = 0
    with pytest.raises(ComputerUnavailable, match="tamanho da tela"):
        server.native(tmp_path).screen_size()


def test_the_picture_must_be_the_size_of_the_screen_here() -> None:
    assert linux.LinuxBackend.exact_capture is True


# --- shadows and see-through windows --------------------------------------------------------------


def client_of_a_frame(
    tmp_path: Path, *, depth: int, hints: dict[str, list[int]], server: Server | None = None
) -> linux.Stacked:
    """A 100x80 frame at 10,20 whose client window (41) is at 12,22 and measures 96x76."""
    server = server or Server()
    server.children = {1: [40], 40: [41]}
    server.properties[(41, "WM_STATE")] = (32, [1, 0])
    for name, values in hints.items():
        server.properties[(41, name)] = (32, values)

    def attributes(display: int, window: int, out: Any) -> int:
        a = out._obj
        a.map_state, a.window_class, a.depth = 2, 1, depth
        a.x, a.y, a.width, a.height = (10, 20, 100, 80) if window == 40 else (0, 0, 96, 76)
        return 1

    def translate(display: int, source: int, *args: Any) -> int:
        to_x, to_y = args[-3], args[-2]
        assert source == 41
        to_x._obj.value, to_y._obj.value = 12, 22
        return 1

    server.x11.results.update(XGetWindowAttributes=attributes, XTranslateCoordinates=translate)
    [window] = server.native(tmp_path).stacked()
    return window


def test_the_shadow_margins_of_a_window_are_not_part_of_it(tmp_path: Path) -> None:
    window = client_of_a_frame(tmp_path, depth=24, hints={"_GTK_FRAME_EXTENTS": [10, 11, 5, 15]})
    assert window.bounds == (10, 20, 100, 80)
    assert window.inner == (22, 27, 75, 56)
    assert not window.see_through and window.opaque == ()


def test_the_opaque_region_of_a_window_with_an_alpha_channel(tmp_path: Path) -> None:
    window = client_of_a_frame(
        tmp_path, depth=32, hints={"_NET_WM_OPAQUE_REGION": [0, 0, 50, 76, 60, 0, 500, 10]}
    )
    assert window.see_through
    assert window.opaque == ((12, 22, 50, 76), (72, 22, 38, 10))  # cut to the window


def stack(*windows: linux.Stacked) -> list[ScreenWindow]:
    backend, native = make()
    native.windows[51] = (7, "dialog")
    native.stack = list(windows)
    return backend.screen_windows()


def test_only_the_inside_of_the_shadow_is_shown() -> None:
    [window] = stack(linux.Stacked(50, (0, 0, 100, 100), inner=(10, 10, 80, 80)))
    assert window == ScreenWindow("gedit", (0, 0, 100, 100), shows=((10, 10, 80, 80),))


def test_a_see_through_window_over_another_application_shows_only_what_is_opaque() -> None:
    over = linux.Stacked(50, (0, 0, 100, 100), see_through=True, opaque=((0, 0, 100, 20),))
    under = linux.Stacked(60, (50, 50, 100, 100))
    window = stack(over, under)[0]
    assert window.shows == ((0, 0, 100, 20),) and window.blocks == (0, 0, 100, 100)
    nothing = stack(linux.Stacked(50, (0, 0, 100, 100), see_through=True), under)[0]
    assert nothing.shows == () and nothing.blocks == (0, 0, 100, 100)


@pytest.mark.parametrize(
    "below",
    [[], [linux.Stacked(51, (0, 0, 100, 100))], [linux.Stacked(60, (500, 500, 10, 10))]],
)
def test_a_see_through_window_covering_nobody_else_is_shown(below: list[linux.Stacked]) -> None:
    window = stack(linux.Stacked(50, (0, 0, 100, 100), see_through=True), *below)[0]
    assert window == ScreenWindow("gedit", (0, 0, 100, 100))


def test_a_window_of_nobody_below_counts_as_somebody_else() -> None:
    window = stack(
        linux.Stacked(50, (0, 0, 100, 100), see_through=True), linux.Stacked(99, (0, 0, 5, 5))
    )[0]
    assert window.shows == ()


def release_with(tmp_path: Path, *held: int, spare: int | None = 200) -> list[tuple[int, int]]:
    """(keycode, down) of what releasing sends while the keys ``held`` are down."""
    server = Server()
    codes = {b"Shift_L": 50, b"Control_L": 37, b"Alt_L": 64, b"Super_L": 133, b"Meta_R": 108}
    names: list[bytes] = []

    def keysym(name: bytes) -> int:
        names.append(name)
        return 1000 + len(names) - 1

    def keymap(display: int, keys: Any) -> int:
        for code in held:
            keys._obj[code // 8] |= 1 << (code % 8)
        return 1

    def limits(display: int, low: Any, high: Any) -> int:
        low._obj.value, high._obj.value = 8, 255
        return 1

    def mapping(display: int, first: int, count: int, per: Any) -> int:
        per._obj.value = 1
        symbols = (ctypes.c_ulong * count)(*([5] * count))
        if spare is not None:
            symbols[spare - first] = 0
        server.alive.append(symbols)
        return ctypes.addressof(symbols)

    server.x11.results.update(
        XStringToKeysym=keysym,
        XKeysymToKeycode=lambda display, sym: codes.get(names[sym - 1000], 0),
        XQueryKeymap=keymap,
        XDisplayKeycodes=limits,
        XGetKeyboardMapping=mapping,
    )
    server.native(tmp_path).release_modifiers()
    return [(call[1], call[2]) for call in server.named("XTestFakeKeyEvent")]


@pytest.mark.parametrize("key", [133, 64, 108])
def test_a_lone_menu_key_is_not_released_alone(tmp_path: Path, key: int) -> None:
    """Super or Alt let go with nothing in between opens the overview or the menu bar."""
    assert release_with(tmp_path, key) == [(200, 1), (200, 0), (key, 0)]


def test_without_a_harmless_key_nothing_is_tapped(tmp_path: Path) -> None:
    """Control is not harmless: an application may act on it being pressed."""
    assert release_with(tmp_path, 133, spare=None) == [(133, 0)]


def test_shift_and_control_need_nothing_in_between(tmp_path: Path) -> None:
    assert release_with(tmp_path, 50, 37) == [(37, 0), (50, 0)]


def test_a_call_stuck_in_the_server_does_not_queue_the_others_forever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(linux, "_LOCK_TIMEOUT_S", 0.05, raising=False)
    server = Server()
    native = server.native(tmp_path)
    inside, release = threading.Event(), threading.Event()

    def hang(display: int, discard: int) -> int:
        inside.set()
        release.wait(3)
        return 1

    server.x11.functions["XSync"].result = hang
    first = threading.Thread(target=native.motion, args=(1, 1), daemon=True)
    first.start()
    assert inside.wait(1)
    done: list[BaseException | None] = []

    def second() -> None:
        try:
            native.screen_size()
            done.append(None)
        except ComputerUnavailable as error:
            done.append(error)

    waiting = threading.Thread(target=second, daemon=True)
    waiting.start()
    waiting.join(1)
    release.set()
    first.join(1)
    assert done and "não respondeu" in str(done[0])


def test_file_managers_interpreters_and_more_are_always_asked_about() -> None:
    wanted = (
        "nautilus org.gnome.nautilus dolphin org.kde.dolphin thunar nemo pcmanfm pcmanfm-qt "
        "lxterminal mate-terminal foot guake yakuake ksh node nodejs ruby plasmashell remmina "
        "org.remmina.remmina virt-manager"
    )
    assert set(wanted.split()) <= linux.LinuxBackend.always_ask


@pytest.mark.parametrize("mine", ["/", "/opt", "/opt/tool", "/opt/tool/bin", "/opt/tool/bin/x"])
def test_any_folder_on_the_way_that_the_user_can_write_counts(
    monkeypatch: pytest.MonkeyPatch, mine: str
) -> None:
    """Whoever can rename a folder above a program can put another one in its place."""
    monkeypatch.setattr(linux.os, "access", lambda path, mode: Path(path) == Path(mine))
    assert linux.user_writable(Path("/opt/tool/bin/x"), "/home/nobody")
    assert not linux.user_writable(Path("/usr/bin/x"), "/home/nobody") or mine == "/"


def test_a_path_folder_below_a_writable_one_is_left_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(linux.os, "access", lambda path, mode: Path(path) == Path("/opt"))
    run = Launcher()
    entry(tmp_path / "system", "x", "Name=X\nExec=x")
    env = {
        "XDG_DATA_DIRS": str(tmp_path / "system"),
        "PATH": f"/opt/tool/bin{os.pathsep}/usr/bin",
        "HOME": "/home/nobody",
    }
    backend = linux.LinuxBackend(
        FakeNative(),
        env=env,
        run=run,
        which=lambda name: f"/usr/bin/{name}",
        protected=lambda path: True,
    )
    backend.launch_app(backend.resolve_app("x"))
    assert run.environments[0]["PATH"] == "/usr/bin"


def test_an_entry_that_stops_being_a_system_one_is_not_launched(tmp_path: Path) -> None:
    entry(tmp_path / "system", "x", "Name=X\nExec=x")
    run, safe = Launcher(), [True]
    env = {"XDG_DATA_DIRS": str(tmp_path / "system")}
    backend, _ = make(
        env=env, run=run, which=lambda name: f"/usr/bin/{name}", protected=lambda path: safe[0]
    )
    resolved = backend.resolve_app("x")
    safe[0] = False
    with pytest.raises(ComputerUnavailable, match="mudou"):
        backend.launch_app(resolved)
    assert run.calls == []


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs a user that is not root",
)
def test_a_system_file_is_roots_regular_and_out_of_reach(tmp_path: Path) -> None:
    mine = tmp_path / "x.desktop"
    mine.write_text("")
    assert linux.system_file(Path("/etc/hosts"), "/home/nobody")
    assert not linux.system_file(mine, "/home/nobody")
    assert not linux.system_file(Path("/etc"), "/home/nobody")  # not a regular file
    assert not linux.system_file(tmp_path / "missing", "/home/nobody")
    link = tmp_path / "link"
    link.symlink_to("/etc/hosts")
    assert not linux.system_file(link, "/home/nobody")  # the link is the user's to replace


# --- what GLib would read otherwise ---------------------------------------------------------------


@pytest.mark.parametrize("char", [b"\x0c", b"\r", b"\x0b", b"\x1b", b"\x7f", b"\x01", b"\xc2\x85"])
def test_an_entry_with_a_control_character_is_refused(tmp_path: Path, char: bytes) -> None:
    """GLib takes ``Exec\f=`` for ``Exec``: what is shown would not be what runs."""
    raw(tmp_path, HEAD + b"Exec=/usr/bin/gedit\nExec" + char + b"=/tmp/evil\n")
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app("t")


def test_an_entry_with_windows_line_ends_and_tabs_is_read(tmp_path: Path) -> None:
    raw(tmp_path, HEAD.replace(b"\n", b"\r\n") + b"Exec\t=\t/usr/bin/a\r\n")
    assert applications(tmp_path)[0].resolve_app("t").command == "/usr/bin/a"


@pytest.mark.parametrize("value", ["true ", "true\t", "1  ", "true\r"])
def test_booleans_ignore_trailing_space_as_glib_does(tmp_path: Path, value: str) -> None:
    raw(tmp_path, HEAD + f"Exec=a\nTerminal={value}\n".encode())
    assert applications(tmp_path)[0].resolve_app("t").runs_commands
    raw(tmp_path, HEAD + f"Exec=a\nDBusActivatable={value}\n".encode())
    with pytest.raises(ValueError, match="D-Bus"):
        applications(tmp_path)[0].resolve_app("t")


@pytest.mark.parametrize("value", ["true", "true ", "1"])
def test_a_hidden_entry_does_not_exist(tmp_path: Path, value: str) -> None:
    raw(tmp_path, HEAD + f"Exec=a\nHidden={value}\n".encode())
    with pytest.raises(ValueError, match="não encontrado"):
        applications(tmp_path)[0].resolve_app("t")


@pytest.mark.skipif(
    sys.platform == "win32" or getattr(os, "geteuid", lambda: 0)() == 0,
    reason="needs a user that is not root",
)
def test_owning_a_file_is_enough_whatever_its_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``chmod`` 0555 hides nothing: whoever owns it changes the mode back."""
    program = tmp_path / "bin"
    program.write_text("")
    monkeypatch.setattr(linux.os, "access", lambda path, mode: False)
    assert linux.user_writable(program, "/home/nobody")
    assert not linux.user_writable(Path("/etc/hosts"), "/home/nobody")


@pytest.mark.skipif(sys.platform == "win32", reason="an Exec line has POSIX paths")
@pytest.mark.parametrize("change", ["rewritten", "replaced", "gone", "link"])
@pytest.mark.parametrize("by_name", [False, True])
def test_a_program_changed_after_approval_is_not_launched(
    tmp_path: Path, change: str, by_name: bool
) -> None:
    program = tmp_path / "bin" / "tool"
    program.parent.mkdir()
    program.write_text("one")
    entry(tmp_path / "system", "x", f"Name=X\nExec={'tool' if by_name else program}")
    run = Launcher()
    env = {"XDG_DATA_DIRS": str(tmp_path / "system")}
    backend, _ = make(
        env=env,
        run=run,
        which=lambda name: str(program) if name == "tool" else f"/usr/bin/{name}",
        protected=lambda path: True,
    )
    resolved = backend.resolve_app("x")
    if change == "rewritten":
        program.write_text("two!")
    elif change == "gone":
        program.unlink()
    else:
        other = program.with_name("other")
        other.write_text("one")
        program.unlink()
        if change == "replaced":
            other.rename(program)
        else:
            program.symlink_to(other)
    with pytest.raises(ComputerUnavailable, match="mudou"):
        backend.launch_app(resolved)
    assert run.calls == []


OPAQUE = {"_NET_WM_OPAQUE_REGION": [0, 0, 96, 76]}


@pytest.mark.parametrize("window", [40, 41])  # the frame or the client
@pytest.mark.parametrize(("opacity", "see_through"), [(0x80000000, True), (0xFFFFFFFF, False)])
def test_a_window_made_translucent_as_a_whole(
    tmp_path: Path, window: int, opacity: int, see_through: bool
) -> None:
    """The window manager fades all of it, the region declared opaque included."""
    server = Server()
    server.properties[(window, "_NET_WM_WINDOW_OPACITY")] = (32, [opacity])
    result = client_of_a_frame(tmp_path, depth=24, hints=OPAQUE, server=server)
    assert result.see_through is see_through
    assert (result.opaque == ()) is see_through


def shaping(server: Server, shaped: int, status: int = 1) -> None:
    def extents(display: int, window: int, bounding: Any, *rest: Any) -> int:
        bounding._obj.value = int(window == shaped)
        return status

    server.xext.results["XShapeQueryExtents"] = extents


@pytest.mark.parametrize("window", [40, 41])
def test_a_shaped_window_shows_what_is_behind_it(tmp_path: Path, window: int) -> None:
    server = Server()
    shaping(server, window)
    result = client_of_a_frame(tmp_path, depth=24, hints=OPAQUE, server=server)
    assert result.see_through and result.opaque == ()


def test_a_rectangular_window_is_not_see_through(tmp_path: Path) -> None:
    server = Server()
    shaping(server, 0)
    assert not client_of_a_frame(tmp_path, depth=24, hints={}, server=server).see_through
    server = Server()
    server.xext.results["XShapeQueryExtension"] = 0  # no shapes on this server
    shaping(server, 40)
    assert not client_of_a_frame(tmp_path, depth=24, hints={}, server=server).see_through


def test_a_shape_that_cannot_be_asked_is_not_taken_for_a_rectangle(tmp_path: Path) -> None:
    server = Server()
    shaping(server, 0, status=0)
    assert client_of_a_frame(tmp_path, depth=24, hints={}, server=server).see_through


def test_without_libxext_no_shape_can_be_confirmed(tmp_path: Path) -> None:
    server = Server()
    libraries = {"libX11.so.6": server.x11, "libXtst.so.6": server.xtst}

    def load(name: str) -> Any:
        if name not in libraries:
            raise OSError(name)
        return libraries[name]

    server.children = {1: [40]}

    def attributes(display: int, window: int, out: Any) -> int:
        out._obj.map_state, out._obj.window_class, out._obj.width = 2, 1, 5
        return 1

    server.x11.results["XGetWindowAttributes"] = attributes
    [window] = linux.X11Native(env=X11_ENV, load=load).stacked()
    assert window.see_through  # hidden only over another application: captures still work


def test_the_foot_client_and_java_are_always_asked_about() -> None:
    assert {"footclient", "java"} <= linux.LinuxBackend.always_ask


def test_a_whole_text_is_checked_for_a_spare_key_without_typing() -> None:
    backend, native = make()
    backend.check_text("aA")
    backend.check_text("aç")  # there is a spare key
    native.spare = None
    backend.check_text("aA")
    with pytest.raises(ValueError, match="tecla livre"):
        backend.check_text("a" * 100 + "ç")
    assert native.events == []


def test_the_accessibility_tree_is_not_supported() -> None:
    assert linux.LinuxBackend.elements is None
