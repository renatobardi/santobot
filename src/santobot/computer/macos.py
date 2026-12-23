"""macOS input backend: AppKit for the frontmost app, Quartz events for input.

Every system call goes through ``PyObjCNative``, so tests inject a fake and nothing is posted.
"""

from __future__ import annotations

import math
import os
import posixpath
import re
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import PurePosixPath
from typing import Any, cast

from santobot.computer.backend import (
    MISSING_EXTRA,
    SPECIAL_KEYS,
    AppInfo,
    ComputerUnavailable,
    Element,
    ElementGone,
    ElementSource,
    Resolved,
    ScreenWindow,
    WindowInfo,
    file_identity,
    launch_environment,
    matches_shortcut,
    perform_drag,
    validate_button,
    validate_direction,
    validate_key,
)

__all__ = ["SPECIAL_KEYS", "MacBackend", "PyObjCNative"]

ACCESSIBILITY_HELP = (
    "Conceda Acessibilidade ao SantoBot em Ajustes do Sistema › "  # noqa: RUF001
    "Privacidade e Segurança › Acessibilidade"  # noqa: RUF001
)

# CoreGraphics constants (checked against Quartz by the tests).
_MOUSE = {"left": (1, 2, 0), "right": (3, 4, 1)}  # down event, up event, button number
_STANDARD_DIRS = frozenset(
    [
        "/",
        "/Applications",
        "/Applications/Utilities",
        "/Library",
        "/System",
        "/System/Applications",
        "/System/Library",
    ]
)
_MOVED, _DRAGGED = 5, 6
LAUNCH_ENVIRONMENT = ("HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "LC_*")
# Where applications are launched from. Safari lives in a sealed cryptex, under either name.
_APP_DIRS = (
    "/Applications",
    "/System/Applications",
    "/System/Library/CoreServices",
    "/System/Cryptexes",
    "/System/Volumes/Preboot/Cryptexes",
)
_BUNDLE_ID = re.compile(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+")
# Wheel notches as (vertical, horizontal): positive is up and left.
_WHEEL = {"up": (1, 0), "down": (-1, 0), "left": (0, 1), "right": (0, -1)}
_FLAGS = {"shift": 0x20000, "ctrl": 0x40000, "alt": 0x80000, "cmd": 0x100000}
_UNICODE_CHUNK = 20  # UTF-16 units a single keyboard event reliably carries
_CURSOR_LAYER = 2_147_483_000  # the pointer and above: never what receives a click

# Spotlight, app switcher, screenshots, lock, log out, force quit and Mission Control.
_SYSTEM_SHORTCUTS = tuple(
    (frozenset(modifiers.split()), key)
    for modifiers, keys in (
        ("cmd", ("space", "tab")),
        ("cmd shift", ("3", "4", "5", "6", "q")),
        ("cmd ctrl", ("q",)),
        ("cmd alt", ("escape",)),
        ("ctrl", ("up", "down", "left", "right")),
    )
    for key in keys
)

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


# Applications that run commands, by casefolded bundle id.
_ALWAYS_ASK = frozenset(
    [
        # terminals
        "com.apple.terminal",
        "com.googlecode.iterm2",
        "dev.warp.warp-stable",
        "net.kovidgoyal.kitty",
        "org.alacritty",
        "com.github.wez.wezterm",
        "com.mitchellh.ghostty",
        "co.zeit.hyper",
        # scripts and automation
        "com.apple.scripteditor2",
        "com.apple.automator",
        "com.apple.shortcuts",
        # launchers, Finder included: it opens any application or script
        "com.apple.finder",
        "com.apple.spotlight",
        "com.apple.launchpad.launcher",
        "com.apple.apps.launcher",
        "com.runningwithcrayons.alfred",
        "com.raycast.macos",
        # settings, credentials and the session
        "com.apple.systempreferences",
        "com.apple.keychainaccess",
        "com.apple.passwords",
        "com.1password.1password",
        "com.bitwarden.desktop",
        "org.keepassxc.keepassxc",
        "com.apple.loginwindow",
        # install software, or drive processes and other machines
        "com.apple.screensharing",
        "com.apple.activitymonitor",
        "com.apple.installer",
        "com.docker.docker",
        # automation and interpreters
        "org.python.idle",  # not confirmed: not installed here
        "org.hammerspoon.hammerspoon",  # not confirmed
        "com.stairways.keyboardmaestro.editor",  # not confirmed
        "com.stairways.keyboardmaestro.engine",  # not confirmed
        # virtual machines
        "com.utmapp.utm",  # not confirmed
        "com.parallels.desktop.console",  # not confirmed
        "com.vmware.fusion",  # not confirmed
    ]
)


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

    def application(self, bundle_id: str) -> tuple[str, str, Any] | None:
        """(name, bundle id as installed, URL) of an installed application."""
        workspace = self._appkit.NSWorkspace.sharedWorkspace()
        url = workspace.URLForApplicationWithBundleIdentifier_(bundle_id)
        if url is None:
            return None
        bundle = self._appkit.NSBundle.bundleWithURL_(url)
        installed = None if bundle is None else bundle.bundleIdentifier()
        name = str(url.lastPathComponent()).removesuffix(".app")
        return name, str(installed or bundle_id), url

    def running(self, bundle_id: str) -> tuple[str, str, Any] | None:
        self._quartz.CFRunLoopRunInMode(self._quartz.kCFRunLoopDefaultMode, 0.01, False)
        running = self._appkit.NSRunningApplication
        apps = running.runningApplicationsWithBundleIdentifier_(bundle_id)
        if not apps:
            return None
        app = apps[0]
        return str(app.localizedName()), str(app.bundleIdentifier()), app.bundleURL()

    def other_names(self, bundle_id: str) -> tuple[str, ...]:
        """File names of a running application: what a person may have written in a rule."""
        running = self._appkit.NSRunningApplication
        apps = running.runningApplicationsWithBundleIdentifier_(bundle_id)
        if not apps:
            return ()
        bundle = apps[0].bundleURL()
        urls = (bundle, apps[0].executableURL())
        files = (str(u.lastPathComponent()).removesuffix(".app") for u in urls if u is not None)
        inside = () if bundle is None else self.bundle_names(bundle)
        return tuple(dict.fromkeys((*files, *inside)))

    def executable_of(self, url: Any) -> str | None:
        bundle = self._appkit.NSBundle.bundleWithURL_(url)
        executable = None if bundle is None else bundle.executableURL()
        return None if executable is None else str(executable.path())

    def identity(self, path: str) -> tuple[int, ...]:
        return file_identity(path)

    def owned(self, path: str) -> bool:
        """Whether the user owns it, and so may change its mode whenever they like."""
        user = getattr(os, "getuid", None)
        try:
            return user is None or os.lstat(path).st_uid == user()
        except OSError:
            return True

    def writable(self, path: str) -> bool:
        return os.access(path, os.W_OK)

    def bundle_names(self, url: Any) -> tuple[str, ...]:
        """The names a bundle gives itself, whether or not it is running."""
        bundle = self._appkit.NSBundle.bundleWithURL_(url)
        if bundle is None:
            return ()
        keys = ("CFBundleDisplayName", "CFBundleName", "CFBundleExecutable")
        found = (
            str(info[key])
            for info in (bundle.infoDictionary(), bundle.localizedInfoDictionary())
            if info
            for key in keys
            if info.get(key)
        )
        return tuple(dict.fromkeys(found))

    def real_path(self, path: str) -> str:
        return os.path.realpath(path)

    def home(self) -> str:
        return os.path.expanduser("~")

    def path_of(self, url: Any) -> str:
        return str(url.path())

    def launch(self, url: Any, environment: dict[str, str]) -> None:
        """Open the application bundle, which also brings an open one to the front."""
        appkit = self._appkit
        configuration = appkit.NSWorkspaceOpenConfiguration.configuration()
        configuration.setEnvironment_(environment)
        workspace = appkit.NSWorkspace.sharedWorkspace()
        workspace.openApplicationAtURL_configuration_completionHandler_(url, configuration, None)

    def windows(self) -> list[dict[str, Any]]:
        """On-screen windows, front to back, in the coordinates that clicks use."""
        quartz = self._quartz
        listed = quartz.CGWindowListCopyWindowInfo(
            quartz.kCGWindowListOptionOnScreenOnly, quartz.kCGNullWindowID
        )
        result = []
        for info in listed or []:
            bounds = info.get(quartz.kCGWindowBounds) or {}
            result.append(
                {
                    "pid": int(info[quartz.kCGWindowOwnerPID]),
                    "owner": str(info.get(quartz.kCGWindowOwnerName) or ""),
                    "layer": int(info[quartz.kCGWindowLayer]),
                    "alpha": float(info.get(quartz.kCGWindowAlpha, 1.0)),
                    # Absent without the Screen Recording permission.
                    "title": str(info.get(quartz.kCGWindowName) or ""),
                    # In points, with fractions: rounded out to hide, in to reveal.
                    "bounds": _rounded(bounds, math.floor, math.ceil),
                    "inner": _rounded(bounds, math.ceil, math.floor),
                    "placed": bool(bounds),
                }
            )
        return result

    def bundle_id_of(self, pid: int) -> str | None:
        app = self._appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        bundle_id = None if app is None else app.bundleIdentifier()
        return None if bundle_id is None else str(bundle_id)

    def visible_frame(self) -> tuple[int, int, int, int]:
        """The primary screen without menu bar and Dock: (x, y from the top, width, height)."""
        screen = self._appkit.NSScreen.screens()[0]
        full, visible = screen.frame(), screen.visibleFrame()
        # AppKit counts y from the bottom.
        top = full.size.height - (visible.origin.y + visible.size.height)
        return (
            int(visible.origin.x),
            int(top),
            int(visible.size.width),
            int(visible.size.height),
        )

    def mouse_event(self, kind: int, x: int, y: int, button: int) -> Any:
        return self._quartz.CGEventCreateMouseEvent(None, kind, (x, y), button)

    def scroll_event(self, vertical: int, horizontal: int) -> Any:
        unit = self._quartz.kCGScrollEventUnitLine
        return self._quartz.CGEventCreateScrollWheelEvent(None, unit, 2, vertical, horizontal)

    def set_click_state(self, event: Any, count: int) -> None:
        self._quartz.CGEventSetIntegerValueField(event, self._quartz.kCGMouseEventClickState, count)

    def keyboard_event(self, keycode: int, down: bool) -> Any:
        return self._quartz.CGEventCreateKeyboardEvent(None, keycode, down)

    def set_flags(self, event: Any, flags: int) -> None:
        self._quartz.CGEventSetFlags(event, flags)

    def set_unicode(self, event: Any, text: str) -> None:
        length = len(text.encode("utf-16-le")) // 2
        self._quartz.CGEventKeyboardSetUnicodeString(event, length, text)

    def front_process(self) -> tuple[str | None, str | None, int] | None:
        """(name, bundle id, pid) of one and the same application object."""
        self._quartz.CFRunLoopRunInMode(self._quartz.kCFRunLoopDefaultMode, 0.01, False)
        app = self._appkit.NSWorkspace.sharedWorkspace().frontmostApplication()
        if app is None:
            return None
        return app.localizedName(), app.bundleIdentifier(), int(app.processIdentifier())

    def process_app(self, pid: int) -> tuple[str, str | None, str | None, bool] | None:
        """(name, bundle id, bundle path, whether a person would call it an application)."""
        app = self._appkit.NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        if app is None:
            return None
        bundle_id, name, url = app.bundleIdentifier(), app.localizedName(), app.bundleURL()
        return (
            str(name or bundle_id or pid),
            None if bundle_id is None else str(bundle_id),
            None if url is None else str(url.path()),
            app.activationPolicy() != _PROHIBITED,
        )

    def bundle_path(self, bundle_id: str) -> str | None:
        """Where the running application of that id is."""
        running = self._appkit.NSRunningApplication
        apps = running.runningApplicationsWithBundleIdentifier_(bundle_id)
        url = apps[0].bundleURL() if apps else None
        return None if url is None else str(url.path())

    def ax_application(self, pid: int) -> Any:
        services = self._services
        # On the system-wide element, it holds for every element this process asks about.
        services.AXUIElementSetMessagingTimeout(
            services.AXUIElementCreateSystemWide(), AX_TIMEOUT_S
        )
        return services.AXUIElementCreateApplication(pid)

    def ax_get(self, element: Any, attribute: str) -> tuple[int, Any]:
        error, value = self._services.AXUIElementCopyAttributeValue(element, attribute, None)
        return int(error), value

    def ax_actions(self, element: Any) -> list[str]:
        error, names = self._services.AXUIElementCopyActionNames(element, None)
        return [] if error else [str(name) for name in names or ()]

    def ax_pid(self, element: Any) -> int | None:
        error, pid = self._services.AXUIElementGetPid(element, None)
        return None if error else int(pid)

    def ax_point(self, value: Any) -> tuple[float, float] | None:
        kind = self._services.kAXValueCGPointType
        found, point = self._services.AXValueGetValue(value, kind, None)
        return (float(point.x), float(point.y)) if found else None

    def ax_size(self, value: Any) -> tuple[float, float] | None:
        kind = self._services.kAXValueCGSizeType
        found, size = self._services.AXValueGetValue(value, kind, None)
        return (float(size.width), float(size.height)) if found else None

    def ax_focus(self, element: Any) -> None:
        # A failure shows: the focus is looked at again before anything is typed.
        self._services.AXUIElementSetAttributeValue(element, "AXFocused", True)

    def ax_same(self, one: Any, other: Any) -> bool:
        return bool(one == other)  # pyobjc compares these with CFEqual

    def post(self, event: Any) -> None:
        self._quartz.CGEventPost(self._quartz.kCGHIDEventTap, event)


def _rounded(
    bounds: Any, near: Callable[[float], int], far: Callable[[float], int]
) -> tuple[int, int, int, int]:
    """(left, top, width, height) in whole points, each edge rounded its own way."""
    x, y, width, height = (float(bounds.get(k, 0)) for k in ("X", "Y", "Width", "Height"))
    left, top = near(x), near(y)
    return left, top, max(far(x + width) - left, 0), max(far(y + height) - top, 0)


def _contains(bounds: tuple[int, int, int, int], x: int, y: int) -> bool:
    left, top, width, height = bounds
    return left <= x < left + width and top <= y < top + height


def _inside(path: str, folder: str) -> bool:
    return path.casefold().startswith(folder.casefold() + "/")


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


# How long one accessibility call may wait for the application.
AX_TIMEOUT_S = 1.0
# AXError values (checked against ApplicationServices by the tests).
_AX_OK, _AX_INVALID, _AX_CANNOT, _AX_UNSUPPORTED, _AX_NO_VALUE = 0, -25202, -25204, -25205, -25212
_SECURE_FIELD = "AXSecureTextField"
# Parts of the system that show inside an application's window: web content, open and save panels.
# Named one by one: any process may claim an id under these prefixes.
_SYSTEM_HELPERS = frozenset(
    [
        "com.apple.webkit.webcontent",
        "com.apple.webkit.networking",
        "com.apple.webkit.gpu",
        "com.apple.appkit.xpc.openandsavepanelservice",
    ]
)
_PROHIBITED = 2  # NSApplicationActivationPolicy of what is not an application to a person
_SILENT = "O app não respondeu à leitura de acessibilidade."
_PRESSABLE = frozenset(
    [
        "AXButton",
        "AXCheckBox",
        "AXRadioButton",
        "AXPopUpButton",
        "AXMenuButton",
        "AXMenuItem",
        "AXLink",
        "AXTextField",
        "AXTextArea",
        "AXSecureTextField",
        "AXComboBox",
        "AXSlider",
        "AXIncrementor",
        "AXDisclosureTriangle",
        "AXColorWell",
        "AXDateField",
        "AXCell",
        "AXRow",
    ]
)


class MacElements:
    """The accessibility tree of the front application."""

    def __init__(self, native: Any) -> None:
        self._native = native

    def front(self) -> tuple[AppInfo, object]:
        if not self._native.is_trusted():
            raise ComputerUnavailable(ACCESSIBILITY_HELP)
        found = self._native.front_process()
        if found is None or not (found[0] or found[1]):
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        name, bundle_id, pid = found
        bundle_id = None if bundle_id is None else str(bundle_id)
        return AppInfo(str(name or bundle_id), bundle_id), pid

    def root(self, target: object) -> object:
        return self._native.ax_application(target)

    def _get(self, handle: object, attribute: str, *, strict: bool = False) -> Any:
        """``None`` for what there is none of; ``strict``: a failure is not taken for that."""
        error, value = self._native.ax_get(handle, attribute)
        if error == _AX_OK:
            return value
        if error == _AX_CANNOT:
            raise ComputerUnavailable(_SILENT)
        if error == _AX_INVALID or (strict and error not in (_AX_NO_VALUE, _AX_UNSUPPORTED)):
            raise ElementGone(attribute)
        return None

    def _kind(self, handle: object) -> tuple[str, bool]:
        """Role, and whether it is a password field."""
        role = self._get(handle, "AXRole", strict=True)
        if not role:
            raise ElementGone("AXRole")
        # Strict: what cannot be told from a password field is not read at all.
        secure = _SECURE_FIELD in (role, self._get(handle, "AXSubrole", strict=True))
        return str(role), secure

    def foreign(
        self, app: AppInfo, denied: Callable[[AppInfo], bool]
    ) -> Callable[[int | None], bool]:
        """A process is another application if the system lists it as one (in the Dock or as an
        agent) and it is neither a known part of the system nor a part of ``app``. What a deny
        rule covers is left out whatever it is."""
        own = app.target.casefold()
        known: dict[int, bool] = {}

        def judge(pid: int) -> bool:
            found = self._native.process_app(pid)
            if found is None:
                return False
            name, bundle_id, path, regular = found
            identity = (bundle_id or name).casefold()
            if identity == own:
                return False
            aliases = () if bundle_id is None else self._native.other_names(bundle_id)
            if denied(AppInfo(name, bundle_id, aliases=tuple(aliases))):
                return True
            # Background processes, web content ones among them, are not applications.
            if not regular or identity in _SYSTEM_HELPERS:
                return False
            # An id under the application's own is anyone's to claim: its place is not.
            return not (identity.startswith(f"{own}.") and self._inside_bundle(path, app))

        def other(pid: int | None) -> bool:
            if pid is None:
                return False
            if pid not in known:
                known[pid] = judge(pid)
            return known[pid]

        return other

    def _inside_bundle(self, path: str | None, app: AppInfo) -> bool:
        bundle = None if app.bundle_id is None else self._native.bundle_path(app.bundle_id)
        if path is None or bundle is None:
            return False
        return _inside(self._native.real_path(path), self._native.real_path(bundle))

    def owner(self, handle: object) -> int | None:
        pid: int | None = self._native.ax_pid(handle)
        return pid

    def secure(self, handle: object) -> bool:
        return self._kind(handle)[1]

    def read(self, handle: object) -> Element:
        role, secure = self._kind(handle)
        names = ("AXTitle", "AXDescription", "AXPlaceholderValue")
        name = next(filter(None, (self._get(handle, key) for key in names)), "")
        value = ""
        if not secure:  # never even asked for: the system gives one bullet per character
            found = self._get(handle, "AXValue")
            if isinstance(found, bool):
                found = int(found)
            if isinstance(found, str | int | float):
                value = str(found)
        states = [
            state
            for key, when, state in (
                ("AXEnabled", False, "desativado"),
                ("AXFocused", True, "focado"),
                ("AXSelected", True, "selecionado"),
                ("AXExpanded", True, "expandido"),
            )
            if self._get(handle, key) == when
        ]
        return Element(
            role,
            str(name),
            value,
            states=tuple(states),
            bounds=self._bounds(handle),
            secure=secure,
            actionable=role in _PRESSABLE or "AXPress" in self._native.ax_actions(handle),
            owner=self._native.ax_pid(handle),
        )

    def _bounds(self, handle: object) -> tuple[int, int, int, int] | None:
        position, size = self._get(handle, "AXPosition"), self._get(handle, "AXSize")
        if position is None or size is None:
            return None
        point, extent = self._native.ax_point(position), self._native.ax_size(size)
        if point is None or extent is None or not all(map(math.isfinite, (*point, *extent))):
            return None  # an application can report anything
        return round(point[0]), round(point[1]), round(extent[0]), round(extent[1])

    def children(self, handle: object, limit: int, deadline: float) -> Sequence[object]:
        # Cut before anything else is asked: there may be any number of them.
        found = list((self._get(handle, "AXChildren") or ())[: limit + 1])  # one may be left out
        if not found or not self._is_application(handle):
            return found[:limit]
        # The menu bar: its Apple menu names other applications and their documents, and no click
        # reaches it anyway.
        kept: list[object] = []
        for child in found:
            if len(kept) >= limit or time.monotonic() >= deadline:
                break
            try:
                if self._get(child, "AXRole") == "AXMenuBar":
                    continue
            except ElementGone:
                pass  # one that vanished: reading it will tell, and be noted
            kept.append(child)
        return kept

    def _is_application(self, handle: object) -> bool:
        """The application element itself, not one that merely says it is one."""
        if self._get(handle, "AXRole") != "AXApplication":
            return False
        pid = self._native.ax_pid(handle)
        return pid is not None and self.same(handle, self._native.ax_application(pid))

    def focused(self, root: object) -> object | None:
        """``None`` only if the application says nothing has the focus; else it raises."""
        error, found = self._native.ax_get(root, "AXFocusedUIElement")
        if error == _AX_NO_VALUE:
            return None
        if error == _AX_CANNOT:
            raise ComputerUnavailable(_SILENT)
        if error != _AX_OK:
            raise ElementGone("AXFocusedUIElement")
        element: object | None = found
        return element

    def same(self, one: object, other: object) -> bool:
        return bool(self._native.ax_same(one, other))

    def focus(self, handle: object) -> None:
        self._native.ax_focus(handle)


class MacBackend:
    exact_capture = False
    threaded_lookups = False
    always_ask = _ALWAYS_ASK
    elements: ElementSource | None = None

    def __init__(self, native: Any = None) -> None:
        self._native: Any = native if native is not None else PyObjCNative()
        self.elements = MacElements(self._native)

    def frontmost_app(self) -> AppInfo:
        name, bundle_id = self._native.frontmost_application()
        if not (name or bundle_id):
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        return self._app(str(name or bundle_id), None if bundle_id is None else str(bundle_id))

    def _app(self, name: str, bundle_id: str | None) -> AppInfo:
        aliases = () if bundle_id is None else self._native.other_names(bundle_id)
        return AppInfo(name, bundle_id, aliases=tuple(aliases))

    def accessibility_granted(self) -> bool:
        return bool(self._native.is_trusted())

    def screen_size(self) -> tuple[int, int]:
        width, height = self._native.display_size()
        return width, height

    def window_owner_at(self, x: int, y: int) -> str | None:
        if not _contains(self._native.visible_frame(), x, y):
            return "Dock/menu bar"
        width, height = self._native.display_size()
        for window in self._native.windows():
            bounds, layer = window["bounds"], window["layer"]
            if window["alpha"] <= 0 or layer >= _CURSOR_LAYER or not _contains(bounds, x, y):
                continue
            # The system keeps invisible full-screen layers above the apps (the Dock's is one).
            full_screen = _contains(bounds, 0, 0) and _contains(bounds, width - 1, height - 1)
            if layer > 0 and full_screen:
                continue
            return self._native.bundle_id_of(window["pid"]) or str(window["owner"])
        return None

    def screen_windows(self) -> list[ScreenWindow]:
        width, height = self._native.display_size()
        found = []
        for window in self._native.windows():
            bounds, layer = window["bounds"], window["layer"]
            if window["alpha"] <= 0 or layer >= _CURSOR_LAYER:
                continue
            owner = self._native.bundle_id_of(window["pid"]) or str(window["owner"])
            if not window.get("placed", True):
                found.append(ScreenWindow(owner, None))
                continue
            full_screen = _contains(bounds, 0, 0) and _contains(bounds, width - 1, height - 1)
            # Only these are known to be invisible: anyone else's full screen layer is hidden.
            unseen = layer > 0 and full_screen and window["owner"] in ("Dock", "Window Server")
            if unseen or bounds[2] <= 0 or bounds[3] <= 0:
                continue
            # A translucent window shows what is behind it, so it never counts as the app's.
            inner = window.get("inner", bounds)
            shows = None if inner == bounds else (inner,)
            owner = owner if window["alpha"] >= 1 else None
            found.append(ScreenWindow(owner, bounds, shows=shows))
        return found

    def list_windows(self) -> list[WindowInfo]:
        found = []
        for window in self._native.windows():
            # Layer 0 is where application windows live: no menu bar, Dock or overlays.
            if window["layer"] != 0 or window["alpha"] <= 0:
                continue
            app = self._app(str(window["owner"]), self._native.bundle_id_of(window["pid"]))
            found.append(WindowInfo(app, str(window["title"])))
        return found

    def is_system_shortcut(self, key: str, modifiers: Sequence[str] = ()) -> bool:
        return matches_shortcut(_SYSTEM_SHORTCUTS, key, modifiers)

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        validate_button(button)
        self._require_accessibility()
        down, up, number = _MOUSE[button]
        for count in (1, 2) if double else (1,):
            for kind in (down, up):
                event = self._native.mouse_event(kind, x, y, number)
                self._native.set_flags(event, 0)  # not what the person happens to hold down
                self._native.set_click_state(event, count)
                self._native.post(event)

    def resolve_app(self, identifier: str) -> Resolved:
        return self._installed(self._native.application, identifier, "encontrado")

    def running_app(self, identifier: str) -> Resolved:
        return self._installed(self._native.running, identifier, "está aberto")

    def launch_app(self, resolved: Resolved) -> None:
        self._open_approved(resolved)

    def focus_app(self, resolved: Resolved) -> None:
        # Opening the bundle of one that has quit would start it: focusing never does.
        app = resolved.app
        if self._native.running(app.target) is None:
            raise ComputerUnavailable(f"O app {app.name} não está mais aberto.")
        self._open_approved(resolved)

    def _open_approved(self, resolved: Resolved) -> None:
        url, approved = cast("tuple[Any, object]", resolved.handle)
        try:
            unchanged = self._bundle(url)[1] == approved
        except (OSError, ValueError):
            unchanged = False
        if not unchanged:
            raise ComputerUnavailable(f"O app {resolved.app.name} mudou depois da aprovação.")
        self._native.launch(url, launch_environment(os.environ, LAUNCH_ENVIRONMENT))

    def _bundle(self, url: Any) -> tuple[tuple[str, str], object]:
        """(real paths of the bundle and its executable, their identity).

        The code signature is not part of it: reading it takes the Security framework, which the
        bindings in use do not include.
        """
        real = self._native.real_path(self._native.path_of(url))
        executable = self._native.executable_of(url)
        if executable is None:
            raise ValueError("o pacote do app não tem executável")
        files = (real, self._native.real_path(executable))
        identity = tuple((file, self._native.identity(file)) for file in files)
        return files, identity

    def _installed(
        self, find: Callable[[str], tuple[str, str, Any] | None], identifier: str, state: str
    ) -> Resolved:
        if not _BUNDLE_ID.fullmatch(identifier):
            raise ValueError("no macOS, use o bundle id do app (ex.: com.apple.TextEdit)")
        found = find(identifier)
        if found is None:
            raise ValueError(f"app não {state}: {identifier}")
        name, bundle_id, url = found
        path = self._native.path_of(url)
        files, identity = self._bundle(url)
        reasons = [self._location(path, files[0])]
        if self._user_controls(files):
            reasons.append("Sua conta pode alterar este app sem senha: confira o caminho.")
        app = self._app(name, bundle_id)
        aliases = tuple(dict.fromkeys((*app.aliases, *self._native.bundle_names(url))))
        return Resolved(
            AppInfo(name, bundle_id, aliases=aliases),
            path=path,
            handle=(url, identity),
            ask_reason=" ".join(filter(None, reasons)) or None,
            files=files,
        )

    def _user_controls(self, files: Sequence[str]) -> bool:
        """Writable as they are, or owned: the files and every folder above that is not the
        system's own."""
        if any(self._native.writable(file) for file in files):
            return True
        above = (str(folder) for file in files for folder in PurePosixPath(file).parents)
        places = [*files, *(folder for folder in above if folder not in _STANDARD_DIRS)]
        return any(self._native.owned(place) for place in places)

    def _location(self, path: str, real: str) -> str | None:
        """Why a person has to look at where this bundle is; raises if it is never launched."""
        own = posixpath.join(self._native.home(), "Applications")
        reason = None
        for place in map(posixpath.normpath, (path, real)):
            if any(_inside(place, folder) for folder in _APP_DIRS):
                continue
            if not _inside(place, own):
                raise ValueError("o app está fora das pastas padrão de aplicativos")
            reason = "O app está na sua pasta Aplicativos, que pode ser alterada: confira."
        return reason

    def move(self, x: int, y: int) -> None:
        self._require_accessibility()
        self._pointer(_MOVED, x, y)

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        validate_direction(direction)
        self.move(x, y)  # the wheel turns whatever is under the pointer
        vertical, horizontal = _WHEEL[direction]
        event = self._native.scroll_event(vertical * amount, horizontal * amount)
        self._native.set_flags(event, 0)  # ctrl held by the person would zoom the screen
        self._native.post(event)

    def drag(
        self,
        path: Sequence[tuple[int, int]],
        duration: float,
        check: Callable[[tuple[int, int]], None] = lambda point: None,
    ) -> None:
        self._require_accessibility()
        down, up, _ = _MOUSE["left"]

        def press(point: tuple[int, int]) -> None:
            self._pointer(_MOVED, *point)
            self._pointer(down, *point)

        perform_drag(
            path,
            duration,
            check=check,
            press=press,
            move=lambda point: self._pointer(_DRAGGED, *point),
            release=lambda point: self._pointer(up, *point),
        )

    def check_text(self, text: str) -> None:
        """Every character can be typed here."""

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

    def _pointer(self, kind: int, x: int, y: int) -> None:
        event = self._native.mouse_event(kind, x, y, 0)
        self._native.set_flags(event, 0)
        self._native.post(event)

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
