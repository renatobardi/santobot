from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from santobot.timeutil import from_iso, now_iso, to_iso, utcnow


def test_utcnow_is_aware_utc() -> None:
    assert utcnow().utcoffset() == timedelta(0)


def test_to_iso_converts_to_utc_with_seconds_precision() -> None:
    dt = datetime(2026, 1, 2, 0, 30, 5, 987654, tzinfo=timezone(timedelta(hours=1)))
    assert to_iso(dt) == "2026-01-01T23:30:05+00:00"


def test_to_iso_treats_naive_as_utc() -> None:
    assert to_iso(datetime(2026, 1, 2, 3, 4, 5)) == "2026-01-02T03:04:05+00:00"


def test_now_iso_round_trips() -> None:
    value = now_iso()
    assert len(value) == 25
    assert to_iso(from_iso(value)) == value


def test_from_iso_naive_is_utc_and_offsets_are_kept() -> None:
    assert from_iso("2026-01-02T03:04:05") == datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    assert from_iso("2026-01-02T03:04:05+02:00") == datetime(2026, 1, 2, 1, 4, 5, tzinfo=UTC)


def test_local_tz_prefers_tz_env_and_knows_dst() -> None:
    from zoneinfo import ZoneInfo

    from santobot.timeutil import local_tz

    assert local_tz({"TZ": "America/New_York"}) == ZoneInfo("America/New_York")


def test_local_tz_reads_the_system_zone_link(tmp_path: Path) -> None:
    from zoneinfo import ZoneInfo

    from santobot.timeutil import local_tz

    link = tmp_path / "localtime"
    link.symlink_to("/var/db/timezone/zoneinfo/America/Sao_Paulo")
    assert local_tz({}, localtime=link) == ZoneInfo("America/Sao_Paulo")


def test_local_tz_falls_back_to_the_current_offset(tmp_path: Path) -> None:
    from santobot.timeutil import local_tz

    zone = local_tz({"TZ": "Not/AZone"}, localtime=tmp_path / "missing")
    assert datetime.now(zone).utcoffset() == datetime.now().astimezone().utcoffset()
