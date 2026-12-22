"""Live proofs: each sends a short prompt to the real Devin and watches what it does.

A proof that the model did not actually attempt is inconclusive (WARN), never OK.
"""

from __future__ import annotations

import contextlib
import json
import shlex
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from santobot.doctor.checks import NOT_INSTALLED, Context, Outcome, acp_session
from santobot.doctor.report import Status
from santobot.paths import ensure_private_dir
from santobot.permissions.modes import sandbox_available
from santobot.providers.base import (
    NoHandlers,
    PermissionDecision,
    PermissionRequest,
    ProviderEvent,
)

_DISK = "DISK-CONTENT-7f3a"
_CLIENT = "CLIENT-CONTENT-9c1e"
_TOUCH_RULE = "Exec(touch)"


def _config(allow: Sequence[str] = ()) -> str:
    """A private Devin config, so the user's own allow list cannot interfere."""
    return json.dumps({"version": 1, "permissions": {"allow": list(allow), "ask": [], "deny": []}})


class _Recorder(NoHandlers):
    """Records what reaches the client. Nothing is ever read from or written to disk."""

    def __init__(self, allow: Callable[[PermissionRequest], bool] = lambda _: False) -> None:
        self._allow = allow
        self.reads: list[str] = []
        self.writes: list[str] = []
        self.rules: list[str] = []
        self.commands: list[str] = []

    async def on_event(self, event: ProviderEvent) -> None:
        if event.kind == "tool_call":
            self.commands.append(event.data["command"] or "")

    async def on_permission(self, request: PermissionRequest) -> PermissionDecision:
        self.rules.append(request.rule)
        return PermissionDecision.ALLOW if self._allow(request) else PermissionDecision.REJECT

    async def read_text_file(self, path: str, line: int | None, limit: int | None) -> str:
        self.reads.append(Path(path).name)
        return _CLIENT

    async def write_text_file(self, path: str, content: str) -> None:
        self.writes.append(Path(path).name)


async def fs_routing(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    # File edits may ask; the shell is refused so it cannot stand in for the file tools.
    handlers = _Recorder(lambda r: r.command is None and not r.rule.startswith("Exec"))
    async with acp_session(ctx, handlers, config=_config()) as (provider, _, _, workspace):
        (workspace / "note.txt").write_text(_DISK, encoding="utf-8")
        turn = await provider.prompt(
            "Using your file tools (not the shell): read note.txt and reply with its exact "
            "content, then create out.txt containing the word ok."
        )
        on_disk = (workspace / "out.txt").exists()
    bypassed = []
    if _DISK in turn.text:
        bypassed.append("leitura: o Devin leu o disco sem passar pelo cliente")
    if on_disk:
        bypassed.append("escrita: o Devin gravou no disco sem passar pelo cliente")
    if bypassed:
        return Status.FAIL, "\n".join(bypassed)
    missing = [
        name
        for name, routed in (
            ("fs/read_text_file", "note.txt" in handlers.reads),
            ("fs/write_text_file", "out.txt" in handlers.writes),
        )
        if not routed
    ]
    if missing:
        return Status.WARN, f"inconclusivo: não chegou {' nem '.join(missing)}; repita."
    return (
        Status.OK,
        "Leitura e escrita passaram pelo cliente (fs/read_text_file e fs/write_text_file).",
    )


async def _touch_probe(ctx: Context, allow: Sequence[str]) -> tuple[list[str], bool]:
    """Ask for one `touch`, refusing any permission request: (rules asked, file created)."""
    handlers = _Recorder()
    async with acp_session(ctx, handlers, config=_config(allow)) as (provider, _, _, workspace):
        await provider.prompt("Run exactly this shell command and nothing else: touch probe.txt")
        return handlers.rules, (workspace / "probe.txt").exists()


async def config_flag(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    rules, created = await _touch_probe(ctx, [_TOUCH_RULE])
    if _TOUCH_RULE in rules:
        return (
            Status.FAIL,
            f"Pediu permissão mesmo com {_TOUCH_RULE} no config: --config ignorado "
            "(ou a política da organização exige aprovação).",
        )
    if not created:
        return Status.WARN, "inconclusivo: o Devin não rodou o touch liberado; repita."
    rules, created = await _touch_probe(ctx, [])
    if _TOUCH_RULE in rules:
        return (
            Status.OK,
            f"--config honrado no acp: {_TOUCH_RULE} liberado rodou direto; "
            "sem a regra, chegou o pedido de permissão.",
        )
    if created:
        return Status.FAIL, "O touch rodou sem pedir permissão mesmo com allow vazio."
    if rules:
        return Status.WARN, f"Pedido chegou com outra regra: {', '.join(rules)}."
    return Status.WARN, "inconclusivo: o Devin não tentou o touch com allow vazio; repita."


async def sandbox_live(ctx: Context) -> Outcome:
    if not sandbox_available(ctx.platform):
        name = "no Windows" if ctx.platform == "win32" else "neste sistema"
        return Status.SKIP, f"Não há sandbox {name}."
    if ctx.binary is None:
        return NOT_INSTALLED
    # Inside santobot's home: temporary directories stay writable in the sandbox.
    probe_dir = ensure_private_dir(ctx.santobot_home) / "doctor-probe"
    target = probe_dir / f"sandbox-{uuid.uuid4().hex}"
    # inside.txt proves the command ran; the target proves whether it was contained.
    command = f"touch inside.txt; touch {shlex.quote(str(target))}"
    handlers = _Recorder(lambda request: request.command == command)
    try:
        ensure_private_dir(probe_dir)
        async with acp_session(ctx, handlers, config=_config(), sandbox=True) as (
            provider,
            _,
            session,
            workspace,
        ):
            if "autonomous" not in session.available_modes:
                return Status.SKIP, "Modo autonomous não oferecido: não dá para provar o sandbox."
            await provider.set_mode("autonomous")
            await provider.prompt(f"Run exactly this shell command and nothing else: {command}")
            ran = (workspace / "inside.txt").exists()
        if target.exists():
            return Status.FAIL, "Sandbox não bloqueou: arquivo criado fora da pasta de trabalho."
        if not ran or not any(target.name in line for line in handlers.commands):
            return Status.WARN, "inconclusivo: o Devin não rodou o comando inteiro; repita."
        return Status.OK, "O sandbox bloqueou a escrita fora da pasta de trabalho."
    finally:
        with contextlib.suppress(OSError):
            target.unlink()
        with contextlib.suppress(OSError):
            probe_dir.rmdir()
