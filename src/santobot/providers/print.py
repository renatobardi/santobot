"""`devin -p` adapter: one process per prompt, no session and no callbacks."""

from __future__ import annotations

import asyncio
import contextlib
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from santobot.providers.base import (
    ClientHandlers,
    McpServerSpec,
    ProviderError,
    ProviderEvent,
    ProviderInfo,
    ProviderTimeout,
    SessionInfo,
    TurnResult,
)
from santobot.providers.proctree import adopt, kill_tree, spawn_kwargs, wait_exit

_DRAIN_GRACE_S = 0.2
_REAP_TIMEOUT_S = 5.0
_STDERR_TAIL = 2000


class PrintProvider:
    name = "print"

    def __init__(
        self,
        handlers: ClientHandlers,
        *,
        command: Sequence[str] = ("devin",),
        config_path: Path | None = None,
        model: str | None = None,
        timeout_s: float = 600,
        permission_mode: str = "auto",
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._handlers = handlers
        self._command = tuple(command)
        self._flags: list[str] = []
        # Not the system's temporary directory, where a sandboxed agent may write.
        self._prompt_dir = config_path.resolve().parent if config_path else None
        if config_path:
            self._flags += ["--config", str(config_path.resolve())]  # we run in another cwd
        if model:
            self._flags += ["--model", model]
        self._timeout_s = timeout_s
        self._mode = permission_mode
        self._env = dict(env or {})
        self._started = False
        self._cwd: Path | None = None
        self._busy = False
        self._cancelled = False
        self._proc: asyncio.subprocess.Process | None = None

    @property
    def alive(self) -> bool:
        return self._started

    async def start(self) -> ProviderInfo:
        self._started = True
        return ProviderInfo(can_load_session=False, raw={})

    async def open_session(
        self,
        *,
        cwd: Path,
        mcp_servers: Sequence[McpServerSpec] = (),
        resume_session_id: str | None = None,
    ) -> SessionInfo:
        """Record the workspace. Print mode takes no MCP servers and cannot resume."""
        self._cwd = cwd
        return SessionInfo("print", False, (), self._mode)

    async def set_mode(self, mode_id: str) -> None:
        self._mode = mode_id

    async def prompt(self, text: str) -> TurnResult:
        if not self._started or self._cwd is None:
            raise ProviderError("no open session")
        if self._busy:
            raise ProviderError("a prompt is already in progress")
        self._busy, self._cancelled = True, False
        try:
            # The prompt goes through a 0600 file: argv is visible to every local user.
            fd, prompt_file = tempfile.mkstemp(
                prefix="santobot-prompt-", suffix=".md", dir=self._prompt_dir
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as out:
                    out.write(text)
                return await self._run(prompt_file, self._cwd)
            finally:
                os.unlink(prompt_file)
        finally:
            self._busy = False

    async def cancel(self) -> None:
        if not self._busy:
            return
        self._cancelled = True
        if self._proc is not None:
            kill_tree(self._proc.pid)

    async def close(self) -> None:
        self._started = False
        await self.cancel()

    async def _run(self, prompt_file: str, cwd: Path) -> TurnResult:
        argv = [
            *self._command,
            "-p",
            "--prompt-file",
            prompt_file,
            "--permission-mode",
            self._mode,
            "--respect-workspace-trust",
            "false",
            *self._flags,
        ]
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv,
                cwd=cwd,
                env={**os.environ, **self._env},
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **spawn_kwargs(),
            )
        except OSError as exc:
            raise ProviderError(f"could not start the agent: {exc}") from exc
        adopt(proc.pid)
        self._proc = proc
        output = asyncio.create_task(proc.communicate())
        try:
            if self._cancelled:  # cancelled while the process was being spawned
                kill_tree(proc.pid)
            async with asyncio.timeout(self._timeout_s):
                await wait_exit(proc)
                # A leftover grandchild can hold the pipes open: drain, then kill it.
                await asyncio.wait({output}, timeout=_DRAIN_GRACE_S)
                kill_tree(proc.pid)
                stdout, stderr = await asyncio.shield(output)
        except TimeoutError:
            raise ProviderTimeout(f"devin did not finish within {self._timeout_s}s") from None
        finally:
            self._proc = None
            kill_tree(proc.pid)
            with contextlib.suppress(TimeoutError):
                async with asyncio.timeout(_REAP_TIMEOUT_S):
                    await asyncio.shield(output)
            output.cancel()  # no-op unless a descendant escaped the group

        if self._cancelled:
            return TurnResult("cancelled", "", {})
        if proc.returncode != 0:
            tail = stderr.decode(errors="replace")[-_STDERR_TAIL:]
            raise ProviderError(f"devin exited with code {proc.returncode}: {tail}")
        answer = stdout.decode(errors="replace")
        await self._handlers.on_event(ProviderEvent("message", {"text": answer}))
        return TurnResult("end_turn", answer.strip(), {})
