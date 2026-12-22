"""Fail when a shipped dependency has a license other than MIT, BSD, Apache or PSF.

Reads the output of `pip-licenses --format=json` from a file or stdin.
Anything not positively recognised is a violation.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Collection
from pathlib import Path

_ALLOWED_NAMES = frozenset(
    {
        "mit",
        "mit license",
        "mit-0",
        "bsd",
        "bsd license",
        "0bsd",
        "bsd-2-clause",
        "bsd-3-clause",
        "bsd 3-clause",
        "apache-2.0",
        "apache 2.0",
        "apache license 2.0",
        "apache license, version 2.0",
        "apache software license",
        "psf",
        "psf-2.0",
        "psf license",
        "python software foundation license",
    }
)

# Sentences that identify a license when its whole text sits in the field.
_TEXT_MARKERS = (
    (  # MIT
        "permission is hereby granted, free of charge, to any person obtaining a copy",
        "to deal in the software without restriction",
    ),
    (  # BSD
        "redistribution and use in source and binary forms, with or without modification, "
        "are permitted provided that",
    ),
    (  # Apache
        "apache license version 2.0",
        "terms and conditions for use, reproduction, and distribution",
    ),
)
# Disqualify a recognised text: another license or an extra restriction rides along.
_FORBIDDEN_IN_TEXT = (
    "general public license",
    "gpl",
    "mozilla public",
    "commons clause",
    "noncommercial",
    "non-commercial",
    "all advertising materials",
    "shall be used for good",
)
# ";" separates pip-licenses sources, but also occurs inside the BSD and Apache texts.
_PROSE_SEMICOLON = re.compile(
    r"(?<=goods or services);|(?<=data, or profits);|;(?= (?:and|within|or, within)\b)",
    re.IGNORECASE,
)


def _is_license_text(text: str) -> bool:
    if any(word in text for word in _FORBIDDEN_IN_TEXT):
        return False
    return any(all(marker in text for marker in markers) for markers in _TEXT_MARKERS)


def _eval_expression(expression: str) -> bool:
    """Evaluate an SPDX-like AND/OR expression; malformed input is not allowed."""
    tokens: list[str] = re.findall(r"\(|\)|[^\s()]+", expression)
    position = 0

    def peek() -> str | None:
        return tokens[position] if position < len(tokens) else None

    def take() -> str:
        nonlocal position
        position += 1
        return tokens[position - 1]

    def atom() -> bool:
        if peek() == "(":
            take()
            value = either()
            if peek() != ")":
                raise ValueError("unbalanced parentheses")
            take()
            return value
        words: list[str] = []
        while peek() not in (None, "(", ")", "AND", "OR"):
            words.append(take())
        if not words:
            raise ValueError("missing license name")
        return " ".join(words).lower() in _ALLOWED_NAMES

    def both() -> bool:
        value = atom()
        while peek() == "AND":
            take()
            value = atom() and value
        return value

    def either() -> bool:
        value = both()
        while peek() == "OR":
            take()
            value = both() or value
        return value

    try:
        result = either()
    except ValueError:
        return False
    return result and position == len(tokens)


def _part_allowed(part: str) -> bool:
    lowered = part.lower()
    return lowered in _ALLOWED_NAMES or _is_license_text(lowered) or _eval_expression(part)


def is_allowed(license_field: str) -> bool:
    """True only if every ";"-separated part of the field is an allowed license."""
    text = _PROSE_SEMICOLON.sub(",", " ".join(license_field.split()))
    return all(_part_allowed(part.strip()) for part in text.split(";"))


def _normalise(name: str) -> str:
    return name.lower().replace("_", "-")


def find_violations(
    packages: list[dict[str, str]], ignore: Collection[str] = ()
) -> list[tuple[str, str, str]]:
    """Return (name, version, license) for every package that is not allowed."""
    ignored = {_normalise(name) for name in ignore}
    return [
        (package["Name"], package["Version"], package.get("License", ""))
        for package in packages
        if _normalise(package["Name"]) not in ignored and not is_allowed(package.get("License", ""))
    ]


def _printable(value: str) -> str:
    """One ASCII line, so that any console code page can print it."""
    line = " ".join(value.split())[:100]
    return line.encode("ascii", "backslashreplace").decode("ascii")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", nargs="?", help="pip-licenses JSON file (default: stdin)")
    parser.add_argument("--ignore", action="append", default=[], metavar="NAME")
    args = parser.parse_args(argv)

    report = args.report
    packages = json.loads(Path(report).read_text("utf-8-sig") if report else sys.stdin.read())
    if not packages:
        print("License check failed: the report lists no packages.")
        return 1

    violations = find_violations(packages, args.ignore)
    if not violations:
        print(f"OK: {len(packages)} packages, all MIT/BSD/Apache/PSF.")
        return 0
    print(f"{len(violations)} package(s) with a license that is not allowed:")
    for name, version, license_field in violations:
        print(f"{name:<30} {version:<12} {_printable(license_field) or '(empty)'}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
