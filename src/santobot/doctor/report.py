"""The doctor's result model and its text rendering."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from enum import StrEnum

from santobot.permissions.engine import Effect, TableRow


class Status(StrEnum):
    OK = "ok"
    FAIL = "fail"
    WARN = "warn"
    SKIP = "skip"  # not verified


@dataclass(frozen=True)
class CheckResult:
    key: str
    issue: int | None
    title: str
    status: Status
    detail: str


@dataclass(frozen=True)
class DoctorReport:
    results: tuple[CheckResult, ...]
    policy_table: tuple[TableRow, ...] | None


# status -> (marker, ANSI colour, plain word)
_STYLES = {
    Status.OK: ("✔", "32", "OK"),
    Status.FAIL: ("✘", "31", "FALHOU"),
    Status.WARN: ("!", "33", "AVISO"),
    Status.SKIP: ("\u2013", "90", "N/V"),
}
_EFFECTS_PT = {Effect.ALLOW: "liberado", Effect.ASK: "pergunta", Effect.DENY: "bloqueado"}


def _table(rows: tuple[TableRow, ...]) -> list[str]:
    cells = [("Categoria", "Efeito", "Origem")]
    cells += [(row.label, _EFFECTS_PT[row.effect], row.source) for row in rows]
    label, effect = (max(len(line[i]) for line in cells) for i in (0, 1))
    return [f"  {a:<{label}}  {b:<{effect}}  {c}" for a, b, c in cells]


def render(report: DoctorReport, *, color: bool) -> str:
    lines = []
    for result in report.results:
        marker, code, word = _STYLES[result.status]
        prefix = f"\x1b[{code}m{marker}\x1b[0m" if color else f"{word:<6}"
        issue = f"#{result.issue} " if result.issue else ""
        lines.append(f"{prefix} {issue}{result.title}")
        lines += [f"    {line}" for line in result.detail.splitlines()]
    if report.policy_table is not None:
        lines += ["", "Categorias efetivas nesta máquina", *_table(report.policy_table)]
    count = Counter(result.status for result in report.results)
    lines += [
        "",
        f"Resumo: {count[Status.OK]} OK, {count[Status.FAIL]} falha(s), "
        f"{count[Status.WARN]} aviso(s), {count[Status.SKIP]} não verificado(s)",
    ]
    return "\n".join(lines)


def exit_code(report: DoctorReport) -> int:
    return 1 if any(result.status is Status.FAIL for result in report.results) else 0
