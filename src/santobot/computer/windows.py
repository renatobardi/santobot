"""Windows input backend: pywinauto for input, Win32 (ctypes) for the foreground process."""

from __future__ import annotations

import contextlib
import ctypes
import functools
import hashlib
import ntpath
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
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
    screen_window,
    validate_button,
    validate_direction,
    validate_key,
)

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_GA_ROOT = 2
_SW_RESTORE = 9
_SE_FILE_OBJECT, _OWNER_INFORMATION = 1, 1
_TOKEN_QUERY, _TOKEN_USER = 0x8, 1
_GWL_EXSTYLE, _WS_EX_LAYERED = -20, 0x80000
_FRAME_HOST = "applicationframehost.exe"
_CORE_WINDOW = "Windows.UI.Core.CoreWindow"
_DWMWA_EXTENDED_FRAME_BOUNDS, _DWMWA_CLOAKED = 9, 14
LAUNCH_ENVIRONMENT = (
    "SystemRoot", "SystemDrive", "windir", "ComSpec", "PATH", "PATHEXT", "TEMP", "TMP",
    "USERPROFILE", "USERNAME", "USERDOMAIN", "HOMEDRIVE", "HOMEPATH", "APPDATA",
    "LOCALAPPDATA", "ProgramData", "ALLUSERSPROFILE", "PUBLIC", "ProgramFiles",
    "ProgramFiles(x86)", "ProgramW6432", "CommonProgramFiles", "CommonProgramFiles(x86)",
    "CommonProgramW6432", "COMPUTERNAME", "SESSIONNAME", "NUMBER_OF_PROCESSORS",
    "PROCESSOR_ARCHITECTURE", "OS",
)  # fmt: skip
# Shift, Ctrl, Alt and Windows, left and right.
_MODIFIER_KEYS = (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5, 0x5B, 0x5C)
_MENU_KEYS = (0xA4, 0xA5, 0x5B, 0x5C)  # released alone, they open a menu
_EXTENDED_KEYS = (0xA3, 0xA5, 0x5B, 0x5C)
_MASK_KEY = 0xE8  # assigned to nothing
_KEYEVENTF_EXTENDEDKEY, _KEYEVENTF_KEYUP = 0x1, 0x2
_APP_PATHS = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
_EXE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*\.exe", re.IGNORECASE)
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
    """Exe name of the application ``window`` shows, past the Store apps' frame host."""
    return hosted_process(_own_process(window), lambda: _inner_windows(window))


def _inner_windows(window: int | None) -> list[tuple[str, str | None]]:
    """(class, process) of the windows inside ``window``."""
    if sys.platform != "win32" or not window:
        return []
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    user32.EnumChildWindows.argtypes = [wintypes.HWND, visitor, wintypes.LPARAM]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    found: list[tuple[str, str | None]] = []

    def visit(child: int, _: int) -> bool:
        kind = ctypes.create_unicode_buffer(256)
        user32.GetClassNameW(child, kind, len(kind))
        found.append((kind.value, _own_process(child)))
        return True

    user32.EnumChildWindows(window, visitor(visit), 0)
    return found


def _own_process(window: int | None) -> str | None:
    """Exe name of the process that owns ``window``."""
    if sys.platform != "win32" or not window:
        return None
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(window, ctypes.byref(pid))
    return _exe_name(pid.value)


def _exe_name(pid: int) -> str | None:
    """Exe name of the process ``pid``."""
    if sys.platform != "win32":
        return None
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    process = kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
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


