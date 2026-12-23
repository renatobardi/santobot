"""WindowsBackend pure functions and fake-native paths."""

from __future__ import annotations

import ctypes
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from santobot.computer import windows
from santobot.computer.backend import AppInfo, ComputerUnavailable, ScreenWindow, WindowInfo


class FakeNative:
    def __init__(self) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.environments: list[dict[str, str]] = []
        self.released: list[int] = []  # how many calls had been made at each release
        self.process: str | None = "notepad.exe"
        self.under_pointer: str | None = "explorer.exe"
        self.installed = {"notepad.exe": r"C:\Windows\System32\notepad.exe"}
        self.window_list: list[tuple[int, str, str]] = [
            (7, "Code.exe", "main.py"),
            (9, "notepad.exe", "a.txt - Notepad"),
        ]
        self.may_activate = True
        self.trusted = True
        self.version = 1
        self.owned_paths: set[str] = set()
        self.stack: list[tuple[str | None, tuple[int, int, int, int] | None, bool]] = [
            ("Code.exe", (0, 0, 10, 10), False),
            (None, (0, 0, 5, 5), False),
            ("notepad.exe", None, False),
        ]
        self.link = ""
        self.gone = False

    def window_process_name_at(self, x: int, y: int) -> str | None:
        return self.under_pointer

    def click(self, button: str, coords: tuple[int, int]) -> None:
        self.calls.append(("click", button, coords))

    def double_click(self, button: str, coords: tuple[int, int]) -> None:
        self.calls.append(("double_click", button, coords))

    def release_modifiers(self) -> None:
        self.released.append(len(self.calls))

    def move(self, coords: tuple[int, int]) -> None:
        self.calls.append(("move", coords))

    def press(self, coords: tuple[int, int]) -> None:
        self.calls.append(("press", coords))

    def release(self, coords: tuple[int, int]) -> None:
        self.calls.append(("release", coords))

    def wheel(self, delta: int, *, horizontal: bool) -> None:
        self.calls.append(("wheel", delta, horizontal))

    def executable(self, name: str) -> tuple[str, bool] | None:
        path = self.installed.get(name.casefold())
        return None if path is None else (path, self.trusted)

    def owned(self, path: str) -> bool:
        return path in self.owned_paths

    def real_path(self, path: str) -> str:
        return self.link or path

    def identity(self, path: str) -> tuple[int, ...]:
        if self.gone:
            raise FileNotFoundError(path)
        return (1, self.version)

    def start(self, path: str, environment: dict[str, str]) -> None:
        self.calls.append(("start", path))
        self.environments.append(environment)

    def stacked(self) -> list[tuple[str | None, tuple[int, int, int, int] | None, bool]]:
        return self.stack

    def windows(self) -> list[tuple[int, str, str]]:
        return self.window_list

    def activate(self, window: int) -> bool:
        self.calls.append(("activate", window))
        return self.may_activate

    def send_keys(self, keys: str, *, vk_packet: bool) -> None:
        self.calls.append(("send_keys", keys, vk_packet))

    def foreground_process_name(self) -> str | None:
        return self.process

    def screen_size(self) -> tuple[int, int]:
        return (1920, 1080)


@pytest.mark.parametrize("char", list("{}+^%~()"))
def test_escapes_every_special_character(char: str) -> None:
    assert windows.escape_send_keys(char) == "{" + char + "}"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", ""),
        ("abc XYZ 09", "abc{SPACE}XYZ{SPACE}09"),
        ("a+b=(c%)", "a{+}b={(}c{%}{)}"),
        ("{ENTER}", "{{}ENTER{}}"),
        ("^a%{F4}~", "{^}a{%}{{}F4{}}{~}"),
        ("[x]", "[x]"),
        ("l1\nl2\r\nl3\tz", "l1{ENTER}l2{ENTER}l3{TAB}z"),
        ("ação 😀", "ação{SPACE}😀"),
    ],
)
def test_escape_send_keys(text: str, expected: str) -> None:
    assert windows.escape_send_keys(text) == expected


