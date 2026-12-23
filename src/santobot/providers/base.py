"""Provider-neutral contract between SantoBot and a coding agent."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Protocol


@dataclass(frozen=True)
class ProviderEvent:
    # "message" | "thought" | "tool_call" | "tool_update" | "mode" | "usage" | "other"
    kind: str
    data: dict[str, Any]
    replay: bool = False  # True for notifications replayed by session/load


@dataclass(frozen=True)
class PermissionOption:
    option_id: str
    name: str
    kind: str


@dataclass(frozen=True)
class PermissionRequest:
    tool_call_id: str
    rule: str
    command: str | None
    title: str
    tool_kind: str | None
    raw_input: dict[str, Any]
    options: tuple[PermissionOption, ...]
    paths: tuple[str, ...] = ()  # every file the tool call says it touches


class PermissionDecision(Enum):
    ALLOW = "allow"
    REJECT = "reject"


@dataclass(frozen=True)
class TurnResult:
    stop_reason: str
    text: str  # all non-replay "message" chunks of the turn
    usage: dict[str, Any]


@dataclass(frozen=True)
class McpServerSpec:
    name: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class ProviderInfo:
    can_load_session: bool
    raw: dict[str, Any]


@dataclass(frozen=True)
class SessionInfo:
    session_id: str
    resumed: bool
    available_modes: tuple[str, ...]
    current_mode: str | None
    model: str | None = None  # the one in use, when the agent says so
    sees_images: bool | None = None


class FsDenied(Exception):
    """Raised by handlers; the provider reports it to the agent as a JSON-RPC error."""


class ProviderError(Exception):
    """Protocol or remote error."""


class ProviderCrashed(ProviderError):
    """The child process died or its pipe closed."""


class ProviderTimeout(ProviderError):
    """The agent did not answer in time."""


class ClientHandlers(Protocol):
    async def on_event(self, event: ProviderEvent) -> None: ...
    async def on_permission(self, request: PermissionRequest) -> PermissionDecision: ...
    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str: ...
    async def write_text_file(self, path: str, content: str) -> None: ...


class NoHandlers:
    """For a session with nobody to answer: every request is refused, events are ignored."""

    async def on_event(self, event: ProviderEvent) -> None:
        pass

    async def on_permission(self, request: PermissionRequest) -> PermissionDecision:
        return PermissionDecision.REJECT

    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str:
        raise FsDenied("no handlers")

    async def write_text_file(self, path: str, content: str) -> None:
        raise FsDenied("no handlers")


class AgentProvider(Protocol):
    name: str

    async def start(self) -> ProviderInfo: ...
    async def open_session(
        self,
        *,
        cwd: Path,
        mcp_servers: Sequence[McpServerSpec] = (),
        resume_session_id: str | None = None,
    ) -> SessionInfo: ...
    async def set_mode(self, mode_id: str) -> None: ...
    async def prompt(self, text: str, images: Sequence[bytes] = ()) -> TurnResult:
        """``images`` are PNGs; only for a session that does not say it sees none."""
        ...

    async def cancel(self) -> None: ...
    async def close(self) -> None: ...
    @property
    def alive(self) -> bool: ...