# Programs that run commands, by casefolded exe name.
_ALWAYS_ASK = frozenset(
    [
        # terminals and shells
        "cmd.exe",
        "powershell.exe",
        "pwsh.exe",
        "windowsterminal.exe",
        "wt.exe",
        "openconsole.exe",
        "conhost.exe",
        "wsl.exe",
        "bash.exe",
        "mintty.exe",
        # scripts and automation
        "powershell_ise.exe",
        "wscript.exe",
        "cscript.exe",
        "mshta.exe",
        "rundll32.exe",
        "msiexec.exe",
        # launchers, Explorer included: it opens any application or script
        "explorer.exe",
        "searchhost.exe",
        "powertoys.powerlauncher.exe",
        # settings and credentials
        "systemsettings.exe",
        "control.exe",
        "regedit.exe",
        "mmc.exe",
        "taskmgr.exe",
        "credentialuibroker.exe",
        "1password.exe",
        "bitwarden.exe",
        "keepass.exe",
        "keepassxc.exe",
        # interpreters, other terminals and remote machines
        "py.exe",
        "python.exe",
        "pythonw.exe",
        "node.exe",
        "java.exe",
        "javaw.exe",
        "ftp.exe",
        "mstsc.exe",
        "putty.exe",
        "alacritty.exe",
        "wezterm-gui.exe",
        # system configuration
        "msconfig.exe",
        "systempropertiesadvanced.exe",
        "systempropertiescomputername.exe",
        "systempropertiesdataexecutionprevention.exe",
        "systempropertieshardware.exe",
        "systempropertiesperformance.exe",
        "systempropertiesprotection.exe",
        "systempropertiesremote.exe",
        # end the session with no argument
        "logoff.exe",
        "shutdown.exe",
        "tsdiscon.exe",
    ]
)


def resolve_executable(
    name: str,
    registered: Callable[[str], str | None],
    directories: Sequence[str],
    isfile: Callable[[str], bool],
    *,
    trusted: Sequence[str],
    realpath: Callable[[str], str],
) -> tuple[str, bool] | None:
    """Full path of the program ``name`` and whether only an administrator could put it there.

    Never the current directory or ``PATH``, where a file dropped by anyone would be found.
    ``registered`` reads the "App Paths" entry of a registry hive. Whoever registered it, a
    program is trusted only if the file, links and junctions followed, is inside ``trusted``.
    """

    def app_path(hive: str) -> str | None:
        path = ntpath.expandvars((registered(hive) or "").strip('"'))
        local = re.match(r"[A-Za-z]:\\", path) is not None
        same = ntpath.basename(path).casefold() == name.casefold()
        return path if local and same and isfile(path) else None

    def protected(path: str) -> bool:
        real = ntpath.normcase(ntpath.normpath(realpath(path)))
        folders = (ntpath.normcase(ntpath.normpath(realpath(folder))) for folder in trusted)
        return any(real.startswith(folder + "\\") for folder in folders)

    if found := app_path("HKLM"):
        return found, protected(found)
    for directory in directories:
        if isfile(path := ntpath.join(directory, name)):
            return path, protected(path)
    mine = app_path("HKCU")
    return None if mine is None else (mine, False)


UNIDENTIFIED = "janela não identificada"


def hosted_process(
    process: str | None, children: Callable[[], Iterable[tuple[str, str | None]]]
) -> str | None:
    """The application a window shows, given the process of the window itself.

    Calculator, Settings and other Store apps all live in the frame of one host process: the
    application is the process of the ``CoreWindow`` inside it. ``None`` if that cannot be told.
    ``children`` lists (class, process) of the windows inside.
    """
    if process is None or process.casefold() != _FRAME_HOST:
        return process
    found = list(children())
    if any(name is None for _, name in found):
        return None  # it may be a second application: nobody is named
    inside = {name for kind, name in found if kind == _CORE_WINDOW and name}
    hosted = [name for name in inside if name.casefold() != _FRAME_HOST]
    return hosted[0] if len(hosted) == 1 else None


def owner_of(window: int, process: str | None) -> str | None:
    """Who is under the pointer: a window of an unknown owner is somebody, never ``None``."""
    return None if not window else process or UNIDENTIFIED


