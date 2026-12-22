from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from santobot.schedule import CronExpr, ScheduleError, next_run, parse_interval, validate

SP = ZoneInfo("America/Sao_Paulo")
NY = ZoneInfo("America/New_York")


def dt(y: int, mo: int, d: int, h: int = 0, mi: int = 0, s: int = 0, tz=UTC, fold=0) -> datetime:
    return datetime(y, mo, d, h, mi, s, tzinfo=tz, fold=fold)


def wall(value: datetime) -> tuple[datetime, timedelta | None]:
    """Wall-clock time plus offset: unambiguous across DST."""
    return value.replace(tzinfo=None), value.utcoffset()


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("30s", timedelta(seconds=30)),
        ("10s", timedelta(seconds=10)),
        ("15m", timedelta(minutes=15)),
        ("2h", timedelta(hours=2)),
        ("1d", timedelta(days=1)),
        ("1h30m", timedelta(hours=1, minutes=30)),
        ("1d2h3m4s", timedelta(days=1, hours=2, minutes=3, seconds=4)),
    ],
)
def test_parse_interval(expr: str, expected: timedelta) -> None:
    assert parse_interval(expr) == expected


@pytest.mark.parametrize(
    "expr",
    ["", "9s", "0m", "5", "m", "1w", "-5m", "1.5h", "30m1h", "1h 30m", "99999d", "1" * 5000 + "s"],
)
def test_parse_interval_rejects(expr: str) -> None:
    with pytest.raises(ScheduleError):
        parse_interval(expr)


@pytest.mark.parametrize(
    "expr",
    [
        "",
        "* * * *",
        "* * * * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * 32 * *",
        "* * * 0 *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "5/15 * * * *",
        "5-1 * * * *",
        "1,,2 * * * *",
        ", * * * *",
        "a * * * *",
        "* * * mon *",
        "* * * * jan",
        "-1 * * * *",
        "1- * * * *",
        "²  * * * *",
        "0 0 31 2 *",
        "0 0 30,31 feb *",
        "0 0 31 4,6,9,11 *",
        "*/" + "1" * 5000 + " * * * *",
        "1" * 5000 + " * * * *",
    ],
)
def test_cron_parse_rejects(expr: str) -> None:
    with pytest.raises(ScheduleError):
        CronExpr.parse(expr)


@pytest.mark.parametrize(
    ("expr", "after", "expected"),
    [
        ("* * * * *", dt(2026, 1, 1, 10, 0, 30), dt(2026, 1, 1, 10, 1)),
        ("* * * * *", dt(2026, 1, 1, 10, 0), dt(2026, 1, 1, 10, 1)),
        ("*/15 * * * *", dt(2026, 1, 1, 10, 46), dt(2026, 1, 1, 11, 0)),
        ("10-40/15 * * * *", dt(2026, 1, 1, 10, 26), dt(2026, 1, 1, 10, 40)),
        ("0,30 9-17 * * *", dt(2026, 1, 1, 17, 30), dt(2026, 1, 2, 9, 0)),
        ("0 0 1 JAN *", dt(2026, 1, 1), dt(2027, 1, 1)),
        ("0 12 * * Mon-fri", dt(2026, 1, 2, 12, 0), dt(2026, 1, 5, 12, 0)),
        ("0 0 * * 0", dt(2026, 1, 1), dt(2026, 1, 4)),
        ("0 0 * * 7", dt(2026, 1, 1), dt(2026, 1, 4)),
        ("0 0 * * sat-7", dt(2026, 1, 3), dt(2026, 1, 4)),
        # both day fields restricted: either matches
        ("0 0 13 * fri", dt(2026, 1, 1), dt(2026, 1, 2)),
        ("0 0 13 * fri", dt(2026, 1, 9), dt(2026, 1, 13)),
        ("0 0 31 2 mon", dt(2026, 1, 1), dt(2026, 2, 2)),
        ("0 0 29 2 *", dt(2096, 3, 1), dt(2104, 2, 29)),
    ],
)
def test_cron_next_after(expr: str, after: datetime, expected: datetime) -> None:
    result = CronExpr.parse(expr).next_after(after)
    assert result == expected
    assert result.tzinfo is after.tzinfo


def test_cron_uses_local_wall_clock_of_tz() -> None:
    result = next_run("cron", "0 9 * * *", after=dt(2026, 1, 1, 13, 0), tz=SP)
    assert result is not None
    assert wall(result) == (datetime(2026, 1, 2, 9, 0), timedelta(hours=-3))


def test_cron_skips_nonexistent_spring_forward_time() -> None:
    # 2026-03-08 02:00 -> 03:00 in New York
    result = CronExpr.parse("30 2 * * *").next_after(dt(2026, 3, 8, 0, 0, tz=NY))
    assert wall(result) == (datetime(2026, 3, 9, 2, 30), timedelta(hours=-4))


