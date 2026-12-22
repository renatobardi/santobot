"""Find the Chromium-based browser already installed; nothing is ever downloaded."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from pathlib import Path

_WINDOWS_ROOTS = ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData")
_WINDOWS = {
    "msedge": "Microsoft/Edge/Application/msedge.exe",
    "chrome": "Google/Chrome/Application/chrome.exe",
}
_DARWIN = {"chrome": "Google Chrome.app", "msedge": "Microsoft Edge.app"}
_LINUX = {
    "chrome": ("google-chrome", "google-chrome-stable"),
    "msedge": ("microsoft-edge", "microsoft-edge-stable"),
}


def detect_channel(
    platform: str = sys.platform,
    env: Mapping[str, str] = os.environ,
    exists: Callable[[Path], bool] = Path.exists,
    which: Callable[[str], str | None] = shutil.which,
) -> str | None:
    """Playwright channel of an installed browser (``msedge`` or ``chrome``), or ``None``."""
    if platform == "win32":
        roots = [Path(env[name]) for name in _WINDOWS_ROOTS if env.get(name)]
        # Edge first: it is always present on corporate Windows.
        for channel, relative in _WINDOWS.items():
            if any(exists(root / relative) for root in roots):
                return channel
    elif platform == "darwin":
        folders = [Path("/Applications")]
        if env.get("HOME"):
            folders.append(Path(env["HOME"]) / "Applications")
        for channel, app in _DARWIN.items():
            if any(exists(folder / app) for folder in folders):
                return channel
    else:
        for channel, programs in _LINUX.items():
            if any(which(program) for program in programs):
                return channel
    return None