def owned_by_user(path: str, advapi32: Any, kernel32: Any) -> bool:
    """Whether the user of this process owns ``path``, and so may rewrite its permissions.

    ``True`` whenever it cannot be told.
    """
    from ctypes import wintypes

    pointer, handle, dword = ctypes.c_void_p, wintypes.HANDLE, wintypes.DWORD
    reference = ctypes.c_void_p  # anything passed by reference
    for function, arguments in (
        (advapi32.GetNamedSecurityInfoW, [wintypes.LPCWSTR, ctypes.c_int, dword, *[reference] * 5]),
        (advapi32.OpenProcessToken, [handle, dword, reference]),
        (advapi32.GetTokenInformation, [handle, ctypes.c_int, pointer, dword, reference]),
        (advapi32.EqualSid, [pointer, pointer]),
        (kernel32.CloseHandle, [handle]),
        (kernel32.LocalFree, [pointer]),
    ):
        function.argtypes = arguments
    kernel32.GetCurrentProcess.argtypes = []
    kernel32.GetCurrentProcess.restype = handle

    owner, descriptor = pointer(), pointer()
    references = (ctypes.byref(owner), None, None, None, ctypes.byref(descriptor))
    if advapi32.GetNamedSecurityInfoW(path, _SE_FILE_OBJECT, _OWNER_INFORMATION, *references):
        return True
    try:
        token = handle()
        process = kernel32.GetCurrentProcess()
        if not advapi32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
            return True
        try:
            needed = dword()
            information = advapi32.GetTokenInformation
            information(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
            buffer = ctypes.create_string_buffer(max(needed.value, ctypes.sizeof(pointer)))
            if not information(token, _TOKEN_USER, buffer, needed, ctypes.byref(needed)):
                return True
            user = ctypes.cast(buffer, ctypes.POINTER(pointer))[0]  # TOKEN_USER starts with it
            return bool(advapi32.EqualSid(owner, user))
        finally:
            kernel32.CloseHandle(token)
    finally:
        kernel32.LocalFree(descriptor)


def modifier_releases(held: Callable[[int], bool]) -> list[tuple[int, bool]]:
    """(virtual key, down) events that let go of every modifier ``held`` reports."""
    down = [key for key in _MODIFIER_KEYS if held(key)]
    events = [(key, False) for key in down]
    if any(key in _MENU_KEYS for key in down):
        events = [(_MASK_KEY, True), (_MASK_KEY, False), *events]
    return events


def spawn(path: str, environment: dict[str, str], *, popen: Any = None) -> None:
    """Start the program itself: no shell, no arguments and no environment but this one.

    ``ShellExecute`` would hand it every variable of this process.
    """
    (popen or subprocess.Popen)(
        [path],
        env=environment,
        cwd=ntpath.dirname(path),
        creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0),
    )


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
        self._com = threading.local()

    def foreground_window(self) -> int | None:
        if sys.platform != "win32":
            return None
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.GetForegroundWindow.restype = wintypes.HWND
        window: int | None = user32.GetForegroundWindow()
        return window

    @contextlib.contextmanager
    def _uia(self) -> Iterator[Any]:
        """UI Automation in this thread; whatever it raises is an element that cannot be read."""
        import comtypes
        from pywinauto.uia_defines import IUIA

        if not getattr(self._com, "ready", False):
            with contextlib.suppress(OSError):  # a thread already set up another way
                comtypes.CoInitializeEx(0)  # multithreaded: elements cross our threads
            self._com.ready = True
        try:
            yield IUIA()
        except (comtypes.COMError, ValueError, OSError) as error:
            raise ElementGone(str(error)) from error

    def _automation(self, uia: Any) -> Any:
        """An ``IUIAutomation2`` of this thread's: only that one lets calls be timed out."""
        automation = getattr(self._com, "automation", None)
        if automation is None:
            import comtypes

            module = uia.UIA_dll
            automation = comtypes.CoCreateInstance(
                module.CUIAutomation8._reg_clsid_,
                interface=module.IUIAutomation2,
                clsctx=comtypes.CLSCTX_INPROC_SERVER,
            )
            automation.ConnectionTimeout = UIA_TIMEOUT_MS
            automation.TransactionTimeout = UIA_TIMEOUT_MS
            self._com.automation = automation
        return automation

    def uia_from_window(self, window: int) -> Any:
        with self._uia() as uia:
            return self._automation(uia).ElementFromHandle(window)

    def uia_focused(self) -> Any:
        with self._uia() as uia:
            return self._automation(uia).GetFocusedElement() or None  # a null pointer is falsy

    def uia_children(self, element: Any, limit: int, deadline: float) -> list[Any]:
        with self._uia() as uia:
            walker = self._automation(uia).ControlViewWalker
            found: list[Any] = []
            child = None
            while len(found) < limit and time.monotonic() < deadline:
                if child is None:
                    child = walker.GetFirstChildElement(element)
                else:
                    child = walker.GetNextSiblingElement(child)
                if not child:  # a null pointer is falsy
                    break
                found.append(child)
            return found

    def uia_get(self, element: Any, name: str) -> Any:
        with self._uia():
            return getattr(element, f"Current{name}")

    def uia_control_type(self, element: Any) -> str:
        with self._uia() as uia:
            kinds = uia.known_control_type_ids
            return str(kinds.get(element.CurrentControlType, "Desconhecido"))

    def uia_value(self, element: Any) -> str | None:
        with self._uia():
            from pywinauto.uia_defines import NoPatternInterfaceError, get_elem_interface

            try:
                return str(get_elem_interface(element, "Value").CurrentValue or "")
            except NoPatternInterfaceError:
                return None

    def uia_focus(self, element: Any) -> None:
        with self._uia():
            element.SetFocus()

    def uia_same(self, one: Any, other: Any) -> bool:
        with self._uia() as uia:
            return bool(self._automation(uia).CompareElements(one, other))

    def click(self, button: str, coords: tuple[int, int]) -> None:
        self._mouse.click(button=button, coords=coords)

    def double_click(self, button: str, coords: tuple[int, int]) -> None:
        self._mouse.double_click(button=button, coords=coords)

    def release_modifiers(self) -> None:
        if sys.platform != "win32":
            return
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        byte, dword = wintypes.BYTE, wintypes.DWORD
        user32.keybd_event.argtypes = [byte, byte, dword, ctypes.c_void_p]
        user32.keybd_event.restype = None
        for key, down in modifier_releases(lambda k: bool(user32.GetAsyncKeyState(k) & 0x8000)):
            flags = 0 if down else _KEYEVENTF_KEYUP
            if key in _EXTENDED_KEYS:
                flags |= _KEYEVENTF_EXTENDEDKEY
            user32.keybd_event(key, 0, flags, None)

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

    def process_of(self, pid: int) -> str | None:
        return _exe_name(pid)

    def window_process_name(self, window: int) -> str | None:
        return _process_name(window)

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
        root = user32.GetAncestor(window, _GA_ROOT) if window else None
        return owner_of(root or 0, _process_name(root))

    def executable(self, name: str) -> tuple[str, bool] | None:
        if sys.platform != "win32":
            return None
        import winreg

        hives = {"HKLM": winreg.HKEY_LOCAL_MACHINE, "HKCU": winreg.HKEY_CURRENT_USER}

        def registered(hive: str) -> str | None:
            try:
                return winreg.QueryValue(hives[hive], f"{_APP_PATHS}\\{name}") or None
            except OSError:
                return None

        root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        directories = [ntpath.join(root, "System32"), root]
        programs = ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432")
        protected = [root, *(os.environ[key] for key in programs if os.environ.get(key))]
        return resolve_executable(
            name,
            registered,
            directories,
            os.path.isfile,
            trusted=protected,
            realpath=self.real_path,
        )

    def owned(self, path: str) -> bool:
        if sys.platform != "win32":
            return True
        return owned_by_user(path, ctypes.WinDLL("advapi32"), ctypes.WinDLL("kernel32"))

    def real_path(self, path: str) -> str:
        return os.path.realpath(path)

    def identity(self, path: str) -> tuple[object, ...]:
        """Times are no proof here (``st_ctime`` is the creation), so the contents are hashed."""
        with open(path, "rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        return (*file_identity(path), digest)

    def start(self, path: str, environment: dict[str, str]) -> None:
        if sys.platform != "win32":
            return
        spawn(path, environment)

    def windows(self) -> list[tuple[int, str, str]]:
        """Visible titled windows, front to back: (handle, exe name, title)."""
        if sys.platform != "win32":
            return []
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [visitor, wintypes.LPARAM]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        found: list[tuple[int, str, str]] = []

        def visit(window: int, _: int) -> bool:
            length = user32.GetWindowTextLengthW(window)
            if length and user32.IsWindowVisible(window):
                title = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(window, title, length + 1)
                if process := _process_name(window):
                    found.append((window, process, title.value))
            return True

        user32.EnumWindows(visitor(visit), 0)
        return found

    def stacked(self) -> list[tuple[str | None, tuple[int, int, int, int] | None, bool]]:
        """Every window that shows, front to back: (exe name, bounds in pixels, layered)."""
        if sys.platform != "win32":
            raise ComputerUnavailable(MISSING_EXTRA)
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        dwmapi = ctypes.WinDLL("dwmapi")
        visitor = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user32.EnumWindows.argtypes = [visitor, wintypes.LPARAM]
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        found: list[tuple[str | None, tuple[int, int, int, int] | None, bool]] = []

        def visit(window: int, _: int) -> bool:
            if not user32.IsWindowVisible(window) or user32.IsIconic(window):
                return True
            cloaked = wintypes.DWORD()  # other virtual desktops, suspended Store apps
            dwmapi.DwmGetWindowAttribute(window, _DWMWA_CLOAKED, ctypes.byref(cloaked), 4)
            if cloaked.value:
                return True
            # Without the invisible resize border that GetWindowRect includes.
            rect = wintypes.RECT()
            size = ctypes.sizeof(rect)
            failed = dwmapi.DwmGetWindowAttribute(
                window, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(rect), size
            )
            width, height = rect.right - rect.left, rect.bottom - rect.top
            layered = bool(user32.GetWindowLongW(window, _GWL_EXSTYLE) & _WS_EX_LAYERED)
            if failed:
                found.append((_process_name(window), None, layered))
            elif width > 0 and height > 0:
                bounds = (rect.left, rect.top, width, height)
                found.append((_process_name(window), bounds, layered))
            return True

        if not user32.EnumWindows(visitor(visit), 0):
            raise ComputerUnavailable("Não foi possível listar as janelas da tela.")
        return found

    def activate(self, window: int) -> bool:
        if sys.platform != "win32":
            return False
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32")
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        if user32.IsIconic(window):
            user32.ShowWindow(window, _SW_RESTORE)
        return bool(user32.SetForegroundWindow(window))

    def screen_size(self) -> tuple[int, int]:
        if sys.platform != "win32":
            raise ComputerUnavailable(MISSING_EXTRA)
        user32 = ctypes.WinDLL("user32")
        return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)  # SM_CXSCREEN, SM_CYSCREEN


