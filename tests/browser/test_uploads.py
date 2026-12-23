"""What of a file is looked at, read and copied for an upload; no browser."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from santobot.browser.uploads import UploadError, look, read, stage


def test_the_bytes_are_those_of_the_file_that_was_looked_at(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"one")
    assert read(look(path)) == b"one"
    seen = look(path)
    path.write_bytes(b"other")
    with pytest.raises(UploadError, match="changed"):
        read(seen)


@pytest.mark.skipif(sys.platform == "win32", reason="links need a privilege there")
def test_a_link_is_neither_looked_at_nor_followed(tmp_path: Path) -> None:
    path, other = tmp_path / "a.txt", tmp_path / "secret"
    path.write_bytes(b"one")
    other.write_bytes(b"two")
    seen = look(path)
    path.unlink()
    path.symlink_to(other)
    with pytest.raises(UploadError, match="changed"):
        read(seen)
    with pytest.raises(UploadError, match="not a regular file"):
        look(path)


def test_copies_keep_their_names_apart(tmp_path: Path) -> None:
    paths = [Path(p) for p in stage(tmp_path / "s", [("a.txt", b"1"), ("a.txt", b"2")])]
    assert [p.name for p in paths] == ["a.txt", "a.txt"] and paths[0] != paths[1]
    assert [p.read_bytes() for p in paths] == [b"1", b"2"]


def test_a_file_with_another_name_elsewhere_is_not_taken(tmp_path: Path) -> None:
    path = tmp_path / "a.txt"
    path.write_bytes(b"one")
    seen = look(path)
    os.link(path, tmp_path / "other")
    with pytest.raises(UploadError, match="hard link"):
        read(seen)
    with pytest.raises(UploadError, match="hard link"):
        look(path)
