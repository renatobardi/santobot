"""Platform-neutral input backend contract, key validation and backend selection."""

from __future__ import annotations

import os
import re
import stat
import sys
import time
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol

SPECIAL_KEYS = frozenset(
    ["enter", "tab", "escape", "backspace", "delete", "space", "up", "down", "left", "right"]
    + ["home", "end", "pageup", "pagedown"]
    + [f"f{n}" for n in range(1, 13)]
)
MODIFIERS = ("cmd", "ctrl", "alt", "shift")
BUTTONS = ("left", "right")
DIRECTIONS = ("up", "down", "left", "right")
# Bundle id, exe name or desktop entry id: no path, URL, argument or shell syntax can match.
APP_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}")
_RELEASE_ATTEMPTS = 3
MISSING_EXTRA = "Instale o extra de controle do computador: pip install 'santobot[computer]'."


class ComputerUnavailable(Exception):
    """Computer use cannot work here; the PT-BR message says how to fix it."""


class LaunchRefused(ValueError):
    """The application is there and is never launched: nobody is asked. The message says why."""


class ElementGone(Exception):
    """An element of the accessibility tree that is no longer there, or cannot be read."""


def clean_name(text: str) -> str:
    """A name the system reports, with whatever could forge a line or hide text escaped."""
    return "".join(
        char.encode("unicode_escape").decode()
        if unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp")
        else char
        for char in text
    )


@dataclass(frozen=True)
class AppInfo:
    name: str
    bundle_id: str | None
    # File, program and entry names: whatever a deny rule may call it.
    aliases: tuple[str, ...] = field(default=(), compare=False)

    def __post_init__(self) -> None:
        # Here, so that no message, approval or audit entry ever sees the raw name.
        object.__setattr__(self, "name", clean_name(self.name))
        if self.bundle_id is not None:
            object.__setattr__(self, "bundle_id", clean_name(self.bundle_id))
        object.__setattr__(self, "aliases", tuple(map(clean_name, self.aliases)))

    @property
    def target(self) -> str:
        """What permission rules name it by."""
        return self.bundle_id or self.name

    @property
    def names(self) -> tuple[str, ...]:
        """Everything a deny or ask rule may call it."""
        known = (self.name, self.bundle_id, *self.aliases)
        return tuple(dict.fromkeys(name for name in known if name))


@dataclass(frozen=True)
class Resolved:
    """The one application a request is about.

    It is looked up once: the gate is asked about it and exactly it is launched or focused.
    """

    app: AppInfo
    path: str = ""  # what will be launched, shown to the person
    handle: object = None  # the backend's own reference to it
    ask_reason: str | None = None  # why no rule may release launching it
    command: str = ""  # what that runs, where the system keeps it apart from the path
    files: tuple[str, ...] = ()  # none of these may live where an agent writes
    runs_commands: bool = False  # what is launched is as good as a shell

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", clean_name(self.path))
        object.__setattr__(self, "command", clean_name(self.command))


@dataclass(frozen=True)
class ScreenWindow:
    """Something on the screen: who it belongs to and where it is, in the coordinates of clicks."""

    owner: str | None  # named like ``AppInfo`` targets; ``None`` if unknown
    bounds: tuple[int, int, int, int] | None  # left, top, width, height
    # What of it may be revealed when it belongs to the approved app; ``None``: all of it.
    shows: tuple[tuple[int, int, int, int], ...] | None = None
    # Hidden even then, but for ``shows``: it lets what is behind come through.
    blocks: tuple[int, int, int, int] | None = None


def screen_window(
    owner: str | None,
    bounds: tuple[int, int, int, int] | None,
    *,
    below: Sequence[tuple[str | None, tuple[int, int, int, int] | None]],
    inner: tuple[int, int, int, int] | None = None,
    opaque: tuple[tuple[int, int, int, int], ...] | None = None,
) -> ScreenWindow:
    """A window, given what lies ``below`` it.

    ``inner`` leaves out shadow margins. ``opaque`` marks a window with transparency and lists
    the parts that have none: over another application's window only those are trusted.
    """
    area = inner or bounds
    if area is None:
        return ScreenWindow(owner, bounds)
    covers = any(
        other is not None
        and (owner is None or name is None or name.casefold() != owner.casefold())
        and _overlap(area, other)
        for name, other in below
    )
    if opaque is not None and covers:
        return ScreenWindow(owner, bounds, shows=opaque, blocks=area)
    return ScreenWindow(owner, bounds, shows=None if inner is None else (inner,))


def _overlap(one: tuple[int, int, int, int], other: tuple[int, int, int, int]) -> bool:
    return all(
        one[axis] < other[axis] + other[axis + 2] and other[axis] < one[axis] + one[axis + 2]
        for axis in (0, 1)
    )


