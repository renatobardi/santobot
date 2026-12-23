"""Names, places and records of downloads; no browser."""

from __future__ import annotations

import asyncio
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from santobot.browser.downloads import (
    Downloads,
    _Record,
    _Running,
    _Watched,
    inert_name,
    mark_from_internet,
    safe_name,
    save_into,
)


@pytest.mark.parametrize(
    ("suggested", "name"),
    [
        ("report.pdf", "report.pdf"),
        ("../../etc/passwd", "passwd"),
        ("..\\..\\boot.ini", "boot.ini"),
        ("/abs/x.txt", "x.txt"),
        ("..", "download"),
        ("", "download"),
        (".bashrc", "bashrc"),
        (" . .env", "env"),
        ("a\x00b\x1f\n.txt", "ab.txt"),
        ("evil\u202egpj.exe", "evilgpj.exe"),  # a right-to-left override hides the extension
        ("zero\u200bwidth.txt", "zerowidth.txt"),
        ('a<b>c:d"e|f?g*.txt', "a_b_c_d_e_f_g_.txt"),
        ("name.txt. . .", "name.txt"),
        ("con", "_con"),
        ("CON.txt", "_CON.txt"),
        ("nul .tar.gz", "_nul .tar.gz"),
        ("Com7.log", "_Com7.log"),
        ("lpt¹", "_lpt¹"),
        ("conin$", "_conin$"),
        ("console.log", "console.log"),
    ],
)
def test_the_name_a_site_gives_becomes_a_safe_base_name(suggested: str, name: str) -> None:
    assert safe_name(suggested) == name


def test_a_long_name_is_cut_and_keeps_its_extension() -> None:
    name = safe_name("á" * 500 + ".pdf")
    assert name.endswith(".pdf") and len(name.encode()) <= 200
    assert len(safe_name("x" * 500).encode()) <= 200
    assert len(safe_name("a." + "b" * 500).encode()) <= 200


def _source(tmp_path: Path, content: bytes = b"hello") -> Path:
    source = tmp_path / "partial"
    source.write_bytes(content)
    return source


def test_saving_never_overwrites_and_gives_no_execute_permission(tmp_path: Path) -> None:
    source = _source(tmp_path)
    workspace = tmp_path / "work"
    workspace.mkdir()
    first = save_into(workspace, "a.txt", source)
    source.write_bytes(b"other")
    second = save_into(workspace, "a.txt", source)
    assert (first.name, second.name) == ("a.txt", "a (2).txt")
    assert (workspace / "downloads" / "a.txt").read_bytes() == b"hello"
    assert (second.size, len(second.sha256)) == (5, 64)
    if sys.platform != "win32":
        mode = (workspace / "downloads" / "a.txt").stat().st_mode
        assert not mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege there")
def test_a_downloads_folder_that_is_a_link_is_refused(tmp_path: Path) -> None:
    workspace, outside = tmp_path / "work", tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (workspace / "downloads").symlink_to(outside)
    with pytest.raises(OSError, match="link"):
        save_into(workspace, "a.txt", _source(tmp_path))
    assert not list(outside.iterdir())


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege there")
def test_a_name_taken_by_a_link_is_not_followed(tmp_path: Path) -> None:
    workspace = tmp_path / "work"
    (workspace / "downloads").mkdir(parents=True)
    target = tmp_path / "target"
    (workspace / "downloads" / "a.txt").symlink_to(target)
    assert save_into(workspace, "a.txt", _source(tmp_path)).name == "a (2).txt"
    assert not target.exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="the quarantine attribute is macOS'")
def test_a_download_is_marked_as_coming_from_the_internet(tmp_path: Path) -> None:
    path = _source(tmp_path)
    assert mark_from_internet(path)


def test_marking_is_not_claimed_where_it_is_not_done(tmp_path: Path) -> None:
    assert not mark_from_internet(_source(tmp_path), "linux")


def test_a_secret_in_a_name_is_redacted_before_the_name_is_cut() -> None:
    secret = "ghp_" + "a1B2" * 10
    name = safe_name("x" * 180 + " " + secret + ".txt")
    assert "ghp_" not in name and name.endswith(".txt")
    assert safe_name("notes.txt") == "notes.txt"


@pytest.mark.parametrize(
    "name",
    [
        "report.pdf",
        "photo.JPEG",
        "song.mp3",
        "clip.mp4",
        "backup.tar.gz",
        "data.csv",
        "notes.txt",
        "sheet.xlsx",
    ],
)
def test_a_passive_file_keeps_its_name(name: str) -> None:
    assert inert_name(name) == name