def test_cron_fires_once_on_ambiguous_fall_back_time() -> None:
    # 2026-11-01 01:00-02:00 happens twice in New York
    cron = CronExpr.parse("30 1 * * *")
    first = cron.next_after(dt(2026, 11, 1, 0, 0, tz=NY))
    assert wall(first) == (datetime(2026, 11, 1, 1, 30), timedelta(hours=-4))
    assert wall(cron.next_after(first))[0] == datetime(2026, 11, 2, 1, 30)
    # asked from inside the repeated hour: the second occurrence does not fire
    again = cron.next_after(dt(2026, 11, 1, 1, 10, tz=NY, fold=1))
    assert wall(again)[0] == datetime(2026, 11, 2, 1, 30)


Ref = Callable[[datetime], bool]

# (expression, hand-written predicate over a local datetime)
REFERENCE: list[tuple[str, Ref]] = [
    ("* * * * *", lambda t: True),
    ("*/7 * * * *", lambda t: t.minute % 7 == 0),
    ("5,35 */3 * * *", lambda t: t.minute in (5, 35) and t.hour % 3 == 0),
    ("0 1-3 * * *", lambda t: t.minute == 0 and t.hour in (1, 2, 3)),
    ("30 2 * * *", lambda t: (t.hour, t.minute) == (2, 30)),
    ("15 23 * * sun,wed", lambda t: (t.hour, t.minute) == (23, 15) and t.isoweekday() in (7, 3)),
    ("0 0 9 * sat", lambda t: (t.hour, t.minute) == (0, 0) and (t.day == 9 or t.isoweekday() == 6)),
    ("45 */6 1-7/2 mar,nov *", lambda t: t.minute == 45 and t.hour % 6 == 0
     and t.day in (1, 3, 5, 7) and t.month in (3, 11)),
]  # fmt: skip

STARTS = [
    dt(2026, 1, 1, 0, 0, 1),
    dt(2026, 2, 27, 22, 59, 59, tz=SP),
    dt(2026, 3, 7, 23, 50, tz=NY),
    dt(2026, 3, 8, 1, 59, tz=NY),
    dt(2026, 10, 31, 23, 30, tz=NY),
    dt(2026, 11, 1, 1, 30, tz=NY),
    dt(2026, 11, 1, 1, 30, tz=NY, fold=1),
    dt(2026, 7, 8, 12, 0, tz=timezone(timedelta(hours=5, minutes=30))),
]


def brute_force(match: Ref, after: datetime, end: datetime) -> datetime | None:
    """Walk real minutes; the repeated (fold=1) hour never fires, gaps never occur."""
    instant = after.astimezone(UTC).replace(second=0, microsecond=0)
    while instant < end:
        instant += timedelta(minutes=1)
        local = instant.astimezone(after.tzinfo)
        if not local.fold and match(local):
            return local
    return None


@pytest.mark.parametrize(("expr", "match"), REFERENCE, ids=[r[0] for r in REFERENCE])
def test_cron_agrees_with_brute_force(expr: str, match: Ref) -> None:
    cron = CronExpr.parse(expr)
    for start in STARTS:
        current = start
        for _ in range(5):
            result = cron.next_after(current)
            assert result.astimezone(UTC) > current.astimezone(UTC)
            assert match(result)
            window_end = current.astimezone(UTC) + timedelta(days=4)
            expected = brute_force(match, current, window_end)
            if expected is None:
                assert result.astimezone(UTC) >= window_end
            else:
                assert wall(result) == wall(expected), (expr, start)
            current = result


def test_next_run_interval_is_absolute_time_across_dst() -> None:
    after = dt(2026, 3, 8, 1, 30, tz=NY)
    result = next_run("interval", "1h", after=after, tz=NY)
    assert result is not None
    assert wall(result) == (datetime(2026, 3, 8, 3, 30), timedelta(hours=-4))


def test_next_run_once() -> None:
    after = dt(2026, 1, 1, 12, 0)
    future = next_run("once", "2026-01-01T10:00:00", after=after, tz=SP)
    assert future is not None
    assert wall(future) == (datetime(2026, 1, 1, 10, 0), timedelta(hours=-3))
    assert next_run("once", "2026-01-01T12:00:01Z", after=after, tz=SP) == dt(2026, 1, 1, 12, 0, 1)
    # missed or exactly now: never fires late
    assert next_run("once", "2026-01-01T12:00:00+00:00", after=after, tz=SP) is None
    assert next_run("once", "2026-01-01T08:59:00", after=after, tz=SP) is None


@pytest.mark.parametrize(
    ("kind", "expr"),
    [("cron", "*/5 * * * *"), ("interval", "1h30m"), ("once", "2020-01-01 10:00")],
)
def test_validate_accepts(kind: str, expr: str) -> None:
    validate(kind, expr)


@pytest.mark.parametrize(
    ("kind", "expr", "message"),
    [
        ("cron", "0 0 31 2 *", "nunca ocorre"),
        ("cron", "* *", "5 campos"),
        ("interval", "1s", "mínimo"),
        ("once", "amanhã", "data e hora"),
        ("once", "2026-01-01", "data e hora"),
        ("weekly", "1d", "Tipo"),
    ],
)
def test_validate_rejects_in_portuguese(kind: str, expr: str, message: str) -> None:
    with pytest.raises(ScheduleError, match=message):
        validate(kind, expr)


def test_next_run_unknown_kind() -> None:
    with pytest.raises(ScheduleError):
        next_run("weekly", "1d", after=dt(2026, 1, 1), tz=UTC)
