"""UTC timestamps in one canonical text form: ``YYYY-MM-DDTHH:MM:SS+00:00``."""

from __future__ import annotations

from datetime import UTC, datetime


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
