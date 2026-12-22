"""Where SantoBot keeps its data. Everything lives under the user's own home."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path


def santobot_home(env: Mapping[str, str] = os.environ) -> Path:
    override = env.get("SANTOBOT_HOME")
    return Path(override) if override else Path.home() / ".santobot"


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` (and parents) and make it accessible to the owner only."""
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        path.chmod(0o700)
    return path