def _app(process: str) -> AppInfo:
    return AppInfo(process, None, aliases=(ntpath.splitext(process)[0],))


def _require_exe_name(identifier: str) -> None:
    if not _EXE_NAME.fullmatch(identifier):
        raise ValueError("no Windows, use o nome do executável, com .exe (ex.: notepad.exe)")


UIA_TIMEOUT_MS = 1000  # how long UI Automation waits for the application
_PRESSABLE = frozenset(
    [
        "Button",
        "CheckBox",
        "ComboBox",
        "DataItem",
        "Edit",
        "Hyperlink",
        "ListItem",
        "MenuItem",
        "RadioButton",
        "Slider",
        "Spinner",
        "SplitButton",
        "TabItem",
        "TreeItem",
    ]
)


class WindowsElements:
    """The UI Automation tree of the foreground window."""

    def __init__(self, native: Any) -> None:
        self._native = native

    def front(self) -> tuple[AppInfo, object]:
        window = self._native.foreground_window()
        process = self._native.window_process_name(window) if window else None
        if not process:
            raise ComputerUnavailable("Não foi possível identificar a janela em primeiro plano.")
        return _app(str(process)), window

    def root(self, target: object) -> object:
        return self._native.uia_from_window(target)

    def foreign(
        self, app: AppInfo, denied: Callable[[AppInfo], bool]
    ) -> Callable[[int | None], bool]:
        """A process is another application if it has windows of its own: helpers that draw
        inside the application's window, such as web views and renderers, have none. What a
        deny rule covers is left out whatever it is."""
        own = app.target.casefold()
        applications: set[str] = set()

        def other(pid: int | None) -> bool:
            name = None if pid is None else self._native.process_of(pid)
            if name is None or name.casefold() == own:
                return False
            if denied(_app(name)):
                return True
            if not applications:
                applications.update(exe.casefold() for _, exe, _ in self._native.windows())
            return name.casefold() in applications

        return other

    def owner(self, handle: object) -> int | None:
        pid: int | None = self._native.uia_get(handle, "ProcessId")
        return pid

    def secure(self, handle: object) -> bool:
        return bool(self._native.uia_get(handle, "IsPassword"))

    def read(self, handle: object) -> Element:
        get = functools.partial(self._native.uia_get, handle)
        secure = self.secure(handle)  # asked first: without it nothing else is read
        kind = str(self._native.uia_control_type(handle))
        value = "" if secure else str(self._native.uia_value(handle) or "")
        states = [] if get("IsEnabled") else ["desativado"]
        if get("HasKeyboardFocus"):
            states.append("focado")
        bounds = None
        rect = get("BoundingRectangle")
        if rect is not None and rect.right > rect.left and rect.bottom > rect.top:
            bounds = (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top)
        return Element(
            kind,
            str(get("Name") or ""),
            value,
            states=tuple(states),
            bounds=bounds,
            secure=secure,
            actionable=kind in _PRESSABLE,
            owner=get("ProcessId"),
        )

    def children(self, handle: object, limit: int, deadline: float) -> Sequence[object]:
        found: list[object] = self._native.uia_children(handle, limit, deadline)
        return found

    def focused(self, root: object) -> object | None:
        found: object | None = self._native.uia_focused()
        return found

    def same(self, one: object, other: object) -> bool:
        return bool(self._native.uia_same(one, other))

    def focus(self, handle: object) -> None:
        self._native.uia_focus(handle)


