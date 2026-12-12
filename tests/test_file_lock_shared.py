"""The shared save lock (#2275): a lock whose owner may still be alive is
never taken, the timeout says when it is safe to clear one, a writer that
lost its lock never publishes, and a lock taken inside an opened folder is
never made anywhere else. A lock from another machine or PID namespace on a
computer of the same name, or one a reader that can't tell its own machine
finds, is never taken by process ID, but one left on this machine before a
reboot is reclaimed as before (#2335). Without machine IDs, only a lock from
this boot and PID namespace is (#2354)."""

from __future__ import annotations

import contextlib
import errno
import json
import os
import socket
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from wgsextract_cli.core import file_lock
from wgsextract_cli.core.file_lock import build_lock, shared_file_lock_at
from wgsextract_cli.core.utils import WGSExtractError

_NO_SUCH_PID = 2147483647
# This process's machine ID and its boot and PID namespace, on Linux.
_THIS_IDENTITY = file_lock._process_identity()
_THIS_MACHINE_ID, _THIS_PID_NAMESPACE = _THIS_IDENTITY or (None, "")
# This boot, but another process table: a container sharing this computer's name.
_OTHER_PID_NAMESPACE = f"{_THIS_PID_NAMESPACE.partition('/')[0]}/pid:[1]"
# A boot before the last reboot, or another machine's.
_OTHER_BOOT_PID_NAMESPACE = "00000000-0000-0000-0000-000000000000/pid:[1]"
_OTHER_MACHINE_ID = "fedcba9876543210fedcba9876543210"
_needs_identity = pytest.mark.skipif(
    _THIS_MACHINE_ID is None, reason="no machine ID, boot and PID namespace to compare"
)
_needs_pid_namespace = pytest.mark.skipif(
    _THIS_IDENTITY is None, reason="no boot and PID namespace to compare"
)

# (record's machine ID, record's PID namespace, this process's own identity:
# see the own_identity fixture) for an owner whose process ID can't be
# checked here.
_UNCHECKABLE_OWNERS = [
    # A container with the host's network has its name but its own process IDs.
    pytest.param(
        _THIS_MACHINE_ID,
        _OTHER_PID_NAMESPACE,
        "known",
        id="another-pid-namespace",
        marks=_needs_identity,
    ),
    # The same, from a container without a machine ID.
    pytest.param(
        None,
        _OTHER_PID_NAMESPACE,
        "known",
        id="another-pid-namespace-without-a-machine-id",
        marks=_needs_identity,
    ),
    # Another computer given this one's name, sharing the library.
    pytest.param(
        _OTHER_MACHINE_ID,
        _OTHER_BOOT_PID_NAMESPACE,
        "known",
        id="another-machine",
        marks=_needs_identity,
    ),
    # Windows or macOS reading a lock written from WSL.
    pytest.param(
        _OTHER_MACHINE_ID,
        _OTHER_BOOT_PID_NAMESPACE,
        "unknown",
        id="own-identity-unknown",
    ),
    # Containers without machine IDs that share this computer's name and boot.
    pytest.param(
        None,
        _OTHER_PID_NAMESPACE,
        "no-machine-id",
        id="no-machine-ids-another-pid-namespace",
        marks=_needs_pid_namespace,
    ),
    # Without machine IDs, another boot may be another computer's.
    pytest.param(
        None,
        _OTHER_BOOT_PID_NAMESPACE,
        "no-machine-id",
        id="no-machine-ids-another-boot",
        marks=_needs_pid_namespace,
    ),
]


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


