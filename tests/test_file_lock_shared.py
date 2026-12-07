"""The shared save lock (#2275): a lock whose owner may still be alive is
never taken, the timeout says when it is safe to clear one, a writer that
lost its lock never publishes, and a lock taken inside an opened folder is
never made anywhere else. A lock from another PID namespace on a computer of
the same name is another computer's, but one left before a reboot is
reclaimed as before (#2335)."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

import pytest

from wgsextract_cli.core import file_lock
from wgsextract_cli.core.file_lock import build_lock, shared_file_lock_at
from wgsextract_cli.core.utils import WGSExtractError

_NO_SUCH_PID = 2147483647
_THIS_PID_NAMESPACE = file_lock._pid_namespace()
# This boot, but another process table: a container sharing this computer's name.
_OTHER_PID_NAMESPACE = f"{(_THIS_PID_NAMESPACE or '').partition('/')[0]}/pid:[1]"
# A boot before the last reboot.
_EARLIER_BOOT_PID_NAMESPACE = "00000000-0000-0000-0000-000000000000/pid:[1]"
_needs_pid_namespace = pytest.mark.skipif(
    _THIS_PID_NAMESPACE is None, reason="no boot and PID namespace to compare"
)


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


@_needs_pid_namespace
def test_2335_a_shared_lock_from_another_pid_namespace_is_kept(
    tmp_path: Path,
) -> None:
    # A container with the host's network has its name but its own process
    # IDs, so a process ID missing here may be running there.
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    lock.write_text(
        json.dumps(
            {
                "pid": _NO_SUCH_PID,
                "host": socket.gethostname(),
                "token": "left",
                "pid_namespace": _OTHER_PID_NAMESPACE,
            }
        ),
        encoding="utf-8",
    )
    then = time.time() - 7200
    os.utime(lock, (then, then))

    with pytest.raises(WGSExtractError, match="Timed out"):
        with shared_file_lock_at(target, timeout=0.2):
            pytest.fail("took a lock a save in a container may still hold")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "left"


@_needs_pid_namespace
def test_2335_a_builder_lock_from_another_pid_namespace_expires_as_remote(
    tmp_path: Path,
) -> None:
    lock = tmp_path / "index.lock"
    lock.write_text(
        json.dumps(
            {
                "pid": _NO_SUCH_PID,
                "created": 0,
                "host": socket.gethostname(),
                "pid_namespace": _OTHER_PID_NAMESPACE,
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(WGSExtractError, match="Timed out"):
        with build_lock(str(lock), timeout=0):
            pytest.fail("a builder in a container was evicted")

    old = time.time() - 14 * 24 * 60 * 60
    os.utime(lock, (old, old))
    with build_lock(str(lock), timeout=0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


def test_2335_a_shared_lock_from_before_a_reboot_is_reclaimed(tmp_path: Path) -> None:
    # Its owner exited with the reboot, and a container shares this boot.
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    lock.write_text(
        json.dumps(
            {
                "pid": _NO_SUCH_PID,
                "host": socket.gethostname(),
                "token": "left",
                "pid_namespace": _EARLIER_BOOT_PID_NAMESPACE,
            }
        ),
        encoding="utf-8",
    )

    with shared_file_lock_at(target, timeout=5):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@pytest.mark.parametrize(
    "pid", [_NO_SUCH_PID, os.getppid()], ids=["exited", "reused-pid"]
)
def test_2335_a_builder_lock_from_before_a_reboot_is_reclaimed(
    tmp_path: Path, pid: int
) -> None:
    # A process ID in use since the reboot started later than the builder.
    lock = tmp_path / "index.lock"
    lock.write_text(
        json.dumps(
            {
                "pid": pid,
                "created": 0,
                "host": socket.gethostname(),
                "pid_namespace": _EARLIER_BOOT_PID_NAMESPACE,
            }
        ),
        encoding="utf-8",
    )

    assert not file_lock.held(str(lock))
    with build_lock(str(lock), timeout=0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@pytest.mark.parametrize("recorded", ["this-namespace", "older-record"])
def test_2335_a_dead_owner_in_this_pid_namespace_or_an_older_record_is_reclaimed(
    tmp_path: Path, recorded: str
) -> None:
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    owner: dict[str, object] = {
        "pid": _NO_SUCH_PID,
        "host": socket.gethostname(),
        "token": "left",
    }
    namespace = file_lock._pid_namespace()
    if recorded == "this-namespace" and namespace is not None:
        owner["pid_namespace"] = namespace
    lock.write_text(json.dumps(owner), encoding="utf-8")

    with shared_file_lock_at(target, timeout=5):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


def test_2335_a_lock_records_its_boot_and_pid_namespace_on_linux(
    tmp_path: Path,
) -> None:
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    expected = None
    if sys.platform == "linux":
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8")
        expected = f"{boot_id.strip()}/{os.readlink('/proc/self/ns/pid')}"

    with shared_file_lock_at(target, timeout=5):
        record = json.loads(lock.read_text(encoding="utf-8"))
    assert record.get("pid_namespace") == expected
