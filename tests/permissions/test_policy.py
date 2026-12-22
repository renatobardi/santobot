from __future__ import annotations

import json
from pathlib import Path

import pytest

from santobot.permissions.policy import OrgPolicy, PolicyError, load_org_policy, policy_paths
from santobot.permissions.rules import parse_rule


@pytest.mark.parametrize(
    ("platform", "env", "expected"),
    [
        ("darwin", {}, ["/Library/Application Support/SantoBot/policy.json"]),
        ("linux", {}, ["/etc/santobot/policy.json"]),
        (
            "darwin",
            {"SANTOBOT_ORG_POLICY": "/x/p.json"},
            ["/x/p.json", "/Library/Application Support/SantoBot/policy.json"],
        ),
    ],
)
def test_paths(platform: str, env: dict[str, str], expected: list[str]) -> None:
    assert policy_paths(platform=platform, env=env) == [Path(p) for p in expected]


def test_windows_paths() -> None:
    assert policy_paths(platform="win32", env={}) == [
        Path("C:\\ProgramData") / "SantoBot" / "policy.json"
    ]
    assert policy_paths(platform="win32", env={"ProgramData": "D:\\PD"}) == [
        Path("D:\\PD") / "SantoBot" / "policy.json"
    ]


def write(path: Path, data: object) -> Path:
    path.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
    return path


def test_missing_files_skipped(tmp_path: Path) -> None:
    assert load_org_policy([tmp_path / "no.json"]) == OrgPolicy()


def test_load_and_merge(tmp_path: Path) -> None:
    a = write(
        tmp_path / "a.json",
        {"version": 1, "permissions": {"allow": ["Exec(ls)"], "deny": ["Exec(rm)"]}},
    )
    b = write(
        tmp_path / "b.json",
        {"permissions": {"ask": ["mcp__x__*"], "deny": ["Exec(rm)"]}, "modes": {"full": False}},
    )
    c = write(tmp_path / "c.json", {"modes": {"full": True}})
    policy = load_org_policy([a, tmp_path / "no.json", b, c])
    assert policy.allow == (parse_rule("Exec(ls)"),)
    assert policy.ask == (parse_rule("mcp__x__*"),)
    assert policy.deny == (parse_rule("Exec(rm)"),)
    assert policy.allows_full is False
    assert policy.sources == (str(a), str(b), str(c))


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "",
        "[]",
        {"permissions": []},
        {"permissions": {"deny": "Exec(rm)"}},
        {"permissions": {"deny": [1]}},
        {"permissions": {"deny": ["Nope(x)"]}},
        {"permissions": {"denny": []}},
        {"permission": {"deny": []}},
        {"modes": {"full": "false"}},
        {"modes": {"Full": False}},
        {"modes": None},
        '{"permissions":{"deny":["Exec(rm)"],"deny":[]}}',
    ],
)
def test_broken_policy_raises(tmp_path: Path, content: object) -> None:
    with pytest.raises(PolicyError):
        load_org_policy([write(tmp_path / "p.json", content)])


def test_unreadable_raises(tmp_path: Path) -> None:
    with pytest.raises(PolicyError):
        load_org_policy([tmp_path])  # a directory
    (tmp_path / "dangling").symlink_to(tmp_path / "gone")
    with pytest.raises(PolicyError):
        load_org_policy([tmp_path / "dangling"])
    (tmp_path / "bin").write_bytes(b"\xff\xfe\x00")
    with pytest.raises(PolicyError):
        load_org_policy([tmp_path / "bin"])


def test_bom_is_accepted(tmp_path: Path) -> None:
    path = tmp_path / "p.json"
    path.write_text('{"modes":{"full":false}}', encoding="utf-8-sig")
    assert load_org_policy([path]).allows_full is False