@pytest.fixture
def own_identity(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[str]:
    """This process's own identity, the parameter: "known", as read here;
    "unknown", as on Windows and macOS, which can't tell their machine and
    PID namespace; or "no-machine-id", as in a Linux container without one."""
    if request.param == "known" or sys.platform != "linux":
        yield request.param
        return
    file_lock._process_identity.cache_clear()
    with pytest.MonkeyPatch.context() as patch:
        if request.param == "unknown":
            patch.setattr(sys, "platform", "darwin")
        else:
            missing = str(tmp_path / "machine-id")
            patch.setattr(file_lock, "MACHINE_ID_FILES", (missing,))
        yield request.param
    file_lock._process_identity.cache_clear()


def _identified(
    owner: dict[str, object], machine_id: str | None, namespace: str | None
) -> dict[str, object]:
    """``owner`` naming ``machine_id`` and ``namespace``, when given."""
    if machine_id is not None:
        owner = {**owner, "machine_id": machine_id}
    if namespace is not None:
        owner = {**owner, "pid_namespace": namespace}
    return owner


@pytest.mark.parametrize(
    ("machine_id", "namespace", "own_identity"),
    _UNCHECKABLE_OWNERS,
    indirect=["own_identity"],
)
@pytest.mark.usefixtures("own_identity")
def test_2335_a_shared_lock_whose_process_table_is_elsewhere_is_kept(
    tmp_path: Path, machine_id: str | None, namespace: str
) -> None:
    # A process ID missing here may be running there.
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    owner = {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "left"}
    lock.write_text(
        json.dumps(_identified(owner, machine_id, namespace)), encoding="utf-8"
    )
    then = time.time() - 7200
    os.utime(lock, (then, then))

    with pytest.raises(WGSExtractError, match="delete the lock"):
        with shared_file_lock_at(target, timeout=0.2):
            pytest.fail("took a lock a save elsewhere may still hold")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "left"


@pytest.mark.parametrize(
    ("machine_id", "namespace", "own_identity"),
    _UNCHECKABLE_OWNERS,
    indirect=["own_identity"],
)
@pytest.mark.usefixtures("own_identity")
def test_2335_a_builder_lock_whose_process_table_is_elsewhere_expires_as_remote(
    tmp_path: Path, machine_id: str | None, namespace: str
) -> None:
    lock = tmp_path / "index.lock"
    owner = {"pid": _NO_SUCH_PID, "created": 0, "host": socket.gethostname()}
    lock.write_text(
        json.dumps(_identified(owner, machine_id, namespace)), encoding="utf-8"
    )
    with pytest.raises(WGSExtractError, match="Timed out"):
        with build_lock(str(lock), timeout=0):
            pytest.fail("a builder elsewhere was evicted")

    old = time.time() - 14 * 24 * 60 * 60
    os.utime(lock, (old, old))
    with build_lock(str(lock), timeout=0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@pytest.mark.parametrize(
    ("machine_id", "namespace", "own_identity"),
    [
        # Its owner exited with the reboot, though a container shares this boot.
        pytest.param(
            _THIS_MACHINE_ID,
            _OTHER_BOOT_PID_NAMESPACE,
            "known",
            id="before-a-reboot",
            marks=_needs_identity,
        ),
        pytest.param(
            _THIS_MACHINE_ID,
            _THIS_PID_NAMESPACE,
            "known",
            id="this-pid-namespace",
            marks=_needs_identity,
        ),
        pytest.param(
            None,
            _THIS_PID_NAMESPACE,
            "no-machine-id",
            id="no-machine-ids-this-pid-namespace",
            marks=_needs_pid_namespace,
        ),
        # Older releases, and computers that can't tell them, name neither.
        pytest.param(None, None, "known", id="older-record"),
        pytest.param(None, None, "unknown", id="older-record-own-identity-unknown"),
    ],
    indirect=["own_identity"],
)
@pytest.mark.usefixtures("own_identity")
def test_2335_a_shared_lock_whose_dead_owner_was_on_this_machine_is_reclaimed(
    tmp_path: Path, machine_id: str | None, namespace: str | None
) -> None:
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    owner = {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "left"}
    lock.write_text(
        json.dumps(_identified(owner, machine_id, namespace)), encoding="utf-8"
    )

    with shared_file_lock_at(target, timeout=5):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@_needs_identity
@pytest.mark.parametrize(
    "pid", [_NO_SUCH_PID, os.getppid()], ids=["exited", "reused-pid"]
)
def test_2335_a_builder_lock_from_before_a_reboot_is_reclaimed(
    tmp_path: Path, pid: int
) -> None:
    # A process ID in use since the reboot started later than the builder.
    lock = tmp_path / "index.lock"
    owner = {"pid": pid, "created": 0, "host": socket.gethostname()}
    lock.write_text(
        json.dumps(_identified(owner, _THIS_MACHINE_ID, _OTHER_BOOT_PID_NAMESPACE)),
        encoding="utf-8",
    )

    assert not file_lock.held(str(lock))
    with build_lock(str(lock), timeout=0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@_needs_pid_namespace
@pytest.mark.parametrize("own_identity", ["no-machine-id"], indirect=True)
@pytest.mark.usefixtures("own_identity")
def test_2354_a_lock_left_without_a_machine_id_is_kept_in_another_pid_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A container without a machine ID, sharing this computer's name and boot:
    # its process ID, gone here, may still be running there.
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    owner = json.loads(file_lock._shared_lock_record())
    lock.write_text(
        json.dumps({**owner, "pid": _NO_SUCH_PID, "token": "left"}), encoding="utf-8"
    )
    readlink = os.readlink
    monkeypatch.setattr(
        os,
        "readlink",
        lambda link: "pid:[1]" if link == "/proc/self/ns/pid" else readlink(link),
    )
    file_lock._process_identity.cache_clear()

    with pytest.raises(WGSExtractError, match="delete the lock"):
        with shared_file_lock_at(target, timeout=0.2):
            pytest.fail("took a lock a save elsewhere may still hold")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "left"


def _linux_machine_id() -> str | None:
    for source in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        with contextlib.suppress(OSError):
            if machine_id := Path(source).read_text(encoding="utf-8").strip():
                return machine_id
    return None


@pytest.mark.parametrize("own_identity", ["known", "no-machine-id"], indirect=True)
def test_2335_a_lock_records_its_machine_boot_and_pid_namespace_on_linux(
    tmp_path: Path, own_identity: str
) -> None:
    # A container without a machine ID still names its boot and namespace (#2354).
    target = tmp_path / "catalog.toml"
    lock = target.with_name(f".{target.name}.lock")
    expected: dict[str, str] = {}
    if sys.platform == "linux":
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8")
        expected["pid_namespace"] = (
            f"{boot_id.strip()}/{os.readlink('/proc/self/ns/pid')}"
        )
        machine_id = _linux_machine_id()
        if machine_id is not None and own_identity == "known":
            expected["machine_id"] = machine_id

    with shared_file_lock_at(target, timeout=5):
        record = json.loads(lock.read_text(encoding="utf-8"))
    assert {
        key: record[key] for key in ("machine_id", "pid_namespace") if key in record
    } == expected


@_needs_identity
def test_2646_shared_lock_from_previous_boot_with_reused_live_pid_is_reclaimed(
    tmp_path: Path,
) -> None:
    # After a reboot, the old owner's PID is now held by a live process (os.getppid()).
    target = tmp_path / "config.toml"
    lock = target.with_name(f".{target.name}.lock")
    owner = {
        "pid": os.getppid(),
        "host": socket.gethostname(),
        "token": "before-reboot",
        "machine_id": _THIS_MACHINE_ID,
        "pid_namespace": _OTHER_BOOT_PID_NAMESPACE,
    }
    lock.write_text(json.dumps(owner), encoding="utf-8")

    with shared_file_lock_at(target, timeout=2):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@_needs_identity
def test_2646_builder_lock_from_previous_boot_is_reclaimed_even_on_access_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psutil

    lock = tmp_path / "index.lock"
    owner = {
        "pid": os.getppid(),
        "created": 0,
        "host": socket.gethostname(),
        "machine_id": _THIS_MACHINE_ID,
        "pid_namespace": _OTHER_BOOT_PID_NAMESPACE,
    }
    lock.write_text(json.dumps(owner), encoding="utf-8")

    def deny(pid: int) -> object:
        raise psutil.AccessDenied(pid)

    monkeypatch.setattr(psutil, "Process", deny)
    assert not file_lock.held(str(lock))


def test_2646_same_boot_pid_reuse_detected_via_start_time_and_live_owner_kept(
    tmp_path: Path,
) -> None:
    import psutil

    target = tmp_path / "config.toml"
    lock = target.with_name(f".{target.name}.lock")
    parent_pid = os.getppid()
    parent_created = psutil.Process(parent_pid).create_time()
    parent_ticks = file_lock._process_start_ticks(parent_pid)

    # Stale start time on a live PID proves the PID was reused -> reclaim immediately.
    stale_owner: dict[str, object] = {
        "pid": parent_pid,
        "host": socket.gethostname(),
        "token": "reused-pid",
        "created": parent_created - 100.0,
    }
    if parent_ticks is not None:
        stale_owner["proc_start_ticks"] = max(0, parent_ticks - 100)
    lock.write_text(
        json.dumps(file_lock._with_process_identity(stale_owner)), encoding="utf-8"
    )

    with shared_file_lock_at(target, timeout=2):
        recorded = json.loads(lock.read_text(encoding="utf-8"))
        assert recorded["pid"] == os.getpid()
        assert isinstance(recorded["created"], (int, float))
        if sys.platform == "linux":
            assert isinstance(recorded["proc_start_ticks"], int)
    assert not lock.exists()

    # Matching start time on a live PID means the original owner is still alive -> keep.
    live_owner: dict[str, object] = {
        "pid": parent_pid,
        "host": socket.gethostname(),
        "token": "live-owner",
        "created": parent_created,
    }
    if parent_ticks is not None:
        live_owner["proc_start_ticks"] = parent_ticks
    lock.write_text(
        json.dumps(file_lock._with_process_identity(live_owner)), encoding="utf-8"
    )

    with pytest.raises(WGSExtractError, match="Timed out waiting"):
        with shared_file_lock_at(target, timeout=0.15):
            pytest.fail("took a lock held by a live same-start-time owner")
    assert json.loads(lock.read_text(encoding="utf-8"))["token"] == "live-owner"


def test_2646_publish_write_failure_does_not_unlink_replacement_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    lock = file_lock._LockFile(lock_path)
    replacement = json.dumps(
        {"pid": os.getppid(), "host": socket.gethostname(), "token": "new-holder"}
    ).encode()

    def fail_after_swap(fd: int, data: bytes) -> int:
        # Simulate a stall where another saver reclaimed and replaced the empty lock.
        lock_path.unlink()
        lock_path.write_bytes(replacement)
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "write", fail_after_swap)

    with pytest.raises(OSError, match="disk full"):
        file_lock._publish_shared_lock(lock, b'{"pid":1,"host":"x","token":"mine"}')

    # The replacement holder's lock must remain intact.
    assert lock_path.read_bytes() == replacement