class WindowsBackend:
    exact_capture = False
    threaded_lookups = False
    always_ask = _ALWAYS_ASK
    elements: ElementSource | None = None

    def __init__(self, native: Any = None) -> None:
        self._native: Any = native if native is not None else WindowsNative()
        self.elements = WindowsElements(self._native)

    def frontmost_app(self) -> AppInfo:
        name = self._native.foreground_process_name()
        if not name:
            raise ComputerUnavailable("Não foi possível identificar o app em primeiro plano.")
        return _app(str(name))

    def accessibility_granted(self) -> bool:
        return True

    def screen_size(self) -> tuple[int, int]:
        width, height = self._native.screen_size()
        return width, height

    def window_owner_at(self, x: int, y: int) -> str | None:
        name = self._native.window_process_name_at(x, y)
        return None if name is None else str(name)

    def screen_windows(self) -> list[ScreenWindow]:
        stacked = self._native.stacked()
        below = [(owner, bounds) for owner, bounds, _ in stacked]
        return [
            # A layered window has no opaque part that can be told.
            screen_window(owner, bounds, below=below[place + 1 :], opaque=() if layered else None)
            for place, (owner, bounds, layered) in enumerate(stacked)
        ]

    def list_windows(self) -> list[WindowInfo]:
        return [
            WindowInfo(_app(str(name)), str(title)) for _, name, title in self._native.windows()
        ]

    def is_system_shortcut(self, key: str, modifiers: Sequence[str] = ()) -> bool:
        return "cmd" in modifiers or matches_shortcut(_SYSTEM_SHORTCUTS, key, modifiers)

    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None:
        validate_button(button)
        self._native.release_modifiers()
        action = self._native.double_click if double else self._native.click
        action(button, (x, y))

    def resolve_app(self, identifier: str) -> Resolved:
        _require_exe_name(identifier)
        found = self._native.executable(identifier)
        if found is None:
            raise ValueError(f"app não encontrado: {identifier}")
        path, trusted = found
        reason = None
        if not trusted:
            reason = "O programa está fora das pastas protegidas do Windows: confira o caminho."
        app = _app(ntpath.basename(path))
        try:
            identity = self._identity(path)
        except OSError as error:
            raise ValueError(f"não foi possível ler o programa: {identifier}") from error
        files = tuple(dict.fromkeys((path, identity[0])))
        if reason is None and self._user_owns(identity[0]):
            reason = "Sua conta é dona deste programa ou de uma pasta acima dele: confira."
        return Resolved(app, path=path, handle=identity, ask_reason=reason, files=files)

    def _user_owns(self, path: str) -> bool:
        """The program or a folder above it that is not one of Windows' own."""
        root = os.environ.get("SYSTEMROOT", r"C:\Windows")
        programs = ("PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432")
        folders = [root, ntpath.join(root, "System32")]
        folders += [os.environ[key] for key in programs if os.environ.get(key)]
        standard = {ntpath.normcase(folder) for folder in folders}
        place = path
        while ntpath.dirname(place) != place:  # up to the drive
            if ntpath.normcase(place) not in standard and self._native.owned(place):
                return True
            place = ntpath.dirname(place)
        return False

    def _identity(self, path: str) -> tuple[str, tuple[object, ...]]:
        real = self._native.real_path(path)
        return str(real), self._native.identity(real)

    def launch_app(self, resolved: Resolved) -> None:
        try:
            unchanged = self._identity(resolved.path) == resolved.handle
        except OSError:
            unchanged = False
        if not unchanged:
            raise ComputerUnavailable(f"O programa {resolved.app.name} mudou depois da aprovação.")
        try:
            environment = launch_environment(os.environ, LAUNCH_ENVIRONMENT)
            self._native.start(resolved.path, environment)
        except OSError as error:
            raise ComputerUnavailable(f"O Windows não abriu {resolved.app.name}.") from error

    def running_app(self, identifier: str) -> Resolved:
        _require_exe_name(identifier)
        for window, name, _ in self._native.windows():
            if name.casefold() == identifier.casefold():
                return Resolved(_app(str(name)), handle=(window, name))
        raise ValueError(f"o app não está aberto: {identifier}")

    def focus_app(self, resolved: Resolved) -> None:
        window, name = cast("tuple[int, str]", resolved.handle)
        # Handles are reused: the window approved must still be the same program's.
        mine = any(w == window and n == name for w, n, _ in self._native.windows())
        if not (mine and self._native.activate(window)):
            raise ComputerUnavailable(f"O Windows não deixou trazer {name} para a frente.")

    def move(self, x: int, y: int) -> None:
        self._native.release_modifiers()
        self._native.move((x, y))

    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        validate_direction(direction)
        horizontal, sign = _WHEEL[direction]
        self.move(x, y)  # the wheel turns whatever is under the pointer
        self._native.wheel(sign * amount * _WHEEL_DELTA, horizontal=horizontal)

    def drag(
        self,
        path: Sequence[tuple[int, int]],
        duration: float,
        check: Callable[[tuple[int, int]], None] = lambda point: None,
    ) -> None:
        def clean(post: Callable[[tuple[int, int]], None]) -> Callable[[tuple[int, int]], None]:
            def send(point: tuple[int, int]) -> None:
                self._native.release_modifiers()
                post(point)

            return send

        perform_drag(
            path,
            duration,
            check=check,
            press=clean(self._native.press),
            move=clean(self._native.move),
            release=self._native.release,
        )

    def check_text(self, text: str) -> None:
        """Every character can be typed here."""

    def type_text(self, text: str) -> None:
        self._native.release_modifiers()
        self._native.send_keys(escape_send_keys(text), vk_packet=True)

    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> None:
        # Virtual keys, not unicode packets: shortcuts are only recognised this way.
        keys = send_keys_sequence(key, modifiers)
        self._native.release_modifiers()
        self._native.send_keys(keys, vk_packet=False)
