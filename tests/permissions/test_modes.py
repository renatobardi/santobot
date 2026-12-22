from __future__ import annotations

import pytest

from santobot.permissions.modes import (
    MODE_LABELS_PT,
    PermissionMode,
    acp_mode_id,
    needs_sandbox,
    resolve_mode,
    sandbox_available,
)

ALL = ("accept-edits", "smart", "ask", "plan", "bypass", "autonomous")
M = PermissionMode


def test_labels() -> None:
    assert [MODE_LABELS_PT[m] for m in M] == [
        "Perguntar",
        "Edição livre",
        "Automático",
        "Total (perigoso)",
        "Total em sandbox",
    ]


@pytest.mark.parametrize(
    ("mode", "acp"),
    [
        (M.ASK, "accept-edits"),
        (M.ACCEPT_EDITS, "accept-edits"),
        (M.SMART, "smart"),
        (M.FULL, "bypass"),
        (M.FULL_SANDBOX, "autonomous"),
    ],
)
def test_acp_mode(mode: PermissionMode, acp: str) -> None:
    assert acp_mode_id(mode) == acp


def test_needs_sandbox() -> None:
    assert [m for m in M if needs_sandbox(m)] == [M.FULL_SANDBOX]


@pytest.mark.parametrize("mode", list(M))
def test_resolve_satisfiable(mode: PermissionMode) -> None:
    res = resolve_mode(mode, available_acp_modes=ALL, org_allows_full=True, sandbox_available=True)
    assert (res.requested, res.effective, res.reason) == (mode, mode, None)


@pytest.mark.parametrize(
    ("mode", "modes", "org", "sandbox"),
    [
        (M.FULL, ("accept-edits",), True, True),
        (M.FULL, ALL, False, True),
        (M.FULL_SANDBOX, ALL, False, True),
        (M.FULL_SANDBOX, ALL, True, False),
        (M.FULL_SANDBOX, ("smart",), True, True),
        # Sandboxed sessions offer "autonomous", not "bypass": bypass alone is not enough.
        (M.FULL_SANDBOX, ("accept-edits", "smart", "bypass"), True, True),
        (M.SMART, ("accept-edits", "bypass"), True, True),
    ],
)
def test_resolve_downgrades_to_ask(
    mode: PermissionMode, modes: tuple[str, ...], org: bool, sandbox: bool
) -> None:
    res = resolve_mode(
        mode, available_acp_modes=modes, org_allows_full=org, sandbox_available=sandbox
    )
    assert res.effective is M.ASK
    assert res.reason


@pytest.mark.parametrize(("platform", "ok"), [("darwin", True), ("linux", True), ("win32", False)])
def test_sandbox_available(platform: str, ok: bool) -> None:
    assert sandbox_available(platform) is ok
