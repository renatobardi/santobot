from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import pytest

from santobot.browser.channels import detect_channel

WIN_ENV = {
    "ProgramFiles": "C:/Program Files",
    "ProgramFiles(x86)": "C:/Program Files (x86)",
    "LocalAppData": "C:/Users/u/AppData/Local",
}
EDGE_EXE = "Microsoft/Edge/Application/msedge.exe"
CHROME_EXE = "Google/Chrome/Application/chrome.exe"


def _detect(
    platform: str,
    paths: Iterable[str] = (),
    programs: Iterable[str] = (),
    env: dict[str, str] | None = None,
) -> str | None:
    present = {Path(p) for p in paths}
    found = set(programs)
    return detect_channel(
        platform,
        env or {},
        exists=present.__contains__,
        which=lambda name: f"/usr/bin/{name}" if name in found else None,
    )


@pytest.mark.parametrize("root", sorted(WIN_ENV.values()))
def test_windows_finds_edge_in_every_root(root: str) -> None:
    assert _detect("win32", [f"{root}/{EDGE_EXE}"], env=WIN_ENV) == "msedge"


def test_windows_prefers_edge() -> None:
    root = WIN_ENV["ProgramFiles"]
    paths = [f"{root}/{CHROME_EXE}", f"{root}/{EDGE_EXE}"]
    assert _detect("win32", paths, env=WIN_ENV) == "msedge"


def test_windows_falls_back_to_chrome() -> None:
    path = f"{WIN_ENV['LocalAppData']}/{CHROME_EXE}"
    assert _detect("win32", [path], env=WIN_ENV) == "chrome"


def test_windows_without_env_vars() -> None:
    assert _detect("win32", [f"C:/Program Files/{EDGE_EXE}"]) is None


@pytest.mark.parametrize("base", ["/Applications", "/Users/u/Applications"])
def test_darwin_finds_chrome_and_edge(base: str) -> None:
    env = {"HOME": "/Users/u"}
    assert _detect("darwin", [f"{base}/Google Chrome.app"], env=env) == "chrome"
    assert _detect("darwin", [f"{base}/Microsoft Edge.app"], env=env) == "msedge"


def test_darwin_prefers_chrome() -> None:
    paths = ["/Applications/Microsoft Edge.app", "/Applications/Google Chrome.app"]
    assert _detect("darwin", paths) == "chrome"


@pytest.mark.parametrize(
    ("program", "channel"),
    [
        ("google-chrome", "chrome"),
        ("google-chrome-stable", "chrome"),
        ("microsoft-edge", "msedge"),
        ("microsoft-edge-stable", "msedge"),
    ],
)
def test_linux_uses_which(program: str, channel: str) -> None:
    assert _detect("linux", programs=[program]) == channel


def test_linux_prefers_chrome() -> None:
    assert _detect("linux", programs=["microsoft-edge", "google-chrome"]) == "chrome"


@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_nothing_installed(platform: str) -> None:
    assert _detect(platform, env=WIN_ENV) is None
