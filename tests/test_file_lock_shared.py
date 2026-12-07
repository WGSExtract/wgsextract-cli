"""The shared save lock (#2275): a lock whose owner may still be alive is
never taken, the timeout says when it is safe to clear one, a writer that
lost its lock never publishes, and a lock taken inside an opened folder is
never made anywhere else."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

from wgsextract_cli.core.file_lock import shared_file_lock_at
from wgsextract_cli.core.utils import WGSExtractError


def _leave_lock(target: Path, *, host: str, pid: int, age: float) -> Path:
    """A lock on ``target`` left ``age`` seconds ago by ``pid`` on ``host``."""
    lock = target.with_name(f".{target.name}.lock")
    lock.write_text(
        json.dumps({"pid": pid, "host": host, "token": "left"}), encoding="utf-8"
    )
    then = time.time() - age
    os.utime(lock, (then, then))
    return lock


@pytest.mark.parametrize(
    "owner",
    [
        {"host": "another-computer", "pid": 4242},
        # This computer, but a process ID now used by another live process.
        {"host": socket.gethostname(), "pid": os.getppid()},
    ],
    ids=["another-computer", "reused-pid"],
)
def test_2275_an_old_lock_whose_owner_may_be_alive_is_kept_and_named(
    tmp_path: Path, owner: dict[str, object]
) -> None:
    # A save suspended this long may still resume and publish, so age alone
    # never hands its lock to another save.
    target = tmp_path / "catalog.toml"
    host = str(owner["host"])
    lock = _leave_lock(target, host=host, pid=int(owner["pid"]), age=7200)

    with pytest.raises(WGSExtractError) as raised:
        with shared_file_lock_at(
            target, timeout=0.2, busy_with="saving this person's catalog.toml"
        ):
            pytest.fail("took a lock a live save may still hold")
    message = str(raised.value)
    assert f"a WGS Extract run on {host} is saving this person's" in message
    assert (
        f"If no other WGS Extract run on {host} is saving this person's "
        f"catalog.toml, delete {lock}"
    ) in message
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "left"


def test_2275_a_lock_deleted_while_held_stops_the_publish(tmp_path: Path) -> None:
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")

    with pytest.raises(WGSExtractError, match="Lost the lock"):
        with shared_file_lock_at(target, timeout=5) as confirm_held:
            confirm_held()
            # Someone deletes the lock by hand and another save takes it.
            lock.unlink()
            _leave_lock(target, host="another-computer", pid=4242, age=0)
            confirm_held()
            pytest.fail("published without holding the lock")
    # The other save's lock is not removed on the way out.
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "left"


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
