"""MacBackend against a fake native layer: nothing is ever posted to the system."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from santobot.computer import macos
from santobot.computer.backend import (
    AppInfo,
    ComputerUnavailable,
    ScreenWindow,
    WindowInfo,
    file_identity,
)
from santobot.permissions.rules import Action, RuleKind, parse_rule, rule_blocks

SHIFT, CTRL, ALT, CMD = 0x20000, 0x40000, 0x80000, 0x100000


class FakeNative:
    def __init__(self, *, trusted: bool = True) -> None:
        self.trusted = trusted
        self.posted: list[dict[str, Any]] = []
        self.app: tuple[str | None, str | None] = ("TextEdit", "com.apple.TextEdit")
        self.window_list: list[dict[str, Any]] = []
        self.apps: dict[int, str] = {}
        notes = ("Notes", "com.apple.Notes", "file:///System/Applications/Notes.app")
        self.installed = {"com.apple.notes": notes}
        self.opened: dict[str, tuple[str, str, str]] = {}
        self.launched: list[str] = []
        self.environments: list[dict[str, str]] = []
        self.links: dict[str, str] = {}  # symbolic links
        self.inodes: dict[str, int] = {}
        self.writable_paths: set[str] = set()
        self.owned_paths: set[str] = set()
        self.without_executable: set[str] = set()
        self.gone: set[str] = set()
        self.info: dict[str, tuple[str, ...]] = {}  # names inside each bundle
        self.files: dict[str, tuple[str, ...]] = {}
        self.frame: tuple[int, int, int, int] = (0, 25, 1470, 861)  # menu bar and Dock out

    def windows(self) -> list[dict[str, Any]]:
        return self.window_list

    def application(self, bundle_id: str) -> tuple[str, str, str] | None:
        return self.installed.get(bundle_id.casefold())

    def running(self, bundle_id: str) -> tuple[str, str, str] | None:
        return self.opened.get(bundle_id.casefold())

    def other_names(self, bundle_id: str) -> tuple[str, ...]:
        return self.files.get(bundle_id, ())

    def path_of(self, url: str) -> str:
        return url.removeprefix("file://")

    def bundle_names(self, url: str) -> tuple[str, ...]:
        return self.info.get(url.removeprefix("file://"), ())

    def executable_of(self, url: str) -> str | None:
        path = url.removeprefix("file://")
        return None if path in self.without_executable else f"{path}/Contents/MacOS/bin"

    def identity(self, path: str) -> tuple[int, ...]:
        if path in self.gone:
            raise FileNotFoundError(path)
        return (1, self.inodes.get(path, len(path)))

    def owned(self, path: str) -> bool:
        return path in self.owned_paths

    def writable(self, path: str) -> bool:
        return path in self.writable_paths

    def real_path(self, path: str) -> str:
        return self.links.get(path, path)

    def home(self) -> str:
        return "/Users/me"

    def launch(self, url: str, environment: dict[str, str]) -> None:
        self.launched.append(url)
        self.environments.append(environment)

    def bundle_id_of(self, pid: int) -> str | None:
        return self.apps.get(pid)

    def visible_frame(self) -> tuple[int, int, int, int]:
        return self.frame

    def frontmost_application(self) -> tuple[str | None, str | None]:
        return self.app

    def is_trusted(self) -> bool:
        return self.trusted

    def display_size(self) -> tuple[int, int]:
        return (1470, 956)

    def mouse_event(self, kind: int, x: int, y: int, button: int) -> dict[str, Any]:
        return {"mouse": kind, "at": (x, y), "button": button}

    def scroll_event(self, vertical: int, horizontal: int) -> dict[str, Any]:
        return {"scroll": (vertical, horizontal)}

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
    # flags 0: what the person holds down does not turn a click into a shortcut
    return {"mouse": kind, "at": (10, 20), "button": button, "clicks": clicks, "flags": 0}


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
    scroll = native.scroll_event(3, -2)
    assert quartz.CGEventGetIntegerValueField(scroll, quartz.kCGScrollWheelEventDeltaAxis1) == 3
    assert quartz.CGEventGetIntegerValueField(scroll, quartz.kCGScrollWheelEventDeltaAxis2) == -2
    assert (quartz.kCGEventMouseMoved, quartz.kCGEventLeftMouseDragged) == (5, 6)


def window(
    pid: int,
    bounds: tuple[int, int, int, int],
    *,
    layer: int = 0,
    owner: str = "app",
    alpha: float = 1.0,
    title: str = "",
) -> dict[str, Any]:
    info = {"pid": pid, "owner": owner, "layer": layer, "alpha": alpha, "bounds": bounds}
    return {**info, "title": title}


SCREEN = (0, 0, 1470, 956)


def owner_at(windows: list[dict[str, Any]], x: int = 100, y: int = 100) -> str | None:
    backend, native = make()
    native.window_list = windows
    native.apps = {1: "com.apple.TextEdit", 2: "com.apple.Terminal"}
    return backend.window_owner_at(x, y)


def test_owner_of_the_frontmost_window_at_the_point() -> None:
    windows = [window(2, (500, 500, 100, 100)), window(1, (0, 50, 400, 400)), window(2, SCREEN)]
    assert owner_at(windows) == "com.apple.TextEdit"
    assert owner_at(windows, 550, 550) == "com.apple.Terminal"
    assert owner_at(windows, 401, 100) == "com.apple.Terminal"


def test_owner_name_without_bundle_id() -> None:
    assert owner_at([window(9, SCREEN, owner="tool")]) == "tool"


def test_panels_above_apps_are_someone_else() -> None:
    panel = window(7, (0, 50, 300, 300), layer=25, owner="Notification Center")
    assert owner_at([panel, window(1, SCREEN)]) == "Notification Center"


def test_overlays_cursor_and_invisible_windows_are_ignored() -> None:
    windows = [
        window(5, (90, 90, 20, 20), layer=2147483630, owner="Window Server"),  # cursor
        window(6, SCREEN, layer=20, owner="Dock"),  # full-screen overlay
        window(7, (0, 50, 300, 300), alpha=0.0),
        window(1, (0, 50, 400, 400)),
    ]
    assert owner_at(windows) == "com.apple.TextEdit"


def test_desktop_belongs_to_its_owner() -> None:
    desktop = window(8, SCREEN, layer=-2147483603, owner="Finder")
    assert owner_at([window(1, (500, 500, 10, 10)), desktop]) == "Finder"


@pytest.mark.parametrize(("x", "y"), [(100, 0), (100, 24), (100, 886), (100, 955)])
def test_menu_bar_and_dock_areas(x: int, y: int) -> None:
    assert owner_at([window(1, SCREEN)], x, y) == "Dock/menu bar"


def test_unknown_owner() -> None:
    assert owner_at([]) is None


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [
        ("space", ["cmd"]),
        ("space", ["cmd", "alt"]),
        ("tab", ["cmd"]),
        ("tab", ["cmd", "shift"]),
        ("3", ["cmd", "shift"]),
        ("4", ["shift", "cmd", "ctrl"]),
        ("5", ["cmd", "shift"]),
        ("q", ["ctrl", "cmd"]),
        ("Q", ["cmd", "shift"]),
        ("escape", ["cmd", "alt"]),
        ("up", ["ctrl"]),
        ("left", ["ctrl"]),
    ],
)
def test_system_shortcuts(key: str, modifiers: list[str]) -> None:
    assert make()[0].is_system_shortcut(key, modifiers)


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [
        ("space", []),
        ("tab", []),
        ("tab", ["ctrl"]),
        ("c", ["cmd"]),
        ("q", ["cmd"]),
        ("3", ["cmd"]),
        ("up", []),
        ("left", ["cmd"]),
    ],
)
def test_app_shortcuts(key: str, modifiers: list[str]) -> None:
    assert not make()[0].is_system_shortcut(key, modifiers)


def test_native_reads_the_window_list_and_screen() -> None:
    """The real adapter over fake system modules: nothing of this Mac is read."""
    quartz = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        kCGWindowBounds="bounds",
        kCGWindowOwnerPID="pid",
        kCGWindowOwnerName="name",
        kCGWindowLayer="layer",
        kCGWindowAlpha="alpha",
        kCGWindowName="title",
        CGWindowListCopyWindowInfo=lambda option, relative: [
            {"pid": 7, "layer": 0, "bounds": {"X": 1.0, "Y": 2.0, "Width": 3.0, "Height": 4.0}}
        ],
    )

    def rect(x: float, y: float, width: float, height: float) -> SimpleNamespace:
        return SimpleNamespace(
            origin=SimpleNamespace(x=x, y=y), size=SimpleNamespace(width=width, height=height)
        )

    screen = SimpleNamespace(
        frame=lambda: rect(0, 0, 1470, 956), visibleFrame=lambda: rect(0, 70, 1470, 861)
    )
    running = SimpleNamespace(
        runningApplicationWithProcessIdentifier_=lambda pid: (
            SimpleNamespace(bundleIdentifier=lambda: "com.example") if pid == 7 else None
        )
    )
    native = object.__new__(macos.PyObjCNative)
    native._quartz = quartz
    native._appkit = SimpleNamespace(
        NSScreen=SimpleNamespace(screens=lambda: [screen]), NSRunningApplication=running
    )
    assert native.windows() == [
        {
            "pid": 7,
            "owner": "",
            "layer": 0,
            "alpha": 1.0,
            "bounds": (1, 2, 3, 4),
            "inner": (1, 2, 3, 4),
            "title": "",
            "placed": True,
        }
    ]
    assert native.visible_frame() == (0, 25, 1470, 861)
    assert native.bundle_id_of(7) == "com.example"
    assert native.bundle_id_of(8) is None


def moved(x: int, y: int) -> dict[str, Any]:
    return {"mouse": 5, "at": (x, y), "button": 0, "flags": 0}


def test_move() -> None:
    backend, native = make()
    backend.move(3, 4)
    assert native.posted == [moved(3, 4)]


@pytest.mark.parametrize(
    ("direction", "wheels"),
    [("up", (5, 0)), ("down", (-5, 0)), ("left", (0, 5)), ("right", (0, -5))],
)
def test_scroll(direction: str, wheels: tuple[int, int]) -> None:
    backend, native = make()
    backend.scroll(3, 4, direction, 5)
    assert native.posted == [moved(3, 4), {"scroll": wheels, "flags": 0}]


def test_drag() -> None:
    backend, native = make()
    backend.drag([(1, 2), (3, 4), (5, 6)], 0.0)

    def event(kind: int, x: int, y: int) -> dict[str, Any]:
        return {"mouse": kind, "at": (x, y), "button": 0, "flags": 0}

    assert native.posted == [
        moved(1, 2),
        event(1, 1, 2),
        event(6, 3, 4),
        event(6, 5, 6),
        event(2, 5, 6),
    ]


def test_drag_releases_the_button_if_it_fails_midway() -> None:
    backend, native = make()
    post = native.post

    def failing(event: dict[str, Any]) -> None:
        if event.get("at") == (5, 6) and event["mouse"] == 6:
            raise RuntimeError("boom")
        post(event)

    native.post = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        backend.drag([(1, 2), (3, 4), (5, 6)], 0.0)
    assert native.posted[-1]["mouse"] == 2 and native.posted[-1]["at"] == (3, 4)


def test_pointer_actions_need_accessibility() -> None:
    backend, native = make(trusted=False)
    for action in (
        lambda: backend.move(1, 1),
        lambda: backend.scroll(1, 1, "up", 1),
        lambda: backend.drag([(1, 1), (2, 2)], 0.0),
    ):
        with pytest.raises(ComputerUnavailable, match="Conceda Acessibilidade"):
            action()
    assert native.posted == []


def test_open_an_installed_app_by_bundle_id() -> None:
    backend, native = make()
    notes = backend.resolve_app("com.apple.notes")
    assert notes.app == AppInfo("Notes", "com.apple.Notes")  # as the system spells it
    native.installed = {}  # nothing is looked up again
    backend.launch_app(notes)
    assert native.launched == ["file:///System/Applications/Notes.app"]
    assert notes.path == "/System/Applications/Notes.app"
    assert native.posted == []


@pytest.mark.parametrize("identifier", ["Notes", "com..apple", "com.apple.", "com_apple.x"])
def test_only_bundle_ids(identifier: str) -> None:
    backend, _ = make()
    for find in (backend.resolve_app, backend.running_app):
        with pytest.raises(ValueError, match="bundle id"):
            find(identifier)


def test_focus_needs_a_running_app() -> None:
    backend, native = make()
    with pytest.raises(ValueError, match="não está aberto"):
        backend.running_app("com.apple.Notes")
    with pytest.raises(ValueError, match="não encontrado"):
        backend.resolve_app("com.apple.Nope")
    native.opened = {
        "com.apple.notes": ("Notes", "com.apple.Notes", "file:///Applications/Running.app")
    }
    notes = backend.running_app("com.apple.Notes")
    assert notes.app == AppInfo("Notes", "com.apple.Notes")
    backend.focus_app(notes)
    assert native.launched == ["file:///Applications/Running.app"]


def test_an_app_that_quit_is_not_started_by_focusing() -> None:
    backend, native = make()
    native.opened = {
        "com.apple.notes": ("Notes", "com.apple.Notes", "file:///Applications/Running.app")
    }
    notes = backend.running_app("com.apple.Notes")
    native.opened = {}
    with pytest.raises(ComputerUnavailable):
        backend.focus_app(notes)
    assert native.launched == []


def test_list_windows_of_applications_only() -> None:
    backend, native = make()
    native.apps = {1: "com.apple.TextEdit"}
    native.window_list = [
        window(6, SCREEN, layer=20, owner="Dock", title="Dock"),
        window(7, SCREEN, alpha=0.0, owner="ghost", title="invisible"),
        window(1, SCREEN, owner="TextEdit", title="notes.txt"),
        window(9, SCREEN, owner="tool"),
    ]
    assert backend.list_windows() == [
        WindowInfo(AppInfo("TextEdit", "com.apple.TextEdit"), "notes.txt"),
        WindowInfo(AppInfo("tool", None), ""),
    ]


def test_every_app_carries_the_names_of_its_files() -> None:
    backend, native = make()
    native.app = ("Editor de Texto", "com.apple.TextEdit")
    native.files = {"com.apple.TextEdit": ("TextEdit",), "com.apple.Notes": ("Notes",)}
    assert backend.frontmost_app().aliases == ("TextEdit",)
    native.apps = {1: "com.apple.TextEdit"}
    native.window_list = [window(1, SCREEN, owner="Editor de Texto")]
    assert backend.list_windows()[0].app.aliases == ("TextEdit",)
    assert backend.resolve_app("com.apple.Notes").app.aliases == ("Notes",)


def test_native_names_of_an_application_on_disk() -> None:
    """Over fake system modules: nothing of this Mac is read."""
    app = SimpleNamespace(
        bundleURL=lambda: SimpleNamespace(lastPathComponent=lambda: "TextEdit.app"),
        executableURL=lambda: SimpleNamespace(lastPathComponent=lambda: "TextEditBin"),
    )
    running = SimpleNamespace(
        runningApplicationsWithBundleIdentifier_=lambda bundle_id: (
            [app] if bundle_id == "com.apple.TextEdit" else []
        )
    )
    native = object.__new__(macos.PyObjCNative)
    native._appkit = SimpleNamespace(NSRunningApplication=running)
    native._appkit.NSBundle = SimpleNamespace(bundleWithURL_=lambda url: None)
    assert native.other_names("com.apple.TextEdit") == ("TextEdit", "TextEditBin")
    assert native.other_names("com.apple.Nope") == ()


def test_terminals_and_the_like_are_always_asked_about() -> None:
    assert (
        set(
            (
                "com.apple.terminal",
                "com.apple.scripteditor2",
                "com.apple.systempreferences",
                "com.apple.keychainaccess",
                "com.apple.spotlight",
            )
        )
        <= macos.MacBackend.always_ask
    )
    assert all(name == name.casefold() for name in macos.MacBackend.always_ask)


def installed_at(path: str, link: str | None = None) -> tuple[macos.MacBackend, FakeNative]:
    backend, native = make()
    found = ("Tool", "com.example.tool", f"file://{path}")
    native.installed = native.opened = {"com.example.tool": found}
    if link is not None:
        native.links = {path: link}
    return backend, native


@pytest.mark.parametrize(
    "path",
    [
        "/Applications/Tool.app",
        "/Applications/Utilities/Tool.app",
        "/System/Applications/Tool.app",
        "/System/Library/CoreServices/Tool.app",
    ],
)
def test_apps_of_the_standard_folders(path: str) -> None:
    backend, _ = installed_at(path)
    resolved = backend.resolve_app("com.example.tool")
    assert resolved.ask_reason is None
    assert resolved.files == (path, f"{path}/Contents/MacOS/bin")


def test_safari_lives_in_a_sealed_system_volume() -> None:
    """This is where a real Mac says Safari is; ``/Applications/Safari.app`` only points there."""
    safari = "/System/Volumes/Preboot/Cryptexes/App/System/Applications/Safari.app"
    backend, _ = installed_at(safari)
    resolved = backend.resolve_app("com.example.tool")
    assert resolved.ask_reason is None and resolved.path == safari


@pytest.mark.parametrize(
    "path", ["/System/Volumes/Data/Users/me/Tool.app", "/System/Volumes/x.app"]
)
def test_the_rest_of_the_system_volumes_is_not_trusted(path: str) -> None:
    backend, _ = installed_at(path)
    with pytest.raises(ValueError, match="pastas padrão"):
        backend.resolve_app("com.example.tool")


@pytest.mark.parametrize(
    ("path", "link"),
    [
        ("/Users/me/Applications/Tool.app", None),
        ("/Applications/Tool.app", "/Users/me/Applications/Tool.app"),
    ],
)
def test_apps_of_the_users_own_folder_always_ask(path: str, link: str | None) -> None:
    backend, _ = installed_at(path, link)
    assert backend.resolve_app("com.example.tool").ask_reason is not None
    assert backend.running_app("com.example.tool").ask_reason is not None


@pytest.mark.parametrize(
    ("path", "link"),
    [
        ("/Users/me/Downloads/Tool.app", None),
        ("/private/tmp/Tool.app", None),
        ("/Applications/Tool.app", "/Users/me/project/Tool.app"),
        ("/Applications/../Users/me/Tool.app", None),
        ("/ApplicationsX/Tool.app", None),
    ],
)
def test_apps_elsewhere_are_not_launched(path: str, link: str | None) -> None:
    backend, _ = installed_at(path, link)
    for find in (backend.resolve_app, backend.running_app):
        with pytest.raises(ValueError, match="pastas padrão"):
            find("com.example.tool")


def test_native_folder_lookups() -> None:
    native = object.__new__(macos.PyObjCNative)
    assert native.home() == os.path.expanduser("~")
    assert native.real_path(__file__) == os.path.realpath(__file__)


def test_drag_stops_where_the_check_refuses() -> None:
    posted: list[tuple[int, int]] = []

    def check(point: tuple[int, int]) -> None:
        posted.append(point)
        if point == (3, 3):
            raise LookupError(point)

    with pytest.raises(LookupError):
        make()[0].drag([(1, 1), (2, 2), (3, 3)], 0.0, check)
    assert (3, 3) in posted


def test_the_picture_may_be_in_pixels_not_points() -> None:
    assert macos.MacBackend.exact_capture is False


def test_where_lookups_run() -> None:
    assert macos.MacBackend.threaded_lookups is False


def test_apps_are_launched_with_a_clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", "/x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k")
    monkeypatch.setenv("HOME", "/Users/me")
    backend, native = make()
    backend.launch_app(backend.resolve_app("com.apple.Notes"))
    [environment] = native.environments
    assert environment["HOME"] == "/Users/me"
    assert not {"SANTOBOT_HOME", "ANTHROPIC_API_KEY"} & set(environment)


def test_screen_windows_front_to_back_with_their_bounds() -> None:
    backend, native = make()
    native.apps = {1: "com.apple.TextEdit"}
    ghost = window(9, SCREEN, owner="ghost", alpha=0.0)
    native.window_list = [
        window(5, (90, 90, 20, 20), layer=2147483630, owner="Window Server"),  # pointer
        window(6, SCREEN, layer=20, owner="Dock"),  # the Dock's invisible overlay
        ghost,
        window(7, (0, 0, 1470, 25), layer=24, owner="Window Server"),  # menu bar
        window(1, (10, 30, 400, 300), owner="TextEdit"),
        window(1, (50, 50, 100, 100), owner="TextEdit", alpha=0.5),  # sees through
        window(8, SCREEN, layer=30, owner="Widgets"),  # a full screen layer of someone else
        window(1, (0, 0, 0, 0), owner="TextEdit"),  # nothing to see
    ]
    assert backend.screen_windows() == [
        ScreenWindow("Window Server", (0, 0, 1470, 25)),
        ScreenWindow("com.apple.TextEdit", (10, 30, 400, 300)),
        ScreenWindow(None, (50, 50, 100, 100)),
        ScreenWindow("Widgets", SCREEN),
    ]


def test_a_window_the_system_gives_no_bounds_for() -> None:
    backend, native = make()
    native.window_list = [{**window(1, (0, 0, 0, 0)), "placed": False}]
    assert backend.screen_windows() == [ScreenWindow("app", None)]


# --- the bundle that was approved is the one that is opened ---------------------------------------

BUNDLE = "/Applications/Tool.app"
BINARY = f"{BUNDLE}/Contents/MacOS/bin"


@pytest.mark.parametrize("swap", ["bundle", "executable", "link", "gone"])
@pytest.mark.parametrize("action", ["launch_app", "focus_app"])
def test_a_bundle_swapped_after_approval_is_not_opened(swap: str, action: str) -> None:
    backend, native = installed_at(BUNDLE)
    find = backend.resolve_app if action == "launch_app" else backend.running_app
    resolved = find("com.example.tool")
    if swap == "bundle":
        native.inodes[BUNDLE] = 999
    elif swap == "executable":
        native.inodes[BINARY] = 999
    elif swap == "link":
        native.links = {BUNDLE: "/Applications/Other.app"}
    else:
        native.gone = {BINARY}
    with pytest.raises(ComputerUnavailable, match="mudou"):
        getattr(backend, action)(resolved)
    assert native.launched == []


@pytest.mark.parametrize("path", [BUNDLE, BINARY])
def test_a_bundle_this_user_can_change_is_always_asked(path: str) -> None:
    """/Applications is writable by administrators, without a password."""
    backend, native = installed_at(BUNDLE)
    native.writable_paths = {path}
    for find in (backend.resolve_app, backend.running_app):
        resolved = find("com.example.tool")
        assert resolved.ask_reason is not None and "alterar" in resolved.ask_reason
        assert resolved.path == BUNDLE


def test_a_bundle_without_an_executable_is_not_opened() -> None:
    backend, native = installed_at(BUNDLE)
    native.without_executable = {BUNDLE}
    with pytest.raises(ValueError, match="executável"):
        backend.resolve_app("com.example.tool")


def test_identity_of_files_and_folders(tmp_path: Path) -> None:
    binary = tmp_path / "bin"
    binary.write_bytes(b"one")
    folder, file = file_identity(str(tmp_path)), file_identity(str(binary))
    assert folder == file_identity(str(tmp_path))  # a folder is the same whatever it holds
    binary.write_bytes(b"other")  # rewritten in place: same inode
    assert file_identity(str(binary)) != file
    native = object.__new__(macos.PyObjCNative)
    assert native.identity(str(binary)) == file_identity(str(binary))
    assert native.writable(str(binary))


def test_native_executable_of_a_bundle() -> None:
    """Over fake system modules."""
    executable = SimpleNamespace(path=lambda: "/A.app/Contents/MacOS/a")
    bundles = {"with": SimpleNamespace(executableURL=lambda: executable)}
    native = object.__new__(macos.PyObjCNative)
    native._appkit = SimpleNamespace(NSBundle=SimpleNamespace(bundleWithURL_=bundles.get))
    assert native.executable_of("with") == "/A.app/Contents/MacOS/a"
    assert native.executable_of("without") is None


def test_an_app_that_is_not_running_carries_the_names_of_its_bundle() -> None:
    """``App(Code)`` has to keep Visual Studio Code from being opened."""
    backend, native = installed_at("/Applications/Visual Studio Code.app")
    native.opened = {}
    native.info = {"/Applications/Visual Studio Code.app": ("Code", "Electron")}
    app = backend.resolve_app("com.example.tool").app
    assert {"Code", "Electron", "Tool"} <= set(app.names)
    rule = parse_rule("App(Code)")
    assert rule_blocks(rule, Action(RuleKind.OPEN, app.target, app.names))


def test_native_names_inside_a_bundle() -> None:
    """Over fake system modules."""
    info = {"CFBundleDisplayName": "Code", "CFBundleName": "Code", "CFBundleExecutable": "Electron"}
    bundle = SimpleNamespace(
        infoDictionary=lambda: info,
        localizedInfoDictionary=lambda: {"CFBundleDisplayName": "Código"},
    )
    bare = SimpleNamespace(infoDictionary=lambda: None, localizedInfoDictionary=lambda: None)
    bundles = {"code": bundle, "bare": bare}
    native = object.__new__(macos.PyObjCNative)
    native._appkit = SimpleNamespace(NSBundle=SimpleNamespace(bundleWithURL_=bundles.get))
    assert native.bundle_names("code") == ("Code", "Electron", "Código")
    assert native.bundle_names("bare") == () == native.bundle_names("nothing")


def test_fractions_of_a_point_are_hidden_and_never_revealed() -> None:
    quartz = SimpleNamespace(
        kCGWindowListOptionOnScreenOnly=1,
        kCGNullWindowID=0,
        kCGWindowBounds="bounds",
        kCGWindowOwnerPID="pid",
        kCGWindowOwnerName="name",
        kCGWindowLayer="layer",
        kCGWindowAlpha="alpha",
        kCGWindowName="title",
        CGWindowListCopyWindowInfo=lambda option, relative: [
            {"pid": 1, "layer": 0, "bounds": {"X": 10.5, "Y": 20.25, "Width": 100, "Height": 50.5}}
        ],
    )
    native = object.__new__(macos.PyObjCNative)
    native._quartz = quartz
    [window] = native.windows()
    assert window["bounds"] == (10, 20, 101, 51)  # outwards: what it may cover
    assert window["inner"] == (11, 21, 99, 49)  # inwards: what is surely its own


def test_screen_windows_reveal_only_the_inner_rectangle() -> None:
    backend, native = make()
    native.apps = {1: "com.apple.TextEdit"}
    native.window_list = [{**window(1, (10, 20, 101, 51)), "inner": (11, 21, 99, 49)}]
    assert backend.screen_windows() == [
        ScreenWindow("com.apple.TextEdit", (10, 20, 101, 51), shows=((11, 21, 99, 49),))
    ]


def test_the_tools_that_drive_or_reach_other_machines_are_always_asked_about() -> None:
    assert {
        "com.apple.screensharing",
        "com.apple.activitymonitor",
        "com.apple.installer",
        "com.docker.docker",
        "com.utmapp.utm",
        "com.parallels.desktop.console",
        "com.vmware.fusion",
        "org.hammerspoon.hammerspoon",
        "com.stairways.keyboardmaestro.editor",
        "com.stairways.keyboardmaestro.engine",
        "org.python.idle",
    } <= macos.MacBackend.always_ask


@pytest.mark.parametrize(
    "path",
    [BUNDLE, BINARY, f"{BUNDLE}/Contents/MacOS", f"{BUNDLE}/Contents"],
)
def test_owning_the_app_or_a_folder_above_it_is_enough(path: str) -> None:
    """Read only modes say nothing: the owner turns them back."""
    backend, native = installed_at(BUNDLE)
    native.owned_paths = {path}
    for find in (backend.resolve_app, backend.running_app):
        assert "alterar" in (find("com.example.tool").ask_reason or "")


@pytest.mark.parametrize("folder", ["/", "/Applications", "/Applications/Utilities"])
def test_the_standard_folders_do_not_count(folder: str) -> None:
    backend, native = installed_at("/Applications/Utilities/Tool.app")
    native.owned_paths = {folder}
    assert backend.resolve_app("com.example.tool").ask_reason is None


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX owners")
def test_native_ownership(tmp_path: Path) -> None:
    mine = tmp_path / "x"
    mine.write_text("")
    mine.chmod(0o555)
    native = object.__new__(macos.PyObjCNative)
    assert native.owned(str(mine))
    assert native.owned(str(tmp_path / "gone"))  # what cannot be read is not vouched for
    if os.geteuid() != 0:
        assert not native.owned("/bin/ls")


def test_any_text_without_control_characters_can_be_typed() -> None:
    make()[0].check_text("ação 😀")