@dataclass(frozen=True)
class WindowInfo:
    app: AppInfo
    title: str


@dataclass(frozen=True)
class Element:
    """One node of an accessibility tree. Every string in it is the application's: untrusted."""

    role: str
    name: str = ""
    value: str = ""  # never read when ``secure``
    states: tuple[str, ...] = ()
    bounds: tuple[int, int, int, int] | None = None  # left, top, width, height, as clicks take
    secure: bool = False  # marked by the system as a password field
    actionable: bool = False
    owner: int | None = None  # the process it belongs to


class ElementSource(Protocol):
    """The accessibility API of the system.

    ``front`` is quick and runs where the other lookups do; everything else may hang with the
    application, and runs in threads of its own. ``read`` raises ``ElementGone`` for what it
    cannot read, and ``ComputerUnavailable`` when the application does not answer.
    """

    def front(self) -> tuple[AppInfo, object]:
        """The application in front and what to read of it, from a single lookup."""
        ...

    def root(self, target: object) -> object: ...
    def read(self, handle: object) -> Element: ...
    def foreign(
        self, app: AppInfo, denied: Callable[[AppInfo], bool]
    ) -> Callable[[int | None], bool]:
        """Tells whether what a process owns must be left out: it is another application than
        ``app``, not one of its helpers, or ``denied`` says that a rule covers it."""
        ...

    def owner(self, handle: object) -> int | None:
        """The process it belongs to, asking nothing else."""
        ...

    def secure(self, handle: object) -> bool:
        """Whether it is a password field, asking nothing else: not its value."""
        ...

    def children(self, handle: object, limit: int, deadline: float) -> Sequence[object]:
        """No more than ``limit``, and no work on them past ``deadline`` (``time.monotonic``)."""
        ...

    def focused(self, root: object) -> object | None: ...
    def same(self, one: object, other: object) -> bool: ...
    def focus(self, handle: object) -> None: ...


class InputBackend(Protocol):
    # Casefolded names of applications that run commands (terminals, launchers, session
    # enders...): only a person releases them, whatever the mode or the rules.
    always_ask: frozenset[str]
    # Whether lookups may take long, and so must not run on the event loop.
    threaded_lookups: bool
    # Whether a screen grab has exactly the size ``screen_size`` says (no scaling in between).
    exact_capture: bool
    # ``None`` where the accessibility tree cannot be read.
    elements: ElementSource | None

    def frontmost_app(self) -> AppInfo: ...
    def accessibility_granted(self) -> bool: ...
    def screen_size(self) -> tuple[int, int]: ...
    def click(self, x: int, y: int, *, button: str = "left", double: bool = False) -> None: ...
    def move(self, x: int, y: int) -> None: ...
    def scroll(self, x: int, y: int, direction: str, amount: int) -> None:
        """Turn the wheel ``amount`` notches with the pointer at ``x, y``."""
        ...

    def drag(
        self,
        path: Sequence[tuple[int, int]],
        duration: float,
        check: Callable[[tuple[int, int]], None],
    ) -> None:
        """Press the left button at the first point, go through the others, release at the last.

        See ``perform_drag`` for what ``check`` does.
        """
        ...

    def check_text(self, text: str) -> None:
        """Raise ``ValueError`` if some of ``text`` cannot be typed, before any of it is."""
        ...

    def type_text(self, text: str) -> None: ...
    def press_key(self, key: str, modifiers: Sequence[str] = ()) -> None: ...
    def resolve_app(self, identifier: str) -> Resolved:
        """The installed application ``identifier`` names, which is never a path or a document.

        Raises ``ValueError`` if there is none.
        """
        ...

    def launch_app(self, resolved: Resolved) -> None:
        """Start what ``resolve_app`` returned, without arguments and without looking again."""
        ...

    def running_app(self, identifier: str) -> Resolved:
        """Like ``resolve_app`` for an application that is open, named as ``frontmost_app`` does."""
        ...

    def focus_app(self, resolved: Resolved) -> None:
        """Bring to the front what ``running_app`` returned."""
        ...

    def screen_windows(self) -> list[ScreenWindow]:
        """Everything on the screen, front to back, for the capture to hide what it must."""
        ...

    def list_windows(self) -> list[WindowInfo]:
        """Open application windows, their application named as ``frontmost_app`` does."""
        ...

    def window_owner_at(self, x: int, y: int) -> str | None:
        """Who would get a click there, named like ``AppInfo`` targets; ``None`` if unknown."""
        ...

    def is_system_shortcut(self, key: str, modifiers: Sequence[str] = ()) -> bool:
        """Whether the press acts on the system, not on the application in front."""
        ...


