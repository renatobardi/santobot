"""Linux input backend for X11: ``ctypes`` over the system's libX11 and libXtst (XTest).

``X11Native`` is the only code that calls the libraries, so tests inject fake ones and nothing is
ever sent. Wayland has no equivalent open to any client, so it is refused.
"""

from __future__ import annotations

import contextlib
import ctypes
import functools
import os
import posixpath
import re
import shlex
import shutil
import stat
import subprocess
import threading
import time
import unicodedata
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from santobot.computer.backend import (
    APP_ID,
    SPECIAL_KEYS,
    AppInfo,
    ComputerUnavailable,
    ElementSource,
    LaunchRefused,
    Resolved,
    ScreenWindow,
    WindowInfo,
    file_identity,
    launch_environment,
    matches_shortcut,
    perform_drag,
    screen_window,
    validate_button,
    validate_direction,
    validate_key,
    validate_text,
)

WAYLAND_UNSUPPORTED = (
    "Wayland: não suportado. O controle de tela no Linux exige uma sessão X11 (Xorg)."
)
_NO_SESSION = "Sem sessão X11 (DISPLAY vazio): o controle de tela no Linux exige X11."
_NO_LIBRARIES = (
    "Bibliotecas libX11.so.6 e libXtst.so.6 não encontradas: instale-as para controlar a tela "
    "numa sessão X11."
)

_Window = _Atom = _KeySym = ctypes.c_ulong
_Display = ctypes.c_void_p
_int, _uint, _bool, _keycode = ctypes.c_int, ctypes.c_uint, ctypes.c_int, ctypes.c_ubyte
_ref = ctypes.c_void_p  # anything passed by reference
_ErrorHandler = ctypes.CFUNCTYPE(_int, ctypes.c_void_p, ctypes.c_void_p)

# name -> (result, arguments)
_X11: dict[str, tuple[Any, list[Any]]] = {
    "XOpenDisplay": (_Display, [ctypes.c_char_p]),
    "XSetErrorHandler": (ctypes.c_void_p, [_ErrorHandler]),
    "XSetIOErrorHandler": (ctypes.c_void_p, [ctypes.c_void_p]),
    "XCloseDisplay": (_int, [_Display]),
    "XDefaultRootWindow": (_Window, [_Display]),
    "XDefaultScreen": (_int, [_Display]),
    "XSync": (_int, [_Display, _bool]),
    "XFree": (_int, [ctypes.c_void_p]),
    "XInternAtom": (_Atom, [_Display, ctypes.c_char_p, _bool]),
    "XGetWindowProperty": (
        _int,
        [_Display, _Window, _Atom, ctypes.c_long, ctypes.c_long, _bool, _Atom, *[_ref] * 5],
    ),
    "XGetWindowAttributes": (_int, [_Display, _Window, _ref]),
    "XQueryTree": (_int, [_Display, _Window, *[_ref] * 4]),
    "XTranslateCoordinates": (_bool, [_Display, _Window, _Window, _int, _int, *[_ref] * 3]),
    "XSendEvent": (_int, [_Display, _Window, _bool, ctypes.c_long, _ref]),
    "XStringToKeysym": (_KeySym, [ctypes.c_char_p]),
    "XKeysymToKeycode": (_keycode, [_Display, _KeySym]),
    "XkbKeycodeToKeysym": (_KeySym, [_Display, _keycode, _int, _int]),
    "XQueryKeymap": (_int, [_Display, _ref]),
    "XkbGetState": (_int, [_Display, _uint, _ref]),
    "XDisplayKeycodes": (_int, [_Display, _ref, _ref]),
    "XGetKeyboardMapping": (ctypes.c_void_p, [_Display, _keycode, _int, _ref]),
    "XChangeKeyboardMapping": (_int, [_Display, _int, _int, ctypes.POINTER(_KeySym), _int]),
}
_XEXT: dict[str, tuple[Any, list[Any]]] = {
    "XShapeQueryExtension": (_bool, [_Display, _ref, _ref]),
    "XShapeQueryExtents": (_int, [_Display, _Window, *[_ref] * 10]),
}
_XTST: dict[str, tuple[Any, list[Any]]] = {
    "XTestQueryExtension": (_bool, [_Display, *[_ref] * 4]),
    "XTestFakeMotionEvent": (_int, [_Display, _int, _int, _int, ctypes.c_ulong]),
    "XTestFakeButtonEvent": (_int, [_Display, _uint, _bool, ctypes.c_ulong]),
    "XTestFakeKeyEvent": (_int, [_Display, _uint, _bool, ctypes.c_ulong]),
}

_CLIENT_MESSAGE = 33
_WM_REQUEST_MASK = (1 << 20) | (1 << 19)  # substructure redirect and notify
_FROM_PAGER = 2  # window managers honour activation requests that say so
_XKB_CORE_KEYBOARD = 0x100
_LOCK_MASK = 2
_MAX_DESCENDANTS = 64
_OPAQUE = 0xFFFFFFFF  # _NET_WM_WINDOW_OPACITY of a window that is not faded
_LOCK_TIMEOUT_S = 3.0
_MENU_KEYSYMS = ("Alt_L", "Alt_R", "Meta_L", "Meta_R", "Super_L", "Super_R", "Hyper_L", "Hyper_R")
_MAX_TOPLEVEL = 2048
_INPUT_OUTPUT, _IS_VIEWABLE = 1, 2
LAUNCH_ENVIRONMENT = (
    "HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "TZ", "LANG", "LANGUAGE", "LC_*",
    "DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS", "DESKTOP_SESSION", "XDG_RUNTIME_DIR",
    "XDG_SESSION_TYPE", "XDG_SESSION_ID", "XDG_SESSION_DESKTOP", "XDG_CURRENT_DESKTOP",
    "XDG_DATA_DIRS", "XDG_DATA_HOME", "XDG_CONFIG_DIRS", "XDG_CONFIG_HOME", "XDG_CACHE_HOME",
)  # fmt: skip
_HELD_KEYSYMS = (
    "Shift_L", "Shift_R", "Control_L", "Control_R", "Alt_L", "Alt_R", "Meta_L", "Meta_R",
    "Super_L", "Super_R", "Hyper_L", "Hyper_R", "ISO_Level3_Shift", "Mode_switch",
)  # fmt: skip
_MAX_ENTRY_BYTES = 512 * 1024
_DISPLAY_LOST = "A conexão com o servidor X11 caiu: reinicie o SantoBot."