@pytest.mark.parametrize(
    "name",
    [
        "conftest.py",
        "run.sh",
        "setup.exe",
        "page.html",
        "Makefile",
        "download",
        "macro.xlsm",
        "ci.yml",
        "package.json",
        "Package.JSON",
        "tsconfig.json",
        "tsconfig.build.json",
        "composer.json",
        "CMakeLists.txt",
        "requirements.txt",
        "requirements-dev.txt",
        "test_docs.txt",  # pytest runs the examples of test*.txt
        "CLAUDE.md",
        "AGENTS.md",
        "\uff50ackage.json",  # a full-width letter
        "package.j\u017fon",  # a long s, which folds to "s"
    ],
)
def test_anything_else_is_made_inert(name: str) -> None:
    assert inert_name(name) == f"{name}.download"


def test_an_inert_name_still_fits() -> None:
    name = inert_name(safe_name("x" * 500 + ".py"))
    assert name.endswith(".py.download") and len(name.encode()) <= 200


class _Swapping:
    """A source that, while it is being copied, has the folder swapped for a link."""

    def __init__(self, workspace: Path, outside: Path, fail: bool) -> None:
        self.workspace, self.outside, self.fail = workspace, outside, fail
        self.left = [b"hello"]

    def open(self, mode: str) -> _Swapping:
        return self

    def __enter__(self) -> _Swapping:
        return self

    def __exit__(self, *args: object) -> None:
        pass

    def read(self, size: int) -> bytes:
        folder = self.workspace / "downloads"
        if not folder.is_symlink():
            folder.rename(self.workspace / "moved")
            folder.symlink_to(self.outside)
        if self.fail:
            raise OSError(28, "no space left")
        return self.left.pop() if self.left else b""


def _quarantined(path: Path) -> bool:
    command = ["xattr", "-p", "com.apple.quarantine", str(path)]
    return subprocess.run(command, capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege there")
@pytest.mark.parametrize("fail", [True, False], ids=["removing", "marking"])
def test_a_folder_swapped_while_saving_leads_nowhere_else(tmp_path: Path, fail: bool) -> None:
    workspace, outside = tmp_path / "work", tmp_path / "outside"
    workspace.mkdir()
    outside.mkdir()
    (outside / "a.txt").write_bytes(b"theirs")
    source = _Swapping(workspace, outside, fail)
    if fail:
        with pytest.raises(OSError, match="no space"):
            save_into(workspace, "a.txt", source)  # type: ignore[arg-type]
        assert not (workspace / "moved" / "a.txt").exists()
    else:
        assert save_into(workspace, "a.txt", source).marked == (sys.platform == "darwin")  # type: ignore[arg-type]
    assert (outside / "a.txt").read_bytes() == b"theirs"
    if sys.platform == "darwin":
        assert not _quarantined(outside / "a.txt")
        assert fail or _quarantined(workspace / "moved" / "a.txt")


async def _refused(downloads: Downloads, told: list[tuple[str, str]], name: str) -> None:
    class Cdp:
        async def send(self, method: str, params: object = None) -> None:
            pass

    async def source(frame: str) -> bool:
        return False

    watched = _Watched(
        Cdp(),
        RuntimeError,
        source,
        lambda url: False,
        lambda url: False,
        lambda what, bare: told.append((what, bare)),
    )
    running = _Running()
    running.gone.set()
    await downloads._refuse(watched, "g", "https://x.example/f", _Record(name), running, "no")


def _downloads(tmp_path: Path, audit: list[dict[str, object]]) -> Downloads:
    return Downloads(
        tmp_path / "partial",
        workspace=lambda: tmp_path,
        record=lambda kind, payload: audit.append(payload),
        denied=lambda path: False,
    )


async def test_a_flood_of_refusals_is_counted_rather_than_audited_one_by_one(
    tmp_path: Path,
) -> None:
    audit: list[dict[str, object]] = []
    downloads = _downloads(tmp_path, audit)
    for _ in range(50):
        await _refused(downloads, [], "a.txt")
    await downloads.closed()
    assert len(audit) == 11 and audit[-1] == {"more_refused": 40}


async def test_the_count_is_audited_once_the_minute_is_over(tmp_path: Path) -> None:
    audit: list[dict[str, object]] = []
    downloads = _downloads(tmp_path, audit)
    downloads.window_s = 0.05
    for _ in range(12):
        await _refused(downloads, [], "a.txt")
    await asyncio.sleep(0.2)
    assert audit[-1] == {"more_refused": 2}


async def test_what_a_sealed_page_is_told_of_a_refusal_has_no_name(tmp_path: Path) -> None:
    told: list[tuple[str, str]] = []
    await _refused(_downloads(tmp_path, []), told, "hunter2.txt")
    ((what, bare),) = told
    assert "hunter2" in what and "hunter2" not in bare


@pytest.mark.parametrize(
    "name",
    [
        "data.json",
        "readme.md",
        "AGENTS.override.md",
        "nodemon.json",
        "wrangler.json",
        "lefthook.json",
        "plugin.json",
    ],
)
def test_no_json_or_markdown_keeps_its_name(name: str) -> None:
    assert inert_name(name) == f"{name}.download"
