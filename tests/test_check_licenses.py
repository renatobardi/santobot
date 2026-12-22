from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).parent.parent / "scripts" / "check_licenses.py"
_spec = importlib.util.spec_from_file_location("check_licenses", _SCRIPT)
assert _spec is not None and _spec.loader is not None
check_licenses = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_licenses)

MIT_TEXT = """MIT License
Copyright (c) 2013-2026, Someone

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY.
"""

BSD_TEXT = """Copyright (c) 2014, Al Sweigart
All rights reserved.

Redistribution and use in source and binary forms, with or without
modification, are permitted provided that the following conditions are met:

* Redistributions of source code must retain the above copyright notice, this
  list of conditions and the following disclaimer.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS"
AND ANY EXPRESS OR IMPLIED WARRANTIES ARE DISCLAIMED. IN NO EVENT SHALL THE
COPYRIGHT HOLDER BE LIABLE FOR ANY DAMAGES (INCLUDING, BUT NOT LIMITED TO,
PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR
BUSINESS INTERRUPTION) HOWEVER CAUSED.
"""

APACHE_TEXT = """Apache License
Version 2.0, January 2004

TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION

You must give any other recipients a copy of this License; and
You must cause any modified files to carry prominent notices; and
such notices; within the Source form or documentation; or, within a display.
"""

GPL = "GNU General Public License v3 or later (GPLv3+)"


@pytest.mark.parametrize(
    "value",
    [
        "MIT",
        "MIT License",
        "BSD License",
        "BSD-3-Clause",
        "BSD-2-Clause",
        "0BSD",
        "Apache-2.0",
        "Apache Software License",
        "PSF-2.0",
        "Python Software Foundation License",
        "MIT; MIT License",
        "BSD; BSD License",
        "PSF; Python Software Foundation License",  # pywin32 (Windows closure)
        "BSD 3-clause; BSD License",  # pywinauto
        "MIT AND PSF-2.0",
        "Apache-2.0 OR BSD-2-Clause",
        "GPL-3.0 OR MIT",
        "(Apache-2.0 OR GPL-2.0) AND MIT",
        "MIT License; " + MIT_TEXT,
        MIT_TEXT,
        BSD_TEXT,
        "BSD License; " + BSD_TEXT,
        APACHE_TEXT,
    ],
)
def test_allowed(value: str) -> None:
    assert check_licenses.is_allowed(value) is True


@pytest.mark.parametrize(
    "value",
    [
        "ISC",
        f"{GPL}; GPLv3+",
        f"<BSD license text>; {GPL}",
        f"{BSD_TEXT}; {GPL}",
        f"{APACHE_TEXT}; {GPL}",
        MIT_TEXT + "\nAlternatively, under the GNU General Public License.",
        "Mozilla Public License 2.0 (MPL 2.0)",
        "LGPL-3.0",
        "UNKNOWN",
        "",
        "   ",
        "MIT; UNKNOWN",
        "MIT;",
        "MIT AND GPL-3.0",
        "(MIT OR Apache-2.0) AND GPL-2.0",
        "MIT AND",
        "(MIT",
        "MIT) OR (GPL-3.0",
        "Apache-2.0 WITH LLVM-exception",
        "MIT License\nCopyright (c) 2026, Someone",
        "Proprietary, MIT-like",
    ],
)
def test_rejected(value: str) -> None:
    assert check_licenses.is_allowed(value) is False


def pkg(name: str, license_: str, version: str = "1.0") -> dict[str, str]:
    return {"Name": name, "Version": version, "License": license_}


def test_find_violations() -> None:
    packages = [pkg("ok", "MIT"), pkg("PyMsgBox", GPL, "2.0"), {"Name": "bare", "Version": "1"}]
    assert check_licenses.find_violations(packages) == [
        ("PyMsgBox", "2.0", GPL),
        ("bare", "1", ""),
    ]


def test_ignore_is_case_and_separator_insensitive() -> None:
    packages = [pkg("My_Own-Pkg", "Proprietary"), pkg("other", "ISC")]
    assert check_licenses.find_violations(packages, ignore=["my-own_pkg"]) == [
        ("other", "1.0", "ISC")
    ]


def test_cli_file_ok(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "licenses.json"
    path.write_text(json.dumps([pkg("a", "MIT"), pkg("santobot", "x")]), encoding="utf-8")
    assert check_licenses.main([str(path), "--ignore", "santobot"]) == 0
    assert "OK" in capsys.readouterr().out


def test_cli_stdin_violations(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = [pkg("gplthing", f"{GPL};\n  Copyright Mickaël"), pkg("b", "ISC"), pkg("c", "ISC")]
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(data)))
    assert check_licenses.main(["--ignore", "c"]) == 1
    out = capsys.readouterr().out
    assert "gplthing" in out and "ISC" in out
    assert out.isascii()  # must print on any console code page
    assert len([line for line in out.splitlines() if "gplthing" in line]) == 1


def test_cli_empty_report_fails(tmp_path: Path) -> None:
    path = tmp_path / "licenses.json"
    path.write_text("[]", encoding="utf-8")
    assert check_licenses.main([str(path)]) == 1


# --- static assets ---------------------------------------------------------------------------

VENDOR = Path(__file__).parent.parent / "src" / "santobot" / "web" / "static" / "vendor"
OFL_TEXT = (VENDOR / "InterVariable.LICENSE").read_text(encoding="utf-8")
ISC_TEXT = (VENDOR / "lucide.LICENSE").read_text(encoding="utf-8")


def vendor(tmp_path: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        (tmp_path / name).write_text(content, encoding="utf-8")
    return tmp_path


def test_the_shipped_vendor_folder_is_covered() -> None:
    names = {path.name for path in VENDOR.iterdir()}
    assert {"InterVariable.woff2", "lucide.svg", "htmx.min.js"} <= names
    assert check_licenses.asset_violations(VENDOR) == []


def test_asset_without_a_license_file_is_a_violation(tmp_path: Path) -> None:
    folder = vendor(tmp_path, {"thing.min.js": "x"})
    assert check_licenses.asset_violations(folder) == [("thing.min.js", "no thing.LICENSE")]


@pytest.mark.parametrize(
    ("name", "text", "allowed"),
    [
        ("font.woff2", OFL_TEXT, True),
        ("icons.svg", ISC_TEXT, True),
        ("lib.js", MIT_TEXT, True),
        ("lib.js", OFL_TEXT, False),  # the exceptions are for fonts and icons only
        ("lib.js", ISC_TEXT, False),
        ("font.woff2", ISC_TEXT, False),
        ("font.woff2", "GNU GENERAL PUBLIC LICENSE Version 3", False),
        ("font.woff2", "", False),
    ],
)
def test_asset_license_must_fit_the_kind_of_file(
    tmp_path: Path, name: str, text: str, allowed: bool
) -> None:
    folder = vendor(tmp_path, {name: "x", name.split(".")[0] + ".LICENSE": text})
    assert (check_licenses.asset_violations(folder) == []) is allowed


def test_cli_assets(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert check_licenses.main(["--assets", str(VENDOR)]) == 0
    assert "OK" in capsys.readouterr().out
    folder = vendor(tmp_path, {"thing.js": "x"})
    assert check_licenses.main(["--assets", str(folder)]) == 1
    assert "thing.js" in capsys.readouterr().out