# Module level, so that Xlib never holds a callback that was freed.
_IOErrorHandler = ctypes.CFUNCTYPE(_int, ctypes.c_void_p)
_IOExitHandler = ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)
_lost: set[int] = set()  # displays whose connection is gone
# Xlib's default handler ends the process, and windows vanish between two calls.
_on_error = _ErrorHandler(lambda display, event: 0)
_on_io_error = _IOErrorHandler(lambda display: 0)
_on_io_exit = _IOExitHandler(lambda display, data: _lost.add(display))


class _ClientMessage(ctypes.Structure):
    _fields_ = (
        ("type", _int),
        ("serial", ctypes.c_ulong),
        ("send_event", _bool),
        ("display", _Display),
        ("window", _Window),
        ("message_type", _Atom),
        ("format", _int),
        ("data", ctypes.c_long * 5),
    )


class _WindowAttributes(ctypes.Structure):  # XWindowAttributes, in full
    _fields_ = (
        ("x", _int),
        ("y", _int),
        ("width", _int),
        ("height", _int),
        ("border_width", _int),
        ("depth", _int),
        ("visual", ctypes.c_void_p),
        ("root", _Window),
        ("window_class", _int),
        ("bit_gravity", _int),
        ("win_gravity", _int),
        ("backing_store", _int),
        ("backing_planes", ctypes.c_ulong),
        ("backing_pixel", ctypes.c_ulong),
        ("save_under", _bool),
        ("colormap", ctypes.c_ulong),
        ("map_installed", _bool),
        ("map_state", _int),
        ("all_event_masks", ctypes.c_long),
        ("your_event_mask", ctypes.c_long),
        ("do_not_propagate_mask", ctypes.c_long),
        ("override_redirect", _bool),
        ("screen", ctypes.c_void_p),
    )


class _Event(ctypes.Union):
    _fields_ = (("client", _ClientMessage), ("pad", ctypes.c_long * 24))  # sizeof(XEvent)


@dataclass(frozen=True)
class Stacked:
    window: int  # child of the root: the window manager's frame, where there is one
    bounds: tuple[int, int, int, int] | None
    inner: tuple[int, int, int, int] | None = None  # without client side shadows
    see_through: bool = False  # it has an alpha channel
    opaque: tuple[tuple[int, int, int, int], ...] = ()  # where the application says it has none