@pytest.mark.parametrize(
    ("key", "modifiers", "expected"),
    [
        ("a", [], "a"),
        ("+", [], "{+}"),
        ("enter", [], "{ENTER}"),
        ("escape", [], "{ESC}"),
        ("pageup", [], "{PGUP}"),
        ("pagedown", [], "{PGDN}"),
        ("space", [], "{SPACE}"),
        ("f5", [], "{F5}"),
        ("c", ["ctrl"], "^c"),
        ("f4", ["alt"], "%{F4}"),
        ("tab", ["ctrl", "shift"], "^+{TAB}"),
        ("r", ["cmd"], "{VK_LWIN down}r{VK_LWIN up}"),
        ("s", ["shift", "cmd"], "{VK_LWIN down}+s{VK_LWIN up}"),
        ("C", ["ctrl"], "^c"),
    ],
)
def test_send_keys_sequence(key: str, modifiers: list[str], expected: str) -> None:
    assert windows.send_keys_sequence(key, modifiers) == expected


def test_backend_delegates() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    backend.click(1, 2)
    backend.click(3, 4, button="right", double=True)
    backend.type_text("a b")
    backend.press_key("v", ["ctrl"])
    assert native.calls == [
        ("click", "left", (1, 2)),
        ("double_click", "right", (3, 4)),
        ("send_keys", "a{SPACE}b", True),
        ("send_keys", "^v", False),
    ]
    assert backend.screen_size() == (1920, 1080)
    assert backend.accessibility_granted() is True
    assert backend.frontmost_app() == AppInfo("notepad.exe", None)


def test_unknown_foreground_process() -> None:
    native = FakeNative()
    native.process = None
    with pytest.raises(ComputerUnavailable):
        windows.WindowsBackend(native).frontmost_app()


def test_invalid_input_sends_nothing() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    with pytest.raises(ValueError):
        backend.press_key("nope")
    with pytest.raises(ValueError):
        backend.click(1, 1, button="middle")
    assert native.calls == []


def test_window_owner_at() -> None:
    native = FakeNative()
    assert windows.WindowsBackend(native).window_owner_at(1, 2) == "explorer.exe"
    native.under_pointer = None
    assert windows.WindowsBackend(native).window_owner_at(1, 2) is None


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [
        ("r", ["cmd"]),
        ("d", ["cmd", "shift"]),
        ("tab", ["alt"]),
        ("tab", ["ctrl", "alt"]),
        ("escape", ["alt"]),
        ("escape", ["ctrl"]),
        ("escape", ["ctrl", "shift"]),
        ("delete", ["ctrl", "alt"]),
    ],
)
def test_system_shortcuts(key: str, modifiers: list[str]) -> None:
    assert windows.WindowsBackend(FakeNative()).is_system_shortcut(key, modifiers)


@pytest.mark.parametrize(
    ("key", "modifiers"),
    [("tab", []), ("escape", []), ("c", ["ctrl"]), ("f4", ["alt"]), ("delete", ["ctrl"])],
)
def test_app_shortcuts(key: str, modifiers: list[str]) -> None:
    assert not windows.WindowsBackend(FakeNative()).is_system_shortcut(key, modifiers)


@pytest.mark.parametrize(
    ("direction", "delta", "horizontal"),
    [("up", 360, False), ("down", -360, False), ("right", 360, True), ("left", -360, True)],
)
def test_scroll(direction: str, delta: int, horizontal: bool) -> None:
    native = FakeNative()
    windows.WindowsBackend(native).scroll(3, 4, direction, 3)
    assert native.calls == [("move", (3, 4)), ("wheel", delta, horizontal)]


def test_move_and_drag() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    backend.move(1, 1)
    backend.drag([(1, 2), (3, 4), (5, 6)], 0.0)
    assert native.calls == [
        ("move", (1, 1)),
        ("press", (1, 2)),
        ("move", (3, 4)),
        ("move", (5, 6)),
        ("release", (5, 6)),
    ]


def test_drag_releases_the_button_if_it_fails_midway() -> None:
    native = FakeNative()

    def failing(coords: tuple[int, int]) -> None:
        raise RuntimeError("boom")

    native.move = failing  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        windows.WindowsBackend(native).drag([(1, 2), (3, 4)], 0.0)
    assert native.calls == [("press", (1, 2)), ("release", (1, 2))]


