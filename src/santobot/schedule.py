"""Pure schedule maths for routines: cron, interval and one-shot expressions."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo

_MIN_INTERVAL = timedelta(seconds=10)
_MAX_INTERVAL = timedelta(days=3650)  # keeps "now + interval" inside datetime's range
_INTERVAL = re.compile(r"(?:(\d{1,9})d)?(?:(\d{1,9})h)?(?:(\d{1,9})m)?(?:(\d{1,9})s)?", re.ASCII)
_CRON_PART = re.compile(r"(\*|([0-9a-z]{1,4})(?:-([0-9a-z]{1,4}))?)(?:/([0-9]{1,4}))?")

_MONTHS = {
    n: i
    for i, n in enumerate(
        ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1
    )
}
_WEEKDAYS = {n: i for i, n in enumerate(["sun", "mon", "tue", "wed", "thu", "fri", "sat"])}
_MAX_MONTH_DAYS = (31, 29, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31)
# Longest gap between two matches of a satisfiable expression: Feb 29 around 2100.
_SEARCH_DAYS = 9 * 366


class ScheduleError(ValueError):
    """Invalid schedule expression; the message is shown to the user (PT-BR)."""


def parse_interval(expr: str) -> timedelta:
    """Parse "30s", "15m", "2h", "1d" or a combination such as "1h30m"."""
    match = _INTERVAL.fullmatch(expr)
    if not expr or match is None:
        raise ScheduleError(f"Intervalo inválido: {expr[:40]!r}. Exemplos: 30s, 15m, 2h, 1h30m.")
    days, hours, minutes, seconds = (int(group or 0) for group in match.groups())
    total = timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    if not _MIN_INTERVAL <= total <= _MAX_INTERVAL:
        raise ScheduleError("Intervalo fora do limite: mínimo 10s, máximo 3650d.")
    return total


def _value(token: str, low: int, high: int, names: dict[str, int], label: str) -> int:
    value = names.get(token)
    if value is None:
        value = int(token) if token.isdecimal() else -1
    if not low <= value <= high:
        raise ScheduleError(f"Valor inválido no campo {label}: {token!r} ({low}-{high}).")
    return value


def _field(
    text: str, low: int, high: int, label: str, names: dict[str, int] | None = None
) -> frozenset[int]:
    values: set[int] = set()
    for part in text.lower().split(","):
        match = _CRON_PART.fullmatch(part)
        if match is None:
            raise ScheduleError(f"Sintaxe inválida no campo {label}: {part!r}.")
        base, first, last, step_text = match.groups()
        if base == "*":
            start, end = low, high
        else:
            start = _value(first, low, high, names or {}, label)
            end = start if last is None else _value(last, low, high, names or {}, label)
            if step_text is not None and last is None:
                raise ScheduleError(f"Passo exige '*' ou intervalo no campo {label}: {part!r}.")
        step = int(step_text or 1)
        if step == 0 or start > end:
            raise ScheduleError(f"Intervalo ou passo inválido no campo {label}: {part!r}.")
        values.update(range(start, end + 1, step))
    return frozenset(values)


@dataclass(frozen=True)
class CronExpr:
    """A five-field cron expression, evaluated against local wall-clock time."""

    minutes: tuple[int, ...]
    hours: tuple[int, ...]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = Sunday
    either_day: bool  # both day fields restricted: a day matching either one counts

    @classmethod
    def parse(cls, expr: str) -> CronExpr:
        fields = expr.split()
        if len(fields) != 5:
            raise ScheduleError("Expressão cron precisa de 5 campos: min hora dia mês dia-semana.")
        minute, hour, day, month, weekday = fields
        days = _field(day, 1, 31, "dia")
        months = _field(month, 1, 12, "mês", _MONTHS)
        either_day = day != "*" and weekday != "*"
        if not either_day and min(days) > max(_MAX_MONTH_DAYS[m - 1] for m in months):
            raise ScheduleError(f"A expressão {expr!r} nunca ocorre.")
        return cls(
            minutes=tuple(sorted(_field(minute, 0, 59, "minuto"))),
            hours=tuple(sorted(_field(hour, 0, 23, "hora"))),
            days=days,
            months=months,
            weekdays=frozenset(v % 7 for v in _field(weekday, 0, 7, "dia-semana", _WEEKDAYS)),
            either_day=either_day,
        )

    def next_after(self, after: datetime) -> datetime:
        """First match strictly after `after` (tz-aware), in the same timezone.

        Wall-clock times skipped by DST never match; repeated ones match only
        on their first occurrence.
        """
        tz = after.tzinfo
        after_utc = after.astimezone(UTC)
        start = after.replace(tzinfo=None)
        day = start.date()
        for _ in range(_SEARCH_DAYS):
            if day.month not in self.months:
                day = (day.replace(day=1) + timedelta(days=32)).replace(day=1)
                continue
            if self._matches_day(day):
                for hour in self.hours:
                    if day == start.date() and hour < start.hour:
                        continue
                    for minute in self.minutes:
                        local = datetime.combine(day, time(hour, minute))
                        if local <= start:
                            continue
                        result = local.replace(tzinfo=tz)
                        # Compare in UTC: same-zone comparison ignores DST folds.
                        instant = result.astimezone(UTC)
                        exists = instant.astimezone(tz).replace(tzinfo=None) == local
                        if exists and instant > after_utc:
                            return result
            day += timedelta(days=1)
        raise ScheduleError("Nenhuma ocorrência encontrada para a expressão cron.")

    def _matches_day(self, day: date) -> bool:
        in_month = day.day in self.days
        in_week = day.isoweekday() % 7 in self.weekdays
        return in_month or in_week if self.either_day else in_month and in_week


def _parse_once(expr: str) -> datetime:
    try:
        if "T" not in expr and " " not in expr:  # a bare date has no time of day
            raise ValueError(expr)
        return datetime.fromisoformat(expr)
    except ValueError:
        raise ScheduleError(
            f"Informe data e hora no formato ISO-8601 (2026-01-31T14:30): {expr[:40]!r}."
        ) from None


def validate(kind: str, expr: str) -> None:
    """Raise ScheduleError unless `expr` is a valid schedule of the given kind."""
    if kind == "cron":
        CronExpr.parse(expr)
    elif kind == "interval":
        parse_interval(expr)
    elif kind == "once":
        _parse_once(expr)
    else:
        raise ScheduleError(f"Tipo de agendamento desconhecido: {kind!r}.")


def next_run(kind: str, expr: str, *, after: datetime, tz: tzinfo) -> datetime | None:
    """Next firing strictly after `after`, in `tz`; None if a one-shot is in the past."""
    validate(kind, expr)
    if kind == "cron":
        return CronExpr.parse(expr).next_after(after.astimezone(tz))
    if kind == "interval":
        # Elapsed time, not wall-clock: add in UTC so DST does not stretch it.
        return (after.astimezone(UTC) + parse_interval(expr)).astimezone(tz)
    when = _parse_once(expr)
    if when.tzinfo is None:
        when = when.replace(tzinfo=tz)
    instant = when.astimezone(UTC)
    # A missed one-shot must not fire late.
    return instant.astimezone(tz) if instant > after.astimezone(UTC) else None
