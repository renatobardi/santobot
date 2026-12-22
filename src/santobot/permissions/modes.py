"""Permission modes of an agent and how they map onto Devin's ACP modes."""

from __future__ import annotations

import sys
from collections.abc import Collection
from dataclasses import dataclass
from enum import StrEnum


class PermissionMode(StrEnum):
    ASK = "ask"
    ACCEPT_EDITS = "accept_edits"
    SMART = "smart"
    FULL = "full"
    FULL_SANDBOX = "full_sandbox"


MODE_LABELS_PT: dict[PermissionMode, str] = {
    PermissionMode.ASK: "Perguntar",
    PermissionMode.ACCEPT_EDITS: "Edição livre",
    PermissionMode.SMART: "Automático",
    PermissionMode.FULL: "Total (perigoso)",
    PermissionMode.FULL_SANDBOX: "Total em sandbox",
}

# Devin has no stricter interactive mode than accept-edits (its "ask" only answers questions);
# in ASK mode the engine gates the file writes that Devin routes through the client.
_ACP_MODE_IDS = {
    PermissionMode.ASK: "accept-edits",
    PermissionMode.ACCEPT_EDITS: "accept-edits",
    PermissionMode.SMART: "smart",
    PermissionMode.FULL: "bypass",
    # With DEVIN_SANDBOX=true the session offers "autonomous" instead of "bypass" (verified).
    PermissionMode.FULL_SANDBOX: "autonomous",
}


def acp_mode_id(mode: PermissionMode) -> str:
    return _ACP_MODE_IDS[mode]


def needs_sandbox(mode: PermissionMode) -> bool:
    return mode is PermissionMode.FULL_SANDBOX


def sandbox_available(platform: str = sys.platform) -> bool:
    return platform in ("darwin", "linux")


@dataclass(frozen=True)
class ModeResolution:
    requested: PermissionMode
    effective: PermissionMode
    reason: str | None


def resolve_mode(
    requested: PermissionMode,
    *,
    available_acp_modes: Collection[str],
    org_allows_full: bool,
    sandbox_available: bool,
) -> ModeResolution:
    """Effective mode; anything that cannot be satisfied becomes ASK."""
    full = requested in (PermissionMode.FULL, PermissionMode.FULL_SANDBOX)
    reason = None
    if full and not org_allows_full:
        reason = "A política da organização não libera o modo total."
    elif requested is not PermissionMode.ASK and acp_mode_id(requested) not in available_acp_modes:
        reason = f"O Devin não oferece o modo necessário para {MODE_LABELS_PT[requested]}."
    elif needs_sandbox(requested) and not sandbox_available:
        reason = "Sandbox indisponível neste sistema."
    return ModeResolution(requested, PermissionMode.ASK if reason else requested, reason)
