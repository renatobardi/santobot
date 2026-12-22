from __future__ import annotations

from santobot.doctor import CheckResult, DoctorReport, Status, exit_code, render
from santobot.permissions.engine import Effect, TableRow


def result(status: Status, key: str = "k", issue: int | None = 2) -> CheckResult:
    return CheckResult(key, issue, f"Título {key}", status, "linha um\nlinha dois")


def report(*statuses: Status, table: tuple[TableRow, ...] | None = None) -> DoctorReport:
    return DoctorReport(tuple(result(s, s.value) for s in statuses), table)


def test_exit_code_is_one_only_on_failure() -> None:
    assert exit_code(report(Status.OK, Status.WARN, Status.SKIP)) == 0
    assert exit_code(report(Status.OK, Status.FAIL)) == 1
    assert exit_code(report()) == 0


def test_plain_render_uses_words_and_no_ansi() -> None:
    text = render(report(*Status), color=False)
    assert "\x1b" not in text
    lines = text.splitlines()
    for word, key in (("OK", "ok"), ("FALHOU", "fail"), ("AVISO", "warn"), ("N/V", "skip")):
        line = next(line for line in lines if f"Título {key}" in line)
        assert line.startswith(word)
        assert "#2" in line
    assert "    linha um" in lines
    assert "    linha dois" in lines
    assert lines[-1] == "Resumo: 1 OK, 1 falha(s), 1 aviso(s), 1 não verificado(s)"


def test_coloured_render_uses_markers() -> None:
    text = render(report(*Status), color=True)
    for code, marker in (("32", "✔"), ("31", "✘"), ("33", "!"), ("90", "\u2013")):
        assert f"\x1b[{code}m{marker}\x1b[0m" in text


def test_issue_is_omitted_when_absent() -> None:
    text = render(DoctorReport((result(Status.OK, issue=None),), None), color=False)
    assert "#" not in text


def test_policy_table_is_rendered() -> None:
    table = (
        TableRow("Ler arquivos", Effect.ALLOW, "agente"),
        TableRow("Exec(rm)", Effect.DENY, "organização"),
        TableRow("Modo total", Effect.ASK, "padrão"),
    )
    lines = render(report(Status.OK, table=table), color=False).splitlines()
    assert "Categorias efetivas nesta máquina" in lines
    row = next(line for line in lines if "Exec(rm)" in line)
    assert "bloqueado" in row and "organização" in row
    assert any("Ler arquivos" in line and "liberado" in line for line in lines)
    assert any("Modo total" in line and "pergunta" in line for line in lines)


def test_no_table_heading_without_table() -> None:
    assert "Categorias efetivas" not in render(report(Status.OK), color=False)