Shortcuts = Collection[tuple[frozenset[str], str]]  # (required modifiers, key)


def matches_shortcut(shortcuts: Shortcuts, key: str, modifiers: Sequence[str]) -> bool:
    """Extra modifiers do not make a shortcut harmless."""
    held = set(modifiers)
    return any(key.lower() == name and required <= held for required, name in shortcuts)


def validate_key(key: str, modifiers: Sequence[str] = ()) -> tuple[str, tuple[str, ...]]:
    """Check a key press; returns it with repeated modifiers removed."""
    if key not in SPECIAL_KEYS and not (len(key) == 1 and key.isprintable()):
        raise ValueError(f"unknown key: {key!r}")
    unknown = [m for m in modifiers if m not in MODIFIERS]
    if unknown:
        raise ValueError(f"unknown modifier: {unknown[0]!r}")
    return key, tuple(dict.fromkeys(modifiers))


def validate_text(text: str) -> None:
    """Text is typed piece by piece: what would be refused is refused before the first one."""
    if any(unicodedata.category(c) in ("Cc", "Cs") and c not in "\n\r\t" for c in text):
        raise ValueError("o texto tem caracteres de controle que não podem ser digitados")


def validate_button(button: str) -> None:
    if button not in BUTTONS:
        raise ValueError(f"unknown mouse button: {button!r}")


def perform_drag(
    path: Sequence[tuple[int, int]],
    duration: float,
    *,
    check: Callable[[tuple[int, int]], None],
    press: Callable[[tuple[int, int]], None],
    move: Callable[[tuple[int, int]], None],
    release: Callable[[tuple[int, int]], None],
) -> None:
    """Drag along ``path``, asking ``check`` before every step and before the drop.

    ``check`` raises when a point may no longer be touched. Nothing is pressed unless the start
    and the first step pass. Later, the button is released at the last point that still passes,
    or at the start; a release that keeps failing is reported.
    """

    def passes(point: tuple[int, int]) -> bool:
        try:
            check(point)
        except Exception:
            return False
        return True

    for point in path[:2]:  # pressing only to let go where it started would be a click
        check(point)
    reached = [path[0]]
    try:
        press(path[0])
        for point in path[1:]:
            time.sleep(duration / (len(path) - 1))
            check(point)
            move(point)
            reached.append(point)
        check(reached[-1])
    except BaseException:
        safe = next((p for p in reversed(reached) if passes(p)), path[0])
        try:
            if safe != reached[-1]:
                move(safe)
        finally:
            _release(release, safe)
        raise
    _release(release, reached[-1])


def _release(release: Callable[[tuple[int, int]], None], point: tuple[int, int]) -> None:
    for attempt in range(_RELEASE_ATTEMPTS):
        try:
            release(point)
            return
        except Exception as error:
            if attempt == _RELEASE_ATTEMPTS - 1:
                raise ComputerUnavailable(
                    "O botão esquerdo do mouse pode ter ficado pressionado: clique uma vez "
                    "para soltá-lo."
                ) from error
            time.sleep(0.05)


def launch_environment(env: Mapping[str, str], names: Collection[str]) -> dict[str, str]:
    """The variables a launched application gets: those in ``names``, where ``X_*`` is a prefix.

    An allow list, so that no key or token of this process reaches it.
    """
    exact = {name.casefold() for name in names if not name.endswith("*")}
    prefixes = tuple(name[:-1].casefold() for name in names if name.endswith("*"))
    return {
        key: value
        for key, value in env.items()
        if key.casefold() in exact or key.casefold().startswith(prefixes)
    }


def file_identity(path: str) -> tuple[int, ...]:
    """What tells whether ``path`` is still what it was when somebody approved it.

    A folder is its device and inode. A file adds size and times, since it can be rewritten in
    place; the change time cannot be set back without administrator rights.
    """
    status = os.stat(path)
    if stat.S_ISDIR(status.st_mode):
        return status.st_dev, status.st_ino
    return status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns, status.st_ctime_ns


def validate_direction(direction: str) -> None:
    if direction not in DIRECTIONS:
        raise ValueError(f"unknown scroll direction: {direction!r}")


def load_backend(platform: str = sys.platform) -> InputBackend:
    # Imported here: each backend imports this module and needs its own optional extra.
    if platform == "darwin":
        from santobot.computer.macos import MacBackend

        return MacBackend()
    if platform == "win32":
        from santobot.computer.windows import WindowsBackend

        return WindowsBackend()
    if platform == "linux":
        from santobot.computer.linux import LinuxBackend

        return LinuxBackend()
    raise ComputerUnavailable(
        f"O controle do computador não é suportado em {platform!r}; "
        "use macOS, Windows ou Linux com X11."
    )
