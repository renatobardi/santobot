"""The single door every SantoBot-side tool action goes through before it has an effect."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol

from santobot.permissions.rules import Action


class Gate(Protocol):
    async def require(
        self,
        agent_id: str,
        action: Action,
        *,
        title: str,
        detail: Mapping[str, Any] | None = None,
    ) -> None:
        """Return once the action is allowed (by policy or by a human).

        Raises ``santobot.tools.ToolError`` when policy denies it or the human rejects it.
        Outside the pre-approved scope this blocks until a human answers in the approvals panel.
        """
        ...
