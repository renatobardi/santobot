"""`santobot doctor`: verifies on this machine what SantoBot relies on."""

from __future__ import annotations

import functools
import os
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from santobot.doctor import checks, environment
from santobot.doctor import live as proofs
from santobot.doctor.report import CheckResult, DoctorReport, Status, exit_code, render
from santobot.permissions.categories import DEFAULT_CATEGORIES
from santobot.permissions.engine import AgentPolicy, TableRow, effective_table
from santobot.permissions.modes import PermissionMode
from santobot.permissions.policy import PolicyError, load_org_policy, policy_paths

__all__ = ["CheckResult", "DoctorReport", "Status", "exit_code", "render", "run_doctor"]

_COMMAND_TIMEOUT_S = 15.0
_ACP_TIMEOUT_S = 60.0
_LIVE_TIMEOUT_S = 180.0


async def run_doctor(
    *,
    live: bool = False,
    probe_policy: bool = False,
    command: Sequence[str] = ("devin",),
    platform: str = sys.platform,
    env: Mapping[str, str] = os.environ,
    home: Path | None = None,
) -> DoctorReport:
    ctx = checks.Context(
        command=command,
        binary=shutil.which(command[0], path=env.get("PATH")),
        platform=platform,
        env=env,
        home=home or Path.home(),
        run=functools.partial(environment.run_command, env=env, timeout=_COMMAND_TIMEOUT_S),
    )
    plan = (
        ("devin-installed", 6, "Devin CLI instalado", checks.devin_installed),
        ("devin-auth", None, "Devin autenticado", checks.devin_auth),
        ("acp-handshake", 2, "Protocolo ACP (devin acp)", checks.acp_handshake),
        ("fs-routing", 2, "Leitura/escrita passam pelo cliente", proofs.fs_routing),
        ("config-flag", 3, "--config vale no devin acp", proofs.config_flag),
        ("permission-mode", 3, "Modo de permissão no devin acp", checks.permission_mode),
        ("org-policy", 4, "Política da organização", checks.org_policy),
        ("sandbox", 5, "Sandbox disponível", checks.sandbox),
        ("sandbox-live", 5, "Sandbox contém a escrita", proofs.sandbox_live),
        ("screen-control", 65, "Controle de tela", checks.screen_control),
        ("install-no-admin", 6, "Instalação sem admin", checks.install_no_admin),
        ("mdm", 6, "Gerenciamento da máquina (MDM)", checks.mdm),
    )
    results = []
    for key, issue, title, check in plan:
        is_live = check.__module__ == proofs.__name__
        if is_live and not live:
            detail = "Não verificado — use --live (faz um prompt curto ao Devin)."
            results.append(CheckResult(key, issue, title, Status.SKIP, detail))
            continue
        timeout = _LIVE_TIMEOUT_S if is_live else _ACP_TIMEOUT_S
        probe = functools.partial(check, ctx)
        results.append(await checks.run_check(key, issue, title, probe, timeout=timeout))
    return DoctorReport(tuple(results), _policy_table(ctx) if probe_policy else None)


def _policy_table(ctx: checks.Context) -> tuple[TableRow, ...] | None:
    try:
        org = load_org_policy(policy_paths(platform=ctx.platform, env=ctx.env))
    except PolicyError:
        return None  # the org-policy check already reports it
    agent = AgentPolicy(
        mode=PermissionMode.ASK,
        workspace=Path.cwd(),
        categories=frozenset(DEFAULT_CATEGORIES),
    )
    return tuple(effective_table(agent, org))
