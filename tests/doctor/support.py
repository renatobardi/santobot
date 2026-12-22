"""Shared helpers of the doctor tests."""

from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from santobot.doctor.checks import Context

FAKE = str(Path(__file__).parent / "fake_devin.py")
COMMAND = (sys.executable, FAKE)


def completed(stdout: str = "", code: int = 0) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout, "")


class Runner:
    """Canned `run`: maps a suffix of the argv to a result or an exception."""

    def __init__(self, replies: Mapping[str, Any] | None = None) -> None:
        self.replies = dict(replies or {})
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str]) -> subprocess.CompletedProcess[str]:
        self.calls.append(list(argv))
        line = " ".join(argv)
        for suffix, reply in self.replies.items():
            if line.endswith(suffix):
                if isinstance(reply, BaseException):
                    raise reply
                result: subprocess.CompletedProcess[str] = reply
                return result
        raise FileNotFoundError(argv[0])


def scenario_env(tmp: Path, scenario: dict[str, Any]) -> dict[str, str]:
    record = tmp / "record.jsonl"
    path = tmp / "scenario.json"
    path.write_text(json.dumps({"record": str(record), **scenario}))
    return {"FAKE_ACP_SCENARIO": str(path), "SANTOBOT_HOME": str(tmp / "home" / ".santobot")}


def records(tmp: Path, key: str) -> list[Any]:
    lines = (tmp / "record.jsonl").read_text().splitlines()
    return [entry[key] for entry in map(json.loads, lines) if key in entry]


def context(
    tmp: Path,
    *,
    scenario: dict[str, Any] | None = None,
    binary: str | None = sys.executable,
    platform: str = "darwin",
    run: Runner | None = None,
    env: Mapping[str, str] | None = None,
) -> Context:
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    return Context(
        command=COMMAND,
        binary=binary,
        platform=platform,
        env={**scenario_env(tmp, scenario or {}), **(env or {})},
        home=home,
        run=run or Runner(),
    )
