"""Static checks: fast, and none of them sends a prompt to the model."""

from __future__ import annotations

import asyncio
import contextlib
import subprocess
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path

from santobot.computer import capture, linux
from santobot.computer.backend import MISSING_EXTRA, ComputerUnavailable, load_backend
from santobot.doctor import environment
from santobot.doctor.report import CheckResult, Status
from santobot.permissions.modes import sandbox_available
from santobot.permissions.policy import load_org_policy, policy_paths
from santobot.providers.acp import AcpProvider
from santobot.providers.base import (
    ClientHandlers,
    NoHandlers,
    ProviderInfo,
    SessionInfo,
)

Outcome = tuple[Status, str]

NOT_INSTALLED: Outcome = (Status.SKIP, "Devin não instalado.")
_DETAIL_LIMIT = 200


@dataclass(frozen=True)
class Context:
    command: Sequence[str]
    binary: str | None  # command[0] resolved on PATH
    platform: str
    env: Mapping[str, str]
    home: Path
    run: environment.Run

    @property
    def santobot_home(self) -> Path:
        override = self.env.get("SANTOBOT_HOME")
        return Path(override) if override else self.home / ".santobot"

    @property
    def argv(self) -> list[str]:
        assert self.binary is not None
        return [self.binary, *self.command[1:]]


def tilde(text: str, home: Path) -> str:
    """Reports get shared: keep the user name in home paths out of them."""
    return text.replace(str(home), "~")


async def run_check(
    key: str,
    issue: int | None,
    title: str,
    probe: Callable[[], Awaitable[Outcome]],
    *,
    timeout: float = 60,  # noqa: ASYNC109
) -> CheckResult:
    """One broken check becomes a FAIL line and never hides the others."""
    try:
        async with asyncio.timeout(timeout):
            status, detail = await probe()
    except (TimeoutError, subprocess.TimeoutExpired):
        status, detail = Status.FAIL, "Tempo esgotado."
    except Exception as exc:
        message = " ".join(tilde(str(exc), Path.home()).split())
        status, detail = Status.FAIL, f"{type(exc).__name__}: {message}"[:_DETAIL_LIMIT]
    return CheckResult(key, issue, title, status, detail)


@contextlib.asynccontextmanager
async def acp_session(
    ctx: Context,
    handlers: ClientHandlers,
    *,
    flags: Sequence[str] = (),
    config: str | None = None,
    sandbox: bool = False,
) -> AsyncIterator[tuple[AcpProvider, ProviderInfo, SessionInfo, Path]]:
    """A `devin acp` session in a fresh private workspace, all removed afterwards."""
    with tempfile.TemporaryDirectory(prefix="santobot-doctor-", ignore_cleanup_errors=True) as tmp:
        root = Path(tmp).resolve()  # noqa: ASYNC240 - local, instant
        workspace = root / "workspace"
        workspace.mkdir()
        config_path = None
        if config is not None:
            config_path = root / "config.json"
            config_path.write_text(config, encoding="utf-8")
        provider = AcpProvider(
            handlers,
            command=[*ctx.argv, *flags],
            config_path=config_path,
            sandbox=sandbox,
            env=ctx.env,
        )
        try:
            info = await provider.start()
            session = await provider.open_session(cwd=workspace)
            yield provider, info, session, workspace
        finally:
            await provider.close()


