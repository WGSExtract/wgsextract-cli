"""The shared save lock (#2275): a lock no live save can still hold is
reclaimed, the timeout says how to clear one, and a lock taken inside an
opened folder is never made anywhere else."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from wgsextract_cli.core.file_lock import shared_file_lock_at


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory descriptors")
def test_2275_a_lock_in_an_opened_folder_follows_it_and_never_makes_folders(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Alice"
    folder.mkdir()
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        # The folder moves and its old path now leads somewhere that isn't there.
        moved = folder.rename(tmp_path / "Alice-moved")
        folder.symlink_to(tmp_path / "outside" / "deep", target_is_directory=True)
        target = folder / "catalog.toml"

        with shared_file_lock_at(target, timeout=5, dir_fd=descriptor):
            assert (moved / ".catalog.toml.lock").is_file()
        assert not (tmp_path / "outside").exists()
        assert sorted(p.name for p in moved.iterdir()) == []
    finally:
        os.close(descriptor)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX directory descriptors")
def test_2275_a_lock_in_an_opened_folder_never_follows_a_linked_lock(
    tmp_path: Path,
) -> None:
    folder = tmp_path / "Alice"
    folder.mkdir()
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("not a lock", encoding="utf-8")
    (folder / ".catalog.toml.lock").symlink_to(elsewhere)
    descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            with shared_file_lock_at(
                folder / "catalog.toml", timeout=5, dir_fd=descriptor
            ):
                pytest.fail("took a lock through a link")
    finally:
        os.close(descriptor)
    assert elsewhere.read_text(encoding="utf-8") == "not a lock"
    assert (folder / ".catalog.toml.lock").is_symlink()