def _cut(part: tuple[int, ...], area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    left, top = max(part[0], area[0]), max(part[1], area[1])
    right = min(part[0] + part[2], area[0] + area[2])
    bottom = min(part[1] + part[3], area[1] + area[3])
    return left, top, max(right - left, 0), max(bottom - top, 0)


def _declare(library: Any, signatures: dict[str, tuple[Any, list[Any]]]) -> Any:
    for name, (result, arguments) in signatures.items():
        function = getattr(library, name)
        function.restype, function.argtypes = result, arguments
    return library


class X11Native:
    """The real system calls. One connection, used by one thread at a time."""

    def __init__(
        self,
        *,
        env: Mapping[str, str] = os.environ,
        load: Callable[[str], Any] = ctypes.CDLL,
        proc: str = "/proc",
    ) -> None:
        # XWayland also sets DISPLAY, and would only reach a few of the windows: check first.
        if env.get("XDG_SESSION_TYPE", "").lower() == "wayland" or env.get("WAYLAND_DISPLAY"):
            raise ComputerUnavailable(WAYLAND_UNSUPPORTED)
        if not env.get("DISPLAY"):
            raise ComputerUnavailable(_NO_SESSION)
        try:
            self._x11 = _declare(load("libX11.so.6"), _X11)
            self._xtst = _declare(load("libXtst.so.6"), _XTST)
        except OSError as error:
            raise ComputerUnavailable(_NO_LIBRARIES) from error
        # libXext comes with libXtst; without it every window counts as possibly shaped.
        self._xext = None
        with contextlib.suppress(OSError, AttributeError):
            self._xext = _declare(load("libXext.so.6"), _XEXT)
        self._proc = proc
        self._lock = threading.RLock()
        self._x11.XSetErrorHandler(_on_error)
        self._x11.XSetIOErrorHandler(_on_io_error)
        self._display = self._x11.XOpenDisplay(env["DISPLAY"].encode())
        if not self._display:
            raise ComputerUnavailable("Não foi possível conectar ao servidor X11.")
        _lost.discard(self._display)
        # libX11 1.7 and later: without it a lost connection ends the process.
        with contextlib.suppress(AttributeError):
            set_exit_handler = self._x11.XSetIOErrorExitHandler
            set_exit_handler.restype = None
            set_exit_handler.argtypes = [_Display, _IOExitHandler, ctypes.c_void_p]
            set_exit_handler(self._display, _on_io_exit, None)
        unused = [_int(), _int(), _int(), _int()]
        if not self._xtst.XTestQueryExtension(self._display, *map(ctypes.byref, unused)):
            raise ComputerUnavailable("O servidor X11 não tem a extensão XTEST.")
        self._root = self._x11.XDefaultRootWindow(self._display)
        self._screen = self._x11.XDefaultScreen(self._display)

    @contextlib.contextmanager
    def _locked(self) -> Iterator[Any]:
        # A call may be stuck in the server (another client holds a grab): do not queue behind it.
        if not self._lock.acquire(timeout=_LOCK_TIMEOUT_S):
            raise ComputerUnavailable("O servidor X11 não respondeu a tempo.")
        try:
            # Again each time: the handler is global and screen capture installs its own.
            self._check_alive()
            self._x11.XSetErrorHandler(_on_error)
            yield self._display
            self._check_alive()
        finally:
            self._lock.release()

    def _check_alive(self) -> None:
        if self._display is None or self._display in _lost:
            raise ComputerUnavailable(_DISPLAY_LOST)

    def close(self) -> None:
        with self._lock:
            # A lost connection cannot be closed: Xlib would try to write to it.
            if self._display is not None and self._display not in _lost:
                self._x11.XCloseDisplay(self._display)
            self._display = None

    def release_modifiers(self) -> None:
        """Let go of every modifier the person holds: ours are pressed one by one.

        Super or Alt released with nothing in between opens the overview or a menu, so a key
        that does nothing is tapped first, while it is still down. With no such key on the
        keyboard the modifiers are simply released.
        """
        with self._locked() as display:
            keys = (ctypes.c_ubyte * 32)()  # one bit per keycode
            self._x11.XQueryKeymap(display, ctypes.byref(keys))
            codes = {
                name: self._x11.XKeysymToKeycode(display, self._x11.XStringToKeysym(name.encode()))
                for name in _HELD_KEYSYMS
            }
            held = sorted(
                {code for code in codes.values() if code and keys[code // 8] & (1 << code % 8)}
            )
            menu = any(codes[name] in held for name in _MENU_KEYSYMS)
            if menu and (mask := self.spare_keycode()):
                self._xtst.XTestFakeKeyEvent(display, mask, True, 0)
                self._xtst.XTestFakeKeyEvent(display, mask, False, 0)
            for code in held:
                self._xtst.XTestFakeKeyEvent(display, code, False, 0)
            self._x11.XSync(display, False)

    def stacked(self) -> list[Stacked]:
        """Windows that show, front to back, with their bounds on the screen."""
        with self._locked() as display:
            children = self._tree(self._root)
            if len(children) > _MAX_TOPLEVEL:
                raise ComputerUnavailable("Há janelas demais para saber o que está na tela.")
            found: list[Stacked] = []
            for window in reversed(children):  # listed bottom to top
                attributes = self._attributes(display, window)
                if attributes is None:
                    found.append(Stacked(window, None))
                elif (
                    attributes.map_state == _IS_VIEWABLE
                    and attributes.window_class == _INPUT_OUTPUT
                ):
                    found.append(self._surface(display, window, attributes))
            return found

    def _attributes(self, display: Any, window: int) -> _WindowAttributes | None:
        attributes = _WindowAttributes()
        read = self._x11.XGetWindowAttributes(display, window, ctypes.byref(attributes))
        return attributes if read else None

    def _surface(self, display: Any, window: int, frame: _WindowAttributes) -> Stacked:
        border = 2 * frame.border_width
        bounds = (frame.x, frame.y, frame.width + border, frame.height + border)
        client = self._client(window)
        attributes = frame if client == window else self._attributes(display, client)
        if attributes is None:
            return Stacked(window, None)
        both = dict.fromkeys((window, client))  # the frame and what it frames
        # Faded as a whole, or cut to a shape: no part of it is surely opaque.
        uncertain = any(self._faded(w) or self._shaped(display, w) for w in both)
        see_through = uncertain or 32 in (frame.depth, attributes.depth)
        extents = self._numbers(client, "_GTK_FRAME_EXTENTS")
        region = [] if uncertain else self._numbers(client, "_NET_WM_OPAQUE_REGION")
        if not extents and not region:
            return Stacked(window, bounds, see_through=see_through)
        x, y, child = _int(), _int(), _Window()  # where the client is on the screen
        references = map(ctypes.byref, (x, y, child))
        self._x11.XTranslateCoordinates(display, client, self._root, 0, 0, *references)
        inner = None
        if len(extents) == 4:
            left, right, top, bottom = extents
            width, height = attributes.width - left - right, attributes.height - top - bottom
            inner = (x.value + left, y.value + top, max(width, 0), max(height, 0))
        opaque = tuple(
            _cut((x.value + dx, y.value + dy, width, height), inner or bounds)
            for dx, dy, width, height in zip(*[iter(region)] * 4, strict=False)
        )
        return Stacked(window, bounds, inner, see_through, opaque)

    def _faded(self, window: int) -> bool:
        opacity = self._numbers(window, "_NET_WM_WINDOW_OPACITY")
        return bool(opacity) and opacity[0] & _OPAQUE != _OPAQUE

    def _shaped(self, display: Any, window: int) -> bool:
        """Whether the window may be other than a rectangle: ``True`` if that cannot be told."""
        if self._xext is None:
            return True
        unused = [_int(), _int()]
        if not self._xext.XShapeQueryExtension(display, *map(ctypes.byref, unused)):
            return False  # no shapes on this server
        bounding, clip = _int(), _int()
        places = [_int(), _int(), _uint(), _uint(), _int(), _int(), _uint(), _uint()]
        references = (bounding, *places[:4], clip, *places[4:])
        read = self._xext.XShapeQueryExtents(display, window, *map(ctypes.byref, references))
        return not read or bool(bounding.value)

    def screen_size(self) -> tuple[int, int]:
        """Asked of the server each time: Xlib's own figures are those of the start."""
        with self._locked() as display:
            attributes = _WindowAttributes()
            if not self._x11.XGetWindowAttributes(display, self._root, ctypes.byref(attributes)):
                raise ComputerUnavailable("Não foi possível ler o tamanho da tela.")
            return attributes.width, attributes.height

    def motion(self, x: int, y: int) -> None:
        with self._locked() as display:
            self._xtst.XTestFakeMotionEvent(display, self._screen, x, y, 0)
            self._x11.XSync(display, False)

    def button(self, number: int, down: bool) -> None:
        with self._locked() as display:
            self._xtst.XTestFakeButtonEvent(display, number, down, 0)
            self._x11.XSync(display, False)

    def key(self, keycode: int, down: bool) -> None:
        with self._locked() as display:
            self._xtst.XTestFakeKeyEvent(display, keycode, down, 0)
            self._x11.XSync(display, False)

    def keysym(self, name: str) -> int:
        return int(self._x11.XStringToKeysym(name.encode()))

    def keycode(self, keysym: int) -> int:
        with self._locked() as display:
            return int(self._x11.XKeysymToKeycode(display, keysym))

    def _state(self, display: Any) -> ctypes.Array[ctypes.c_ubyte]:
        state = (ctypes.c_ubyte * 32)()  # XkbStateRec: group first, modifiers at byte 6
        self._x11.XkbGetState(display, _XKB_CORE_KEYBOARD, ctypes.byref(state))
        return state

    def keysym_at(self, keycode: int, level: int) -> int:
        """What the key produces in the layout in use, without and with shift."""
        with self._locked() as display:
            group = self._state(display)[0]
            return int(self._x11.XkbKeycodeToKeysym(display, keycode, group, level))

    def caps_lock(self) -> bool:
        with self._locked() as display:
            return bool(self._state(display)[6] & _LOCK_MASK)

    def spare_keycode(self) -> int | None:
        """A key that produces nothing, free to be borrowed for one character."""
        with self._locked() as display:
            low, high, per = _int(), _int(), _int()
            self._x11.XDisplayKeycodes(display, ctypes.byref(low), ctypes.byref(high))
            count = high.value - low.value + 1
            data = self._x11.XGetKeyboardMapping(display, low.value, count, ctypes.byref(per))
            if not data:
                return None
            try:
                symbols = ctypes.cast(data, ctypes.POINTER(_KeySym))[: count * per.value]
            finally:
                self._x11.XFree(data)
            for index in reversed(range(count)):
                if not any(symbols[index * per.value : (index + 1) * per.value]):
                    return low.value + index
            return None

    def remap(self, keycode: int, keysym: int) -> None:
        with self._locked() as display:
            symbols = (_KeySym * 2)(keysym, keysym)
            self._x11.XChangeKeyboardMapping(display, keycode, 2, symbols, 1)
            self._x11.XSync(display, False)

    def _atom(self, display: Any, name: str) -> int:
        return int(self._x11.XInternAtom(display, name.encode(), False))

    def _property(self, window: int, name: str) -> list[int] | bytes | None:
        with self._locked() as display:
            kind, size, count, after = _Atom(), _int(), ctypes.c_ulong(), ctypes.c_ulong()
            data = ctypes.c_void_p()
            status = self._x11.XGetWindowProperty(
                display,
                window,
                self._atom(display, name),
                0,
                65536,
                False,
                0,  # any type
                *map(ctypes.byref, (kind, size, count, after, data)),
            )
            if status != 0 or not data.value:
                return None
            try:
                if size.value == 32:  # delivered as an array of C longs
                    return ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[: count.value]
                return ctypes.string_at(data.value, count.value) if size.value == 8 else None
            finally:
                self._x11.XFree(data)

    def _numbers(self, window: int, name: str) -> list[int]:
        value = self._property(window, name)
        return value if isinstance(value, list) else []

    def active_window(self) -> int:
        return next(iter(self._numbers(self._root, "_NET_ACTIVE_WINDOW")), 0)

    def clients(self) -> list[int]:
        return self._numbers(self._root, "_NET_CLIENT_LIST")

    def title(self, window: int) -> str:
        for name in ("_NET_WM_NAME", "WM_NAME"):
            value = self._property(window, name)
            if isinstance(value, bytes):
                return value.decode("utf-8", "replace")
        return ""

    def window_at(self, x: int, y: int) -> int:
        """Child of the root window on top at the point; 0 is the desktop itself."""
        with self._locked() as display:
            to_x, to_y, child = _int(), _int(), _Window()
            self._x11.XTranslateCoordinates(
                display, self._root, self._root, x, y, *map(ctypes.byref, (to_x, to_y, child))
            )
            return child.value

    def _children(self, window: int) -> list[int]:
        # Any program may create windows by the thousand.
        return self._tree(window)[:_MAX_DESCENDANTS]

    def _tree(self, window: int) -> list[int]:
        with self._locked() as display:
            root, parent, count = _Window(), _Window(), _uint()
            data = ctypes.c_void_p()
            references = map(ctypes.byref, (root, parent, data, count))
            if not self._x11.XQueryTree(display, window, *references) or not data.value:
                return []
            try:
                return ctypes.cast(data, ctypes.POINTER(_Window))[: count.value]
            finally:
                self._x11.XFree(data)

    def _client(self, window: int) -> int:
        """The application window in ``window``, past the window manager's frame."""
        pending = [window]
        for candidate in pending:  # grows while it is walked: breadth first
            if self._property(candidate, "WM_STATE") is not None:  # ICCCM: the client window
                return candidate
            if len(pending) < _MAX_DESCENDANTS:
                pending += self._children(candidate)[: _MAX_DESCENDANTS - len(pending)]
        return window

    def pid_of(self, window: int) -> int | None:
        """Process of the application window in ``window``."""
        if not window:
            return None
        return next(iter(self._numbers(self._client(window), "_NET_WM_PID")), None)

    def process_name(self, pid: int | None) -> str | None:
        if pid is None:
            return None
        try:
            executable = os.readlink(f"{self._proc}/{pid}/exe")
        except OSError:
            return None
        return os.path.basename(executable.removesuffix(" (deleted)"))

    def activate(self, window: int) -> None:
        with self._locked() as display:
            event = _Event()
            message = event.client
            message.type, message.format, message.window = _CLIENT_MESSAGE, 32, window
            message.message_type = self._atom(display, "_NET_ACTIVE_WINDOW")
            message.data[0] = _FROM_PAGER
            self._x11.XSendEvent(display, self._root, False, _WM_REQUEST_MASK, ctypes.byref(event))
            self._x11.XSync(display, False)


# Window switching, launchers, window menu, and everything on Super or Ctrl+Alt.
_SYSTEM_SHORTCUTS = tuple(
    (frozenset({modifier}), key)
    for modifier, keys in (("alt", ("tab", "escape", "space", "f1", "f2")), ("ctrl", ("escape",)))
    for key in keys
)
_KEY_NAMES = {
    "enter": "Return", "tab": "Tab", "escape": "Escape", "backspace": "BackSpace",
    "delete": "Delete", "space": "space", "up": "Up", "down": "Down", "left": "Left",
    "right": "Right", "home": "Home", "end": "End", "pageup": "Prior", "pagedown": "Next",
}  # fmt: skip
_MODIFIER_NAMES = {"ctrl": "Control_L", "shift": "Shift_L", "alt": "Alt_L", "cmd": "Super_L"}
_BUTTONS = {"left": 1, "right": 3}
_WHEEL = {"up": 4, "down": 5, "left": 6, "right": 7}
_REMAP_DELAY_S = 0.02  # applications read a new keyboard mapping when they get to it

# Programs that run something else: naming one does not say which application it is.
_WRAPPERS = frozenset(
    [
        "env",
        "sh",
        "bash",
        "dbus-launch",
        "flatpak",
        "snap",
        "gio",
        "gtk-launch",
        "xdg-open",
        "python",
        "python3",
        "java",
        "wine",
    ]
)


# Programs that run commands, by casefolded program name or desktop entry id.
_ALWAYS_ASK = frozenset(
    [
        # terminals
        "gnome-terminal",
        "gnome-terminal-server",
        "org.gnome.terminal",
        "kgx",
        "org.gnome.console",
        "ptyxis",
        "org.gnome.ptyxis",
        "konsole",
        "org.kde.konsole",
        "xterm",
        "uxterm",
        "xfce4-terminal",
        "kitty",
        "alacritty",
        "wezterm",
        "wezterm-gui",
        "tilix",
        "terminator",
        "urxvt",
        "ghostty",
        "x-terminal-emulator",
        # shells and interpreters (terminals written in Python run as "python")
        "sh",
        "bash",
        "dash",
        "zsh",
        "fish",
        "python",
        "perl",
        # launchers
        "rofi",
        "dmenu",
        "wofi",
        "ulauncher",
        "krunner",
        "albert",
        "gnome-shell",
        # settings and credentials
        "gnome-control-center",
        "systemsettings",
        "xfce4-settings-manager",
        "seahorse",
        "kwalletmanager5",
        "keepassxc",
        "1password",
        "bitwarden",
        # session
        # file managers, which run what is opened in them, and the desktop shell
        # (no name from here down was confirmed on a Linux machine)
        "nautilus",
        "org.gnome.nautilus",
        "dolphin",
        "org.kde.dolphin",
        "thunar",
        "nemo",
        "pcmanfm",
        "pcmanfm-qt",
        "plasmashell",
        # more terminals, interpreters and remote or virtual machines
        "lxterminal",
        "mate-terminal",
        "foot",
        "footclient",
        "java",
        "guake",
        "yakuake",
        "ksh",
        "node",
        "nodejs",
        "ruby",
        "remmina",
        "org.remmina.remmina",
        "virt-manager",
        "gnome-session-quit",
        "loginctl",
        "systemctl",
        "shutdown",
        "reboot",
        "poweroff",
    ]
)


@dataclass(frozen=True)
class _Entry:
    path: Path
    name: str
    program: str  # what Exec starts, past "env"
    wm_class: str
    command: str  # the program a Flatpak entry names
    executable: str  # ``program`` as written: a name or a path
    exec_line: str
    text: str  # the whole file, as it was read
    in_terminal: bool
    over_dbus: bool  # started by whatever D-Bus service answers to the id

    def names(self, entry_id: str) -> tuple[str, ...]:
        last = entry_id.rsplit(".", 1)[-1]  # org.mozilla.firefox -> firefox
        names = (entry_id, last, self.name, self.program, self.wm_class, self.command)
        return tuple(dict.fromkeys(name for name in names if name))


def _keysym(char: str) -> int:
    code = ord(char)  # Latin-1 keysyms are the code points; the rest have their own range
    return code if 0x20 <= code <= 0x7E or 0xA0 <= code <= 0xFF else 0x01000000 | code


def _run(argv: list[str], environment: dict[str, str]) -> int:
    quiet = subprocess.DEVNULL
    return subprocess.run(  # noqa: S603 - fixed program and an installed desktop entry
        argv, env=environment, stdin=quiet, stdout=quiet, stderr=quiet, timeout=15, check=False
    ).returncode


def _identity_of(program: str) -> tuple[str, tuple[int, ...]] | None:
    """The real file a program name stands for, and what tells whether it is still that one."""
    try:
        real = os.path.realpath(program, strict=True)
        return real, file_identity(real)
    except OSError:
        return None


def _files_of(entry: _Entry, program: str) -> tuple[str, ...]:
    """The entry, its program and every path its command line names."""
    words = shlex.split(entry.exec_line)
    named = [w if w.startswith("/") else w.partition("=")[2] for w in words]
    paths = [str(entry.path), program, *(path for path in named if path.startswith("/"))]
    return tuple(dict.fromkeys(filter(None, paths)))


def _controls(folder: Path) -> bool:
    """Whether the user owns it (and so may change its mode) or may write it as it is."""
    user = getattr(os, "getuid", None)
    try:
        owned = user is not None and os.lstat(folder).st_uid == user()
    except OSError:
        owned = False
    return owned or os.access(folder, os.W_OK)


def user_writable(path: Path, home: str) -> bool:
    """Whether the user, and so an agent with a shell, can put something else at ``path``."""
    mine = Path(home).resolve()
    return any(
        place.is_relative_to(mine)
        # Every folder above counts: renaming one puts another tree at the same path.
        or any(_controls(folder) for folder in (place, *place.parents))
        for place in (path, path.resolve())
    )


def system_file(path: Path, home: str) -> bool:
    """A regular file of root's that the user cannot put something else in place of."""
    try:
        file, link = os.stat(path), os.lstat(path)
    except OSError:
        return False
    owned = file.st_uid == 0 and link.st_uid == 0  # Flatpak and Snap export links
    return stat.S_ISREG(file.st_mode) and owned and not user_writable(path, home)


_NOT_A_SYSTEM_ENTRY = (
    "a entrada .desktop está num local que o usuário pode alterar: o SantoBot só abre apps "
    "instalados no sistema"
)


_ESCAPES = {"s": " ", "n": "\n", "t": "\t", "r": "\r", "\\": "\\"}


def _true(section: Mapping[str, str], key: str) -> bool:
    """A boolean as GLib reads it: space after the word does not count."""
    return section.get(key, "").rstrip(" \t") in ("true", "1")


def _unescape(value: str) -> str:
    def replace(match: re.Match[str]) -> str:
        if match[1] not in _ESCAPES:
            raise ValueError("invalid escape")
        return _ESCAPES[match[1]]

    return re.sub(r"\\(.?)", replace, value)


def _desktop_entry(text: str) -> dict[str, str]:
    """The ``[Desktop Entry]`` group, read the way GLib's key files are: that is what launches.

    Keys are case sensitive, an indented line is a line like any other, and only a newline ends
    one. Anything that two readers could take differently raises ``ValueError``: GLib also
    takes a form feed or a carriage return for space, so no control character but tab and the
    line ends is accepted.
    """
    groups: dict[str, dict[str, str]] = {}
    group: dict[str, str] | None = None
    text = text.replace("\r\n", "\n")
    if any(unicodedata.category(c) == "Cc" and c not in "\t\n" for c in text):
        raise ValueError("control character in entry")
    for line in text.split("\n"):
        line = line.lstrip(" \t")
        if not line or line.startswith("#"):
            continue
        if line.startswith("["):
            name = line.rstrip(" \t")
            if not name.endswith("]") or name in groups:
                raise ValueError("bad or repeated group")
            group = groups[name] = {}
            continue
        key, separator, value = line.partition("=")
        key = key.rstrip(" \t")
        if group is None or not separator or not key or key in group:
            raise ValueError("bad or repeated key")
        group[key] = value.lstrip(" \t")
    return groups.get("[Desktop Entry]", {})


def _read_text(path: Path) -> str:
    """A small regular file: a pipe named like an entry must not block."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, "rb") as file:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("not a regular file")
        data = file.read(_MAX_ENTRY_BYTES + 1)
    if len(data) > _MAX_ENTRY_BYTES:
        raise ValueError("file too large")
    return data.decode("utf-8")


def _read_entry(path: Path) -> _Entry | None:
    try:
        text = _read_text(path)
        section = _desktop_entry(text)
        exec_line = _unescape(section.get("Exec", ""))
        words = shlex.split(exec_line)
    except (OSError, ValueError):
        return None
    hidden = _true(section, "Hidden")
    if section.get("Type") != "Application" or hidden or not words:
        return None
    command = next((w.partition("=")[2] for w in words if w.startswith("--command=")), "")
    if os.path.basename(words[0]) == "env":
        words = [w for w in words[1:] if "=" not in w and not w.startswith("-")] or words
    return _Entry(
        path,
        section.get("Name", path.stem)[:80],
        os.path.basename(words[0]),
        section.get("StartupWMClass", ""),
        os.path.basename(command),
        words[0],
        exec_line,
        text,
        _true(section, "Terminal"),
        _true(section, "DBusActivatable"),
    )


class LinuxBackend:
    exact_capture = True  # X11 points are pixels
    threaded_lookups = True  # X11 round trips and every desktop entry
    always_ask = _ALWAYS_ASK
    elements: ElementSource | None = (
        None  # AT-SPI bindings are LGPL: not a dependency of this project
    )

    def __init__(
        self,
        native: Any = None,
        *,
        env: Mapping[str, str] = os.environ,
        run: Callable[[list[str], dict[str, str]], int] = _run,
        which: Callable[[str], str | None] | None = None,
        writable: Callable[[Path], bool] | None = None,
        protected: Callable[[Path], bool] | None = None,
    ) -> None:
        self._native: Any = native if native is not None else X11Native()
        self._env = env
        self._run = run
        home = env.get("HOME") or os.path.expanduser("~")
        self._writable = writable or functools.partial(user_writable, home=home)
        self._protected = protected or functools.partial(system_file, home=home)
        # What the user can write stays out: a file there would answer for a system program.
        folders = [
            folder
            for folder in env.get("PATH", "").split(os.pathsep)
            if (folder.startswith("/") or os.path.isabs(folder))
            and not self._writable(Path(folder))
        ]
        self._path = os.pathsep.join(folders) or "/usr/bin:/bin"
        self._which = which or (lambda name: shutil.which(name, path=self._path))
        self._known: dict[str, _Entry] | None = None  # for the names of what is running

    def _name_of(self, window: int) -> str | None:
        name = self._native.process_name(self._native.pid_of(window))
        return None if name is None else str(name)

    def _running(self, process: str) -> AppInfo:
        """A process with every name its desktop entries give it, for the deny rules."""
        if self._known is None:
            self._known = self._entries()
        names = [
            alias
            for entry_id, entry in self._known.items()
            if process in (entry.program, entry.command) and process not in _WRAPPERS
            for alias in entry.names(entry_id)
        ]
        return AppInfo(process, None, aliases=tuple(dict.fromkeys(names)))

    def frontmost_app(self) -> AppInfo:
        window = self._native.active_window()
        name = self._name_of(window) if window else None
        if name is None:
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        return self._running(name)

    def accessibility_granted(self) -> bool:
        return True

    def screen_size(self) -> tuple[int, int]:
        width, height = self._native.screen_size()
        return width, height

    def window_owner_at(self, x: int, y: int) -> str | None:
        # Never ``None``: a click on something unidentified is refused too.
        window = self._native.window_at(x, y)
        if not window:
            return "área de trabalho"
        return self._name_of(window) or "janela não identificada"

    def is_system_shortcut(self, key: str, modifiers: Sequence[str] = ()) -> bool:
        return (
            "cmd" in modifiers
            or {"ctrl", "alt"} <= set(modifiers)  # virtual terminals, terminal, workspaces
            or matches_shortcut(_SYSTEM_SHORTCUTS, key, modifiers)
        )

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        validate_button(button)
        self._native.release_modifiers()
        self._native.motion(x, y)
        for _ in range(2 if double else 1):
            self._tap_button(_BUTTONS[button])

    def move(self, x: int, y: int) -> None:
        self._native.release_modifiers()
        self._native.motion(x, y)

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        validate_direction(direction)
        self.move(x, y)
        for _ in range(amount):
            self._tap_button(_WHEEL[direction])

    def drag(
        self,
        path: Sequence[tuple[int, int]],
        duration: float,
        check: Callable[[tuple[int, int]], None] = lambda point: None,
    ) -> None:
        left = _BUTTONS["left"]

        def press(point: tuple[int, int]) -> None:
            self.move(*point)
            self._native.button(left, True)

        perform_drag(
            path,
            duration,
            check=check,
            press=press,
            move=lambda point: self.move(*point),
            release=lambda point: self._native.button(left, False),
        )

    def _tap_button(self, number: int) -> None:
        self._native.button(number, True)
        self._native.button(number, False)

    def _locate(self, keysym: int) -> tuple[int, bool]:
        """(keycode, needs shift) in the current layout; keycode 0 if it takes more than that."""
        keycode = self._native.keycode(keysym) if keysym else 0
        if keycode:
            for level, shift in ((0, False), (1, True)):
                if self._native.keysym_at(keycode, level) == keysym:
                    return keycode, shift
        return 0, False

    def _tap(self, keycode: int, modifiers: Sequence[int] = ()) -> None:
        held: list[int] = []
        try:
            for code in (*modifiers, keycode):
                self._native.key(code, True)
                held.append(code)
        finally:
            for code in reversed(held):
                self._native.key(code, False)

    def _modifier(self, name: str) -> int:
        keycode = self._native.keycode(self._native.keysym(_MODIFIER_NAMES[name]))
        if not keycode:
            raise ValueError(f"o teclado não tem a tecla {name}")
        return int(keycode)

    def check_text(self, text: str) -> None:
        """A character the layout lacks takes a spare key: without one nothing is typed."""
        keysyms = (_keysym(c) for c in set(text) if c not in "\n\t")
        lacking = any(not self._locate(keysym)[0] for keysym in keysyms)
        if lacking and self._native.spare_keycode() is None:
            raise ValueError("sem tecla livre para digitar caracteres fora do layout")

    def type_text(self, text: str) -> None:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        validate_text(text)
        self._native.release_modifiers()
        named = {"\n": "Return", "\t": "Tab"}
        keys = []
        for char in text:
            keysym = self._native.keysym(named[char]) if char in named else _keysym(char)
            keys.append((char, keysym, *self._locate(keysym)))
        spare = 0
        if any(not keycode for _, _, keycode, _ in keys):  # checked before anything is typed
            found = self._native.spare_keycode()
            if found is None:
                raise ValueError("sem tecla livre para digitar caracteres fora do layout")
            spare = int(found)
        caps = self._native.caps_lock()
        shift_key = self._modifier("shift") if any(shift or caps for *_, shift in keys) else 0
        borrowed = False
        try:
            for char, keysym, keycode, shift in keys:
                if keycode:
                    shifted = shift != (caps and char.isalpha())
                    self._tap(keycode, [shift_key] if shifted else [])
                    continue
                self._native.remap(spare, keysym)
                borrowed = True
                time.sleep(_REMAP_DELAY_S)
                self._tap(spare)
                time.sleep(_REMAP_DELAY_S)
        finally:
            if borrowed:
                self._native.remap(spare, 0)

    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> None:
        key, names = validate_key(key, modifiers)
        if key in SPECIAL_KEYS:
            keysym = self._native.keysym(_KEY_NAMES.get(key, key.upper()))  # f1 -> F1
        else:
            keysym = _keysym(key.lower() if names else key)
        keycode, shift = self._locate(keysym)
        if not keycode:
            if key in SPECIAL_KEYS:
                raise ValueError(f"o teclado não tem a tecla {key}")
            if names:
                raise ValueError(f"key {key!r} cannot be combined with modifiers")
            self.type_text(key)
            return
        if shift and "shift" not in names:
            names = (*names, "shift")
        self._native.release_modifiers()
        self._tap(keycode, [self._modifier(name) for name in names])

    # --- applications ------------------------------------------------------------------------

    def _entries(self) -> dict[str, _Entry]:
        """Desktop entries by id. A system one is never displaced by a file of the user's."""
        home = self._env.get("HOME") or os.path.expanduser("~")
        roots = (self._env.get("XDG_DATA_DIRS") or "/usr/local/share:/usr/share").split(os.pathsep)
        roots.append(self._env.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share"))
        # Stable: the session's list may itself start with folders of the user (Flatpak).
        roots.sort(key=lambda root: Path(root).is_relative_to(home))
        entries: dict[str, _Entry] = {}
        for root in filter(os.path.isabs, roots):
            for path in sorted(Path(root, "applications").glob("*.desktop")):
                held = entries.get(path.stem)
                if held and (self._system(held.path) or not self._system(path)):
                    continue
                if entry := _read_entry(path):
                    entries[path.stem] = entry
        return entries

    def _system(self, path: Path) -> bool:
        """Whether an entry is one of the system's, the only kind that is opened."""
        home = self._env.get("HOME") or os.path.expanduser("~")
        data = self._env.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")
        return not path.is_relative_to(data) and self._protected(path)

    def _entry(self, identifier: str) -> _Entry:
        entries = self._entries()
        if identifier in _WRAPPERS:
            raise ValueError(f"app não encontrado: {identifier}")
        if found := entries.get(identifier):
            if not self._system(found.path):
                raise LaunchRefused(_NOT_A_SYSTEM_ENTRY)
            return found
        every = [e for e in entries.values() if e.program == identifier]
        named = [e for e in every if self._system(e.path)]
        if every and not named:
            raise LaunchRefused(_NOT_A_SYSTEM_ENTRY)
        if len(named) > 1:
            raise ValueError(f"nome ambíguo: {identifier}; use o id da entrada .desktop")
        if not named:
            raise ValueError(f"app não encontrado: {identifier}")
        return named[0]

    def resolve_app(self, identifier: str) -> Resolved:
        _require_identifier(identifier)
        entry = self._entry(identifier)
        entry_id = entry.path.stem
        if entry.over_dbus:
            raise ValueError(
                "a entrada é ativada por D-Bus (DBusActivatable): o que abriria pode não ser o "
                "Exec mostrado, por isso o SantoBot não a abre"
            )
        program = self._program(entry)
        reason = None
        if program and self._writable(Path(program)):
            reason = "O programa está num local que você pode alterar: confira."
        app = AppInfo(entry.name, entry_id, aliases=(*entry.names(entry_id), identifier))
        return Resolved(
            app,
            path=str(entry.path),
            handle=(entry.path, entry.text, _identity_of(program)),
            ask_reason=reason,
            command=entry.exec_line,
            files=_files_of(entry, program),
            runs_commands=entry.in_terminal,
        )

    def _program(self, entry: _Entry) -> str:
        """Full path of what ``Exec`` starts; empty if it cannot be found."""
        if posixpath.isabs(entry.executable):
            return entry.executable
        return self._which(entry.executable) or ""

    def launch_app(self, resolved: Resolved) -> None:
        path, approved, program = cast("tuple[Path, str, object]", resolved.handle)
        name = resolved.app.name
        current = _read_entry(path)
        if (
            current is None
            or current.text != approved
            or not self._system(path)
            or _identity_of(self._program(current)) != program
        ):
            raise ComputerUnavailable(f"{name} mudou depois da aprovação.")
        gio = self._which("gio")
        if gio is None:
            raise ComputerUnavailable("Programa `gio` não encontrado (pacote libglib2.0-bin).")
        try:
            environment = launch_environment(self._env, LAUNCH_ENVIRONMENT)
            environment["PATH"] = self._path
            code = self._run([gio, "launch", str(path)], environment)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise ComputerUnavailable(f"Não foi possível abrir {name}.") from error
        if code != 0:
            raise ComputerUnavailable(f"Não foi possível abrir {name} (gio: {code}).")

    def _window_of(self, process: str) -> int | None:
        windows = self._native.clients()
        return next((int(w) for w in windows if self._name_of(w) == process), None)

    def running_app(self, identifier: str) -> Resolved:
        _require_identifier(identifier)
        # What opened it may have been the id of its entry, not the name of its program.
        entry = self._entries().get(identifier)
        for process in (identifier, *((entry.program, entry.command) if entry else ())):
            window = self._window_of(process) if process else None
            if window is not None:
                return Resolved(self._running(process), handle=window)
        raise ValueError(f"o app não está aberto: {identifier}")

    def focus_app(self, resolved: Resolved) -> None:
        window = cast("int", resolved.handle)
        # The window approved, and only if it is still the same program's.
        if window not in self._native.clients() or self._name_of(window) != resolved.app.name:
            raise ComputerUnavailable(f"O app {resolved.app.name} não está mais aberto.")
        self._native.activate(window)

    def screen_windows(self) -> list[ScreenWindow]:
        stacked = self._native.stacked()
        owners = [self._name_of(entry.window) for entry in stacked]
        below = [(owner, entry.bounds) for owner, entry in zip(owners, stacked, strict=True)]
        return [
            screen_window(
                owner,
                entry.bounds,
                below=below[place + 1 :],
                inner=entry.inner,
                opaque=entry.opaque if entry.see_through else None,
            )
            for place, (owner, entry) in enumerate(zip(owners, stacked, strict=True))
        ]

    def list_windows(self) -> list[WindowInfo]:
        found = []
        for window in self._native.clients():
            if name := self._name_of(window):
                found.append(WindowInfo(self._running(name), str(self._native.title(window))))
        return found


def _require_identifier(identifier: str) -> None:
    if not APP_ID.fullmatch(identifier):
        raise ValueError("identificador de app inválido")