async def devin_installed(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return Status.FAIL, f"`{ctx.command[0]}` não encontrado no PATH."
    result = await asyncio.to_thread(ctx.run, [*ctx.argv, "--version"])
    if result.returncode != 0:
        return Status.FAIL, f"`devin --version` terminou com código {result.returncode}."
    version = result.stdout.strip().partition("\n")[0]
    return Status.OK, f"{version} em {tilde(ctx.binary, ctx.home)}"


async def devin_auth(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    result = await asyncio.to_thread(ctx.run, [*ctx.argv, "auth", "status"])
    # The output names the user: it is only inspected, never reported.
    if result.returncode == 0 and result.stdout.lstrip().startswith("Logged in"):
        return Status.OK, "Autenticado."
    return Status.FAIL, "Não autenticado — rode `devin auth login`."


async def acp_handshake(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    async with acp_session(ctx, NoHandlers()) as (_, info, session, _):
        modes = ", ".join(session.available_modes) or "nenhum"
        load = "sim" if info.can_load_session else "não"
        detail = f"Modos oferecidos: {modes}; session/load: {load}"
        if "bypass" in session.available_modes:
            return Status.OK, detail
        return (
            Status.WARN,
            f"{detail}\nmodo total indisponível — possivelmente travado pela organização",
        )


async def permission_mode(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    flags = ("--permission-mode", "dangerous")
    async with acp_session(ctx, NoHandlers(), flags=flags) as (provider, _, session, _):
        if session.current_mode != "accept-edits":
            return (
                Status.WARN,
                f"Com --permission-mode dangerous a sessão abriu em {session.current_mode}: "
                "o comportamento do acp mudou.",
            )
        if "bypass" not in session.available_modes:
            return Status.WARN, "--permission-mode é ignorado pelo acp e bypass não é oferecido."
        await provider.set_mode("bypass")
    return (
        Status.OK,
        "--permission-mode é ignorado pelo acp; o SantoBot aplica o modo via session/set_mode",
    )


async def org_policy(ctx: Context) -> Outcome:
    policy = load_org_policy(policy_paths(platform=ctx.platform, env=ctx.env))
    if not policy.sources:
        return Status.OK, "nenhuma política de organização encontrada"
    count = len(policy.allow) + len(policy.ask) + len(policy.deny)
    sources = ", ".join(tilde(source, ctx.home) for source in policy.sources)
    full = "" if policy.allows_full else "; modo total vetado"
    return Status.OK, f"{count} regra(s) em {sources}{full}"


async def sandbox(ctx: Context) -> Outcome:
    if ctx.platform == "win32":
        return (
            Status.WARN,
            "Devin não oferece sandbox no Windows; 'Total em sandbox' fica indisponível",
        )
    if not sandbox_available(ctx.platform):
        return (
            Status.WARN,
            "Sandbox indisponível neste sistema; 'Total em sandbox' não é oferecido.",
        )
    if ctx.binary is None:
        return NOT_INSTALLED
    result = await asyncio.to_thread(ctx.run, [*ctx.argv, "sandbox", "setup"])
    name = "Seatbelt" if ctx.platform == "darwin" else "bwrap + seccomp"
    if result.returncode != 0:
        status = Status.FAIL if ctx.platform == "darwin" else Status.WARN
        return status, f"{name}: `devin sandbox setup` terminou com código {result.returncode}."
    return Status.OK, f"{name} disponível (`devin sandbox setup` sem erros)."


async def install_no_admin(ctx: Context) -> Outcome:
    if ctx.binary is None:
        return NOT_INSTALLED
    data = tilde(str(ctx.santobot_home), ctx.home)
    if not environment.is_writable(ctx.santobot_home):
        return Status.FAIL, f"Sem permissão de escrita em {data}."
    binary = tilde(ctx.binary, ctx.home)
    if environment.is_within(Path(ctx.binary), ctx.home):
        return Status.OK, f"Devin em {binary} (perfil do usuário); dados em {data}."
    return Status.WARN, f"Devin em {binary}, fora do perfil: pode ter exigido admin."


async def mdm(ctx: Context) -> Outcome:
    found = await asyncio.to_thread(environment.detect_management, ctx.run, ctx.platform)
    if found.managed is None:
        return Status.SKIP, found.evidence
    if not found.managed:
        return Status.OK, f"Máquina não gerenciada ({found.evidence})."
    return (
        Status.WARN,
        f"máquina gerenciada (MDM): modos e regras podem estar travados — confira os modos "
        f"oferecidos acima ({found.evidence})",
    )


async def screen_control(ctx: Context) -> Outcome:
    """Which backend the ``santo_screen_*`` tools would use. Only queries: nothing is sent."""
    try:
        if ctx.platform == "darwin":
            return _macos_screen_control()
        if ctx.platform == "win32":
            load_backend("win32")
            detail = "backend Windows (pywinauto + Win32); o Windows não pede permissão"
        elif ctx.platform == "linux":
            # The session, the libraries and XTEST. In a thread: a held server grab blocks it.
            await asyncio.to_thread(lambda: linux.X11Native(env=ctx.env).close())
            detail = "backend X11: sessão X11, libX11, libXtst e XTEST encontrados"
        else:
            return Status.SKIP, "Controle de tela não existe neste sistema."
    except ComputerUnavailable as error:
        return Status.WARN, str(error)
    if find_spec("mss") is None:  # the captures
        return Status.WARN, f"{detail}\n{MISSING_EXTRA}"
    return Status.OK, detail


def _macos_screen_control() -> Outcome:
    accessibility = load_backend("darwin").accessibility_granted()
    recording = capture.screen_access_granted()
    words = {True: "concedida", False: "NÃO concedida"}
    detail = (
        f"backend macOS (Quartz); Acessibilidade: {words[accessibility]}; "
        f"Gravação de Tela: {words[recording]}"
    )
    if accessibility and recording:
        return Status.OK, detail
    return Status.WARN, f"{detail}\nConceda em Ajustes do Sistema › Privacidade e Segurança."  # noqa: RUF001