def test_open_a_resolved_executable() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    notepad = backend.resolve_app("NotePad.exe")
    assert notepad.app == AppInfo("notepad.exe", None)
    assert notepad.path == r"C:\Windows\System32\notepad.exe"
    native.installed = {}  # nothing is looked up again
    backend.launch_app(notepad)
    assert native.calls == [("start", r"C:\Windows\System32\notepad.exe")]


@pytest.mark.parametrize("identifier", ["notepad", "report.pdf", "run.bat", "a.exe.lnk", ".exe"])
def test_only_executable_names(identifier: str) -> None:
    backend = windows.WindowsBackend(FakeNative())
    for find in (backend.resolve_app, backend.running_app):
        with pytest.raises(ValueError, match=r"\.exe"):
            find(identifier)


def test_unknown_executable() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    with pytest.raises(ValueError, match="não encontrado"):
        backend.resolve_app("nope.exe")
    with pytest.raises(ValueError, match="não está aberto"):
        backend.running_app("nope.exe")
    assert native.calls == []


def test_focus_a_running_app() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    notepad = backend.running_app("NOTEPAD.EXE")
    assert notepad.app == AppInfo("notepad.exe", None)
    backend.focus_app(notepad)
    assert native.calls == [("activate", 9)]
    native.may_activate = False
    with pytest.raises(ComputerUnavailable, match="não deixou"):
        backend.focus_app(notepad)


def test_a_window_handle_reused_by_another_process_is_not_focused() -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    notepad = backend.running_app("notepad.exe")
    native.window_list = [(9, "other.exe", "x"), (10, "notepad.exe", "y")]
    with pytest.raises(ComputerUnavailable):
        backend.focus_app(notepad)
    assert native.calls == []


ROOTS = [r"C:\Windows", r"C:\Program Files", r"C:\Program Files (x86)"]


def resolve(
    name: str,
    *,
    machine: str | None = None,
    user: str | None = None,
    files: Sequence[str] = (),
    links: dict[str, str] | None = None,
) -> tuple[str, bool] | None:
    registered = {"HKLM": machine, "HKCU": user}
    return windows.resolve_executable(
        name,
        lambda hive: registered[hive],
        [r"C:\Windows\System32", r"C:\Windows"],
        lambda path: path in files,
        trusted=ROOTS,
        realpath=lambda path: (links or {}).get(path, path),
    )


def test_resolves_app_paths_and_system_directories_only() -> None:
    system = r"C:\Windows\System32\app.exe"
    installed = r"C:\Program Files\App\app.exe"
    mine = r"C:\Users\me\app.exe"
    assert resolve("app.exe", files=[system]) == (system, True)
    machine = resolve("app.exe", machine=f'"{installed}"', files=[system, installed])
    assert machine == (installed, True)
    # What the user (or an agent) may write never shadows the system, and needs a person.
    assert resolve("app.exe", user=mine, files=[system, mine]) == (system, True)
    assert resolve("app.exe", user=mine, files=[mine]) == (mine, False)
    assert resolve("app.exe") is None


def test_an_entry_of_the_current_user_only_is_always_asked() -> None:
    native = FakeNative()
    native.trusted = False
    resolved = windows.WindowsBackend(native).resolve_app("notepad.exe")
    assert resolved.ask_reason is not None
    assert resolved.files == (resolved.path,)


@pytest.mark.parametrize(
    "entry", [r"C:\tools\other.exe", r"app.exe", r"tools\app.exe", r"\\server\share\app.exe"]
)
def test_registered_path_must_be_local_absolute_and_of_that_name(entry: str) -> None:
    assert resolve("app.exe", machine=entry, files=[entry]) is None


def test_list_windows() -> None:
    assert windows.WindowsBackend(FakeNative()).list_windows() == [
        WindowInfo(AppInfo("Code.exe", None), "main.py"),
        WindowInfo(AppInfo("notepad.exe", None), "a.txt - Notepad"),
    ]


def test_the_name_without_the_extension_is_an_alias() -> None:
    backend = windows.WindowsBackend(FakeNative())
    for app in (
        backend.frontmost_app(),
        backend.resolve_app("notepad.exe").app,
        backend.running_app("notepad.exe").app,
        backend.list_windows()[1].app,
    ):
        assert app.aliases == ("notepad",)


