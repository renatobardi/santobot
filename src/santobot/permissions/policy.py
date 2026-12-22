"""Organisation policy files. A file that exists but cannot be fully understood is an error."""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from santobot.permissions.rules import Rule, parse_rule

_ENV_VAR = "SANTOBOT_ORG_POLICY"
_LISTS = ("allow", "ask", "deny")


class PolicyError(Exception):
    """The organisation policy exists but cannot be applied."""


@dataclass(frozen=True)
class OrgPolicy:
    allow: tuple[Rule, ...] = ()
    ask: tuple[Rule, ...] = ()
    deny: tuple[Rule, ...] = ()
    allows_full: bool = True
    sources: tuple[str, ...] = ()


def policy_paths(*, platform: str, env: Mapping[str, str]) -> list[Path]:
    """Explicit file (if any) plus the machine-wide location only an administrator can write."""
    if platform == "darwin":
        machine = Path("/Library/Application Support/SantoBot/policy.json")
    elif platform == "win32":
        machine = Path(env.get("ProgramData", "C:\\ProgramData")) / "SantoBot" / "policy.json"
    else:
        machine = Path("/etc/santobot/policy.json")
    explicit = env.get(_ENV_VAR)
    return [Path(explicit), machine] if explicit else [machine]


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("duplicate key")
    return dict(pairs)


def _section(value: object, keys: tuple[str, ...], name: str) -> dict[str, Any]:
    """An object with only known keys: a typo must not silently drop a restriction."""
    if not isinstance(value, dict) or not set(value) <= set(keys):
        raise ValueError(f"{name} must be an object with keys among {', '.join(keys)}")
    return value


def _parse(text: str) -> tuple[dict[str, list[Rule]], bool]:
    data = json.loads(text, object_pairs_hook=_unique_keys)
    root = _section(data, ("version", "permissions", "modes"), "policy")
    permissions = _section(root.get("permissions", {}), _LISTS, "permissions")
    modes = _section(root.get("modes", {}), ("full",), "modes")
    rules: dict[str, list[Rule]] = {}
    for name in _LISTS:
        entries = permissions.get(name, [])
        if not isinstance(entries, list) or not all(isinstance(e, str) for e in entries):
            raise ValueError(f"permissions.{name} must be a list of strings")
        rules[name] = [parse_rule(entry) for entry in entries]
    full = modes.get("full", True)
    if not isinstance(full, bool):
        raise ValueError("modes.full must be true or false")
    return rules, full


def load_org_policy(paths: Iterable[Path]) -> OrgPolicy:
    """Union of every existing file; any file forbidding full mode wins."""
    merged: dict[str, dict[Rule, None]] = {name: {} for name in _LISTS}
    allows_full = True
    sources: list[str] = []
    for path in paths:
        try:
            try:
                text = path.read_text(encoding="utf-8-sig")
            except FileNotFoundError:
                if path.is_symlink():
                    raise
                continue
            rules, full = _parse(text)
        except (OSError, ValueError, RecursionError) as error:
            raise PolicyError(f"invalid organisation policy {path}: {error}") from error
        for name in _LISTS:
            merged[name].update(dict.fromkeys(rules[name]))
        allows_full = allows_full and full
        sources.append(str(path))
    return OrgPolicy(
        allow=tuple(merged["allow"]),
        ask=tuple(merged["ask"]),
        deny=tuple(merged["deny"]),
        allows_full=allows_full,
        sources=tuple(sources),
    )
