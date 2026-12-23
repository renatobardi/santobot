from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from santobot import __version__, cli
from santobot.doctor import CheckResult, DoctorReport, Status
from santobot.web.server import Running


def test_version(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main(["--version"])
    assert exit_.value.code == 0
    assert capsys.readouterr().out == f"santobot {__version__}\n"


def test_a_command_is_required(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_:
        cli.main([])
    assert exit_.value.code == 2
    assert "comando" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("flags", "options"),
    [
        ([], {"live": False, "probe_policy": False}),
        (["--live", "--probe-policy"], {"live": True, "probe_policy": True}),
    ],
)
@pytest.mark.parametrize(("status", "code"), [(Status.OK, 0), (Status.FAIL, 1)])
def test_doctor(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    options: dict[str, bool],
    status: Status,
    code: int,
) -> None:
    asked: list[dict[str, Any]] = []

    async def fake_doctor(**kwargs: Any) -> DoctorReport:
        asked.append(kwargs)
        return DoctorReport((CheckResult("k", 6, "Devin CLI", status, "detalhe"),), None)

    monkeypatch.setattr(cli, "run_doctor", fake_doctor)
    assert cli.main(["doctor", *flags]) == code
    assert asked == [options]
    out = capsys.readouterr().out
    assert "Devin CLI" in out and "\x1b[" not in out  # not a terminal


@pytest.mark.parametrize(("flags", "colour"), [([], True), (["--no-color"], False)])
def test_doctor_colour_on_a_terminal(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    flags: list[str],
    colour: bool,
) -> None:
    async def fake_doctor(**kwargs: Any) -> DoctorReport:
        return DoctorReport((CheckResult("k", 6, "t", Status.OK, "d"),), None)

    monkeypatch.setattr(cli, "run_doctor", fake_doctor)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    cli.main(["doctor", *flags])
    assert ("\x1b[" in capsys.readouterr().out) is colour


def test_serve_prints_the_link(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    calls: list[tuple[Path, bool, bool]] = []

    async def fake_serve(
        home: Path, *, open_browser: bool, ready: Callable[[Running], None], scripts: bool = False
    ) -> None:
        calls.append((home, open_browser, scripts))
        ready(Running("http://127.0.0.1:5/?token=abc", "abc", 5, scripts))
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "serve", fake_serve)
    monkeypatch.setenv("SANTOBOT_HOME", str(tmp_path / "padrao"))
    assert cli.main(["serve"]) == 0
    assert cli.main(["serve", "--home", str(tmp_path), "--open"]) == 0
    assert calls == [(tmp_path / "padrao", False, False), (tmp_path, True, False)]
    plain = capsys.readouterr().out
    assert "em seu nome" not in plain
    first, second, *_ = plain.splitlines()
    assert first == "SantoBot em http://127.0.0.1:5/?token=abc"
    assert "Ctrl-C" in second
    assert cli.main(["serve", "--scripts"]) == 0
    assert calls[-1] == (tmp_path / "padrao", False, True)
    warning = capsys.readouterr().out.splitlines()[2]
    assert "em seu nome" in warning and "Total (perigoso)" in warning