def test_terminals_and_the_like_are_always_asked_about() -> None:
    assert (
        set(
            (
                "cmd.exe",
                "powershell.exe",
                "windowsterminal.exe",
                "wscript.exe",
                "logoff.exe",
                "shutdown.exe",
                "regedit.exe",
            )
        )
        <= windows.WindowsBackend.always_ask
    )
    assert all(name == name.casefold() for name in windows.WindowsBackend.always_ask)


def test_drag_stops_where_the_check_refuses() -> None:
    posted: list[tuple[int, int]] = []

    def check(point: tuple[int, int]) -> None:
        posted.append(point)
        if point == (3, 3):
            raise LookupError(point)

    with pytest.raises(LookupError):
        windows.WindowsBackend(FakeNative()).drag([(1, 1), (2, 2), (3, 3)], 0.0, check)
    assert (3, 3) in posted


def test_where_lookups_run() -> None:
    assert windows.WindowsBackend.threaded_lookups is False


SYNTHETIC: list[Callable[[windows.WindowsBackend], None]] = [
    lambda b: b.click(1, 1),
    lambda b: b.click(1, 1, double=True),
    lambda b: b.move(1, 1),
    lambda b: b.scroll(1, 1, "up", 1),
    lambda b: b.drag([(1, 1), (2, 2)], 0.0),
    lambda b: b.type_text("a"),
    lambda b: b.press_key("a", ["ctrl"]),
]


@pytest.mark.parametrize("act", SYNTHETIC)
def test_held_modifiers_are_released_before_every_event(
    act: Callable[[windows.WindowsBackend], None],
) -> None:
    native = FakeNative()
    act(windows.WindowsBackend(native))
    assert native.released[0] == 0


def test_which_keys_are_released() -> None:
    assert windows.modifier_releases(lambda key: False) == []
    shift, ctrl, alt, win = 0xA0, 0xA3, 0xA4, 0x5B
    assert windows.modifier_releases({shift, ctrl}.__contains__) == [(shift, False), (ctrl, False)]
    # Letting Alt or Windows go alone opens a menu: an unassigned key in between prevents it.
    assert windows.modifier_releases({alt, win}.__contains__) == [
        (0xE8, True),
        (0xE8, False),
        (alt, False),
        (win, False),
    ]


def test_apps_are_started_with_a_clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SANTOBOT_HOME", "/x")
    monkeypatch.setenv("OPENAI_API_KEY", "k")
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    backend.launch_app(backend.resolve_app("notepad.exe"))
    [environment] = native.environments
    assert environment and not {"SANTOBOT_HOME", "OPENAI_API_KEY"} & set(environment)


def test_the_process_gets_no_arguments_and_only_that_environment() -> None:
    seen: list[tuple[Any, dict[str, Any]]] = []
    windows.spawn(
        r"C:\Windows\notepad.exe", {"A": "1"}, popen=lambda argv, **kw: seen.append((argv, kw))
    )
    [(argv, options)] = seen
    assert argv == [r"C:\Windows\notepad.exe"]
    assert options["env"] == {"A": "1"} and options["cwd"] == r"C:\Windows"
    assert options.get("shell", False) is False


def test_screen_windows() -> None:
    assert windows.WindowsBackend(FakeNative()).screen_windows() == [
        ScreenWindow("Code.exe", (0, 0, 10, 10)),
        ScreenWindow(None, (0, 0, 5, 5)),
        ScreenWindow("notepad.exe", None),
    ]


# --- Store applications share one host process ----------------------------------------------------

HOST, CORE = "ApplicationFrameHost.exe", "Windows.UI.Core.CoreWindow"


@pytest.mark.parametrize(
    ("process", "children", "expected"),
    [
        ("notepad.exe", [], "notepad.exe"),
        (None, [], None),
        (
            HOST,
            [("ApplicationFrameTitleBarWindow", HOST), (CORE, "CalculatorApp.exe")],
            "CalculatorApp.exe",
        ),
        ("applicationframehost.EXE", [(CORE, "SystemSettings.exe")], "SystemSettings.exe"),
        # When in doubt, nobody: never the host, or one approval would cover every app in it.
        (HOST, [], None),
        (HOST, [(CORE, None)], None),
        (HOST, [(CORE, HOST)], None),
        (HOST, [("Other", "CalculatorApp.exe")], None),
        (HOST, [(CORE, "CalculatorApp.exe"), (CORE, "SystemSettings.exe")], None),
        # Whatever cannot be read may be the one that matters.
        (HOST, [(CORE, "CalculatorApp.exe"), (CORE, None)], None),
        (HOST, [("Other", None), (CORE, "CalculatorApp.exe")], None),
    ],
)
def test_the_hosted_application_is_the_one_named(
    process: str | None, children: list[tuple[str, str | None]], expected: str | None
) -> None:
    assert windows.hosted_process(process, lambda: children) == expected


