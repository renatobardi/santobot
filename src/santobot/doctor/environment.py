"""Probes of the machine itself. None of them needs administrator rights."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from santobot.paths import ensure_private_dir

Run = Callable[[Sequence[str]], "subprocess.CompletedProcess[str]"]

_MANAGED_PREFS = Path("/Library/Managed Preferences")


@dataclass(frozen=True)
class Management:
    managed: bool | None  # None: could not be determined
    evidence: str


def run_command(
    argv: Sequence[str], *, env: Mapping[str, str], timeout: float
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed probe commands, no shell
        list(argv),
        env={**os.environ, **env},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _output(run: Run, argv: Sequence[str]) -> str:
    """Stdout of a probe command; empty when it is missing, hangs or fails."""
    try:
        result = run(argv)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout if result.returncode == 0 else ""


def _has_entries(directory: Path) -> bool:
    try:
        return any(directory.iterdir())
    except FileNotFoundError:
        return False
    except OSError:
        return True  # it exists and we may not look inside


def _darwin(run: Run, managed_prefs: Path) -> Management:
    output = _output(run, ["profiles", "status", "-type", "enrollment"])
    enrollment = re.search(r"MDM enrollment:\s*(Yes|No)", output)
    if enrollment and enrollment[1] == "Yes":
        return Management(True, "inscrita em MDM")
    if _has_entries(managed_prefs):
        return Management(True, "há preferências em /Library/Managed Preferences")
    if enrollment:
        return Management(False, "sem inscrição em MDM")
    return Management(None, "`profiles status` indisponível ou com saída inesperada")


def _windows(run: Run) -> Management:
    output = _output(run, ["dsregcmd", "/status"])
    joined = dict(re.findall(r"^\s*(AzureAdJoined|DomainJoined)\s*:\s*(YES|NO)", output, re.M))
    if not joined:
        return Management(None, "`dsregcmd /status` indisponível ou com saída inesperada")
    # Only the names are reported: the values identify the company's tenant.
    signs = [name for name, value in joined.items() if value == "YES"]
    if re.search(r"^\s*MdmUrl[ \t]*:[ \t]*\S", output, re.M):
        signs.append("MdmUrl")
    if signs:
        return Management(True, ", ".join(signs))
    return Management(False, "sem domínio, Entra ID ou MDM")


def detect_management(run: Run, platform: str, managed_prefs: Path = _MANAGED_PREFS) -> Management:
    if platform == "darwin":
        return _darwin(run, managed_prefs)
    if platform == "win32":
        return _windows(run)
    return Management(None, "detecção de MDM não se aplica a este sistema")


def is_within(path: Path, root: Path) -> bool:
    return path.resolve().is_relative_to(root.resolve())


def is_writable(path: Path) -> bool:
    """Create the private directory ``path`` if needed and prove a file can be written there."""
    try:
        with tempfile.TemporaryFile(dir=ensure_private_dir(path)):
            return True
    except OSError:
        return False
