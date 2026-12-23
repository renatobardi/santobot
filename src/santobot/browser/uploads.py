"""The files an upload sends: read once, after the person agreed, and sent from a private copy."""

from __future__ import annotations

import hashlib
import os
import secrets
import shutil
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from santobot.paths import ensure_private_dir

MAX_FILES = 5
_MAX_BYTES = 20 * 1024 * 1024
_CHANGED = "the file changed while waiting: ask again"
# Another name, perhaps in SantoBot's own data or where the agent's rules do not let it read.
_LINKED = "the file has more than one hard link: not uploaded; make a copy of it and send that"


class UploadError(Exception):
    """A file that is not sent; the message is shown to the agent."""


@dataclass(frozen=True)
class Seen:
    """A file as the person is told of it."""

    path: Path  # resolved: what is opened
    size: int
    stamp: tuple[int, int, int, int]


def _stamp(found: os.stat_result) -> tuple[int, int, int, int]:
    return found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns


def look(path: Path) -> Seen:
    """What is at ``path``, a resolved one, without opening it."""
    try:
        found = path.lstat()
    except OSError as error:
        raise UploadError("not a regular file that can be read") from error
    if not stat.S_ISREG(found.st_mode):  # a folder, a link, a pipe, a device
        raise UploadError("not a regular file: folders are not uploaded either")
    if found.st_nlink > 1:
        raise UploadError(_LINKED)
    if found.st_size > _MAX_BYTES:
        raise UploadError(f"a file may have at most {_MAX_BYTES // 2**20} MB")
    return Seen(path, found.st_size, _stamp(found))


def read(seen: Seen) -> bytes:
    """The bytes of the very file that was looked at."""
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    # Not on Windows: follow no link put there meanwhile, and wait on no pipe.
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(seen.path, flags), "rb") as file:
            opened = os.fstat(file.fileno())
            if opened.st_nlink > 1:
                raise UploadError(_LINKED)
            if _stamp(opened) != seen.stamp:
                raise UploadError(_CHANGED)
            content = file.read(seen.size + 1)
    except OSError as error:
        raise UploadError(_CHANGED) from error
    if len(content) != seen.size:
        raise UploadError(_CHANGED)
    return content


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def stage(folder: Path, files: Sequence[tuple[str, bytes]]) -> list[str]:
    """Copies under their own names, for the browser to read: it takes paths, and reads them
    when the page does, which may be long after.
    """
    batch = ensure_private_dir(folder) / secrets.token_hex(8)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    paths = []
    for number, (name, content) in enumerate(files):
        place = ensure_private_dir(batch / str(number)) / name  # two may share a name
        with os.fdopen(os.open(place, flags, 0o600), "wb") as copy:
            copy.write(content)
        paths.append(str(place.resolve()))
    return paths


def clear(folder: Path) -> None:
    shutil.rmtree(folder, ignore_errors=True)