def test_what_cannot_be_named_is_never_clicked_listed_or_captured_as_an_app() -> None:
    native = FakeNative()
    native.under_pointer = windows.UNIDENTIFIED
    native.process = None
    backend = windows.WindowsBackend(native)
    assert backend.window_owner_at(1, 2) == "janela não identificada"
    with pytest.raises(ComputerUnavailable):
        backend.frontmost_app()


@pytest.mark.parametrize(
    ("window", "process", "expected"),
    [(0, None, None), (7, "a.exe", "a.exe"), (7, None, "janela não identificada")],
)
def test_a_window_whose_owner_is_unknown_is_not_nobody(
    window: int, process: str | None, expected: str | None
) -> None:
    """``None`` would let a click through."""
    assert windows.owner_of(window, process) == expected


@pytest.mark.parametrize(
    ("registered", "link", "trusted"),
    [
        (r"C:\Program Files\A\a.exe", None, True),
        (r"c:\program files (x86)\a.exe", None, True),
        (r"C:\Windows\a.exe", None, True),
        (r"C:\Users\x\AppData\a.exe", None, False),
        (r"C:\Program FilesX\a.exe", None, False),
        (r"C:\Program Files\..\Users\x\a.exe", None, False),
        (r"C:\Program Files\A\a.exe", r"C:\Users\x\a.exe", False),  # a junction
        (r"D:\tools\a.exe", None, False),
    ],
)
def test_the_machine_registry_is_trusted_only_into_protected_folders(
    registered: str, link: str | None, trusted: bool
) -> None:
    links = {} if link is None else {registered: link}
    assert resolve("a.exe", machine=registered, files=[registered], links=links) == (
        registered,
        trusted,
    )


@pytest.mark.parametrize("change", ["file", "link", "gone"])
def test_a_program_replaced_after_approval_is_not_started(change: str) -> None:
    native = FakeNative()
    backend = windows.WindowsBackend(native)
    resolved = backend.resolve_app("notepad.exe")
    if change == "file":
        native.version = 2
    elif change == "link":
        native.link = r"C:\Users\x\notepad.exe"
    else:
        native.gone = True
    with pytest.raises(ComputerUnavailable, match="mudou"):
        backend.launch_app(resolved)
    assert native.calls == []


def test_a_link_is_shown_with_what_it_points_to() -> None:
    native = FakeNative()
    native.link = r"C:\Users\x\notepad.exe"
    resolved = windows.WindowsBackend(native).resolve_app("notepad.exe")
    assert resolved.files == (resolved.path, native.link)


@pytest.mark.parametrize(
    ("below", "hidden"),
    [
        ([], False),
        ([("a.exe", (50, 50, 10, 10), False)], False),
        ([("b.exe", (50, 50, 10, 10), False)], True),
        ([(None, (0, 0, 500, 500), False)], True),
        ([("b.exe", (100, 0, 10, 10), False)], False),  # side by side
    ],
)
def test_a_layered_window_over_another_application_is_not_trusted(
    below: list[tuple[str | None, tuple[int, int, int, int] | None, bool]], hidden: bool
) -> None:
    native = FakeNative()
    native.stack = [("a.exe", (0, 0, 100, 100), True), *below]
    first = windows.WindowsBackend(native).screen_windows()[0]
    expected = ScreenWindow("a.exe", (0, 0, 100, 100))
    if hidden:
        expected = ScreenWindow("a.exe", (0, 0, 100, 100), shows=(), blocks=(0, 0, 100, 100))
    assert first == expected


