"""UTC timestamps in one canonical text form: ``YYYY-MM-DDTHH:MM:SS+00:00``."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Mapping
from datetime import UTC, datetime, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


def utcnow() -> datetime:
    return datetime.now(UTC)


def _aware(dt: datetime) -> datetime:
    """Naive datetimes are taken to be UTC already."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt


def to_iso(dt: datetime) -> str:
    return _aware(dt).astimezone(UTC).isoformat(timespec="seconds")


def now_iso() -> str:
    return to_iso(utcnow())


def from_iso(s: str) -> datetime:
    return _aware(datetime.fromisoformat(s))


def local_tz(
    env: Mapping[str, str] = os.environ, *, localtime: Path = Path("/etc/localtime")
) -> tzinfo:
    """The user's timezone, as a named zone when it can be found (so DST is known).

    Falls back to the current fixed UTC offset (always the case on Windows), which is
    right today but does not follow a later DST change until the app restarts.
    """
    names = [env.get("TZ", "")]
    with contextlib.suppress(OSError):
        _, found, key = os.readlink(localtime).partition("zoneinfo/")
        names.append(key if found else "")
    for name in filter(None, names):
        with contextlib.suppress(ZoneInfoNotFoundError, ValueError):
            return ZoneInfo(name)
    fixed = datetime.now().astimezone().tzinfo
    assert fixed is not None  # astimezone() always attaches one
    return fixed