def test_interpreters_and_remote_clients_are_always_asked_about() -> None:
    names = [
        "py",
        "python",
        "pythonw",
        "node",
        "ftp",
        "msconfig",
        "mstsc",
        "putty",
        "alacritty",
        "wezterm-gui",
    ]
    properties = ["advanced", "computername", "dataexecutionprevention", "hardware", "performance"]
    properties += ["protection", "remote"]
    wanted = {f"{name}.exe" for name in names}
    wanted |= {f"systemproperties{name}.exe" for name in properties}
    assert wanted <= windows.WindowsBackend.always_ask


@pytest.mark.parametrize(
    ("owned", "asked"),
    [
        (r"C:\Program Files\A\a.exe", True),
        (r"C:\Program Files\A", True),
        (r"C:\Program Files", False),
        ("C:\\", False),
        (r"C:\Windows", False),
    ],
)
def test_a_program_the_user_owns_is_always_asked(
    monkeypatch: pytest.MonkeyPatch, owned: str, asked: bool
) -> None:
    monkeypatch.setenv("SYSTEMROOT", r"C:\Windows")
    monkeypatch.setenv("PROGRAMFILES", r"C:\Program Files")
    native = FakeNative()
    native.installed = {"a.exe": r"C:\Program Files\A\a.exe"}
    native.owned_paths = {owned}
    resolved = windows.WindowsBackend(native).resolve_app("a.exe")
    assert (resolved.ask_reason is not None) is asked


class Call:
    def __init__(self, result: Any) -> None:
        self.result = result
        self.argtypes: list[Any] | None = None
        self.restype: Any = None

    def __call__(self, *args: Any) -> Any:
        assert self.argtypes is not None and len(args) == len(self.argtypes)
        return self.result(*args) if callable(self.result) else self.result


class Security:
    """The few functions of advapi32 and kernel32 that telling an owner takes."""

    def __init__(self, *, owner: int = 7, user: int = 7, failing: str = "") -> None:
        self.freed: list[str] = []

        def named(path: str, kind: int, what: int, sid: Any, *rest: Any) -> int:
            assert (kind, what) == (1, 1)  # a file, its owner
            sid._obj.value, rest[-1]._obj.value = owner, 99
            return 5 if failing == "GetNamedSecurityInfoW" else 0

        def information(token: Any, kind: int, buffer: Any, size: Any, needed: Any) -> int:
            assert kind == 1  # TokenUser
            needed._obj.value = 16
            if buffer is None:
                return 0
            ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0] = user
            return int(failing != "GetTokenInformation")

        self.GetNamedSecurityInfoW = Call(named)
        self.OpenProcessToken = Call(int(failing != "OpenProcessToken"))
        self.GetTokenInformation = Call(information)
        self.EqualSid = Call(lambda one, other: int(one.value == other))
        self.GetCurrentProcess = Call(-1)
        self.CloseHandle = Call(lambda handle: self.freed.append("token"))
        self.LocalFree = Call(lambda pointer: self.freed.append("descriptor"))


@pytest.mark.parametrize(("user", "owned"), [(7, True), (8, False)])
def test_the_owner_is_compared_with_the_user_of_the_process(user: int, owned: bool) -> None:
    library = Security(user=user)
    assert windows.owned_by_user("a.exe", library, library) is owned
    assert sorted(library.freed) == ["descriptor", "token"]


@pytest.mark.parametrize(
    "failing", ["GetNamedSecurityInfoW", "OpenProcessToken", "GetTokenInformation"]
)
def test_an_owner_that_cannot_be_told_counts_as_the_user(failing: str) -> None:
    library = Security(user=8, failing=failing)
    assert windows.owned_by_user("a.exe", library, library)


def test_a_rewrite_with_the_same_size_and_times_is_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On Windows ``st_ctime`` is when the file was created: only its contents tell."""
    program = tmp_path / "a.exe"
    program.write_bytes(b"good")
    monkeypatch.setattr(windows, "file_identity", lambda path: (1, 2, 4, 5, 6))  # nothing moves
    native = object.__new__(windows.WindowsNative)
    before = native.identity(str(program))
    assert before == native.identity(str(program))
    program.write_bytes(b"evil")
    assert native.identity(str(program)) != before


def test_java_is_always_asked_about() -> None:
    assert {"java.exe", "javaw.exe"} <= windows.WindowsBackend.always_ask


def test_any_text_without_control_characters_can_be_typed() -> None:
    windows.WindowsBackend(FakeNative()).check_text("ação 😀")
