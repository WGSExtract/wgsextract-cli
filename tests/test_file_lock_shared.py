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


class _FastFileLockTime:
    """Module proxy for ``file_lock.time`` that advances its monotonic clock on
    ``sleep`` without wall-clock delays in single-threaded timeout tests."""

    def __init__(self) -> None:
        self._now = time.monotonic()

    def monotonic(self) -> float:
        return self._now

    def sleep(self, seconds: float) -> None:
        self._now += max(0.0, float(seconds))

    def __getattr__(self, name: str) -> object:
        return getattr(time, name)


def _use_fast_lock_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(file_lock, "time", _FastFileLockTime())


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
    tmp_path: Path, owner: dict[str, object], monkeypatch: pytest.MonkeyPatch
) -> None:
    # A save suspended this long may still resume and publish, so age alone
    # never hands its lock to another save.
    _use_fast_lock_clock(monkeypatch)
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
    tmp_path: Path,
    machine_id: str | None,
    namespace: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A process ID missing here may be running there.
    _use_fast_lock_clock(monkeypatch)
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
    _use_fast_lock_clock(monkeypatch)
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
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psutil

    _use_fast_lock_clock(monkeypatch)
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
        # Release our handle first on Windows so unlink succeeds; cleanup suppresses EBADF.
        if sys.platform == "win32":
            os.close(fd)
        lock_path.unlink()
        lock_path.write_bytes(replacement)
        raise OSError(errno.ENOSPC, "disk full")

    monkeypatch.setattr(os, "write", fail_after_swap)

    with pytest.raises(OSError, match="disk full"):
        file_lock._publish_shared_lock(lock, b'{"pid":1,"host":"x","token":"mine"}')

    # The replacement holder's lock must remain intact.
    assert lock_path.read_bytes() == replacement


def test_2646_two_waiters_with_stale_lock_and_stale_guard_fail_closed_without_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    guard_path = lock_path.with_name(f"{lock_path.name}.reclaim")
    stale_lock = json.dumps(
        file_lock._with_process_identity(
            {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "stale-lock"}
        )
    )
    stale_guard = json.dumps(
        file_lock._with_process_identity(
            {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "stale-guard"}
        )
    )
    lock_path.write_text(stale_lock, encoding="utf-8")
    guard_path.write_text(stale_guard, encoding="utf-8")

    barrier = threading.Barrier(2, timeout=5)
    real_open = os.open

    def sync_guard_open(
        path: os.PathLike[str] | str, flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        if Path(path) == guard_path and (flags & os.O_EXCL):
            barrier.wait()
        return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", sync_guard_open)

    entered = 0
    entered_lock = threading.Lock()

    def waiter() -> BaseException | None:
        nonlocal entered
        try:
            with shared_file_lock_at(target, timeout=1.0):
                with entered_lock:
                    entered += 1
        except BaseException as error:
            return error
        return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [
            f.result(timeout=5) for f in (pool.submit(waiter), pool.submit(waiter))
        ]

    assert entered == 0
    for outcome in outcomes:
        assert isinstance(outcome, WGSExtractError)
        assert "Abandoned lock reclaim guard" in str(outcome)
    assert lock_path.read_text(encoding="utf-8") == stale_lock
    assert guard_path.read_text(encoding="utf-8") == stale_guard


@pytest.mark.parametrize("phase", ["publish", "reclaim"])
def test_reclaim_guard_released_during_owner_check_is_not_abandoned(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str
) -> None:
    target = tmp_path / "config.toml"
    lock_path = tmp_path / ".config.toml.lock"
    guard = file_lock._LockFile(tmp_path / ".config.toml.lock.reclaim")
    owner = file_lock._shared_lock_record()
    stale = file_lock._shared_lock_record()
    if phase == "publish":
        assert file_lock._create_shared_lock(guard, owner)
    else:
        # Make the guard appear only after the waiter finds the stale main lock.
        lock_path.write_bytes(stale)

    guard_read = released = False
    real_read = Path.read_bytes
    real_lstat = os.lstat

    def read_record(path: Path) -> bytes:
        nonlocal guard_read
        record = real_read(path)
        if path == lock_path and record == stale and not released:
            assert file_lock._create_shared_lock(guard, owner)
            guard_read = False  # Ignore the creator's own read-back.
        elif path == guard.path:
            guard_read = True
        return record

    def after_stat(
        path: os.PathLike[str] | str, *, dir_fd: int | None = None
    ) -> os.stat_result:
        nonlocal released
        info = real_lstat(path, dir_fd=dir_fd)
        if path == guard.path and guard_read and not released:
            # Release after the waiter reads both the guard record and its age.
            released = True
            file_lock._release_shared_lock(guard, owner)
        return info

    monkeypatch.setattr(Path, "read_bytes", read_record)
    monkeypatch.setattr(os, "lstat", after_stat)
    try:
        with shared_file_lock_at(target, timeout=5) as confirm_held:
            assert released
            confirm_held()
    finally:
        if not released:
            file_lock._release_shared_lock(guard, owner)
    assert not guard.exists()
    assert not lock_path.exists()


def test_2646_two_waiters_with_stale_lock_never_overlap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    from concurrent.futures import ThreadPoolExecutor

    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    guard_path = lock_path.with_name(f"{lock_path.name}.reclaim")
    lock_path.write_text(
        json.dumps(
            file_lock._with_process_identity(
                {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "stale"}
            )
        ),
        encoding="utf-8",
    )

    barrier = threading.Barrier(2, timeout=5)
    synced = False
    sync_lock = threading.Lock()
    first_in_cs = threading.Event()
    second_contended = threading.Event()
    real_open = os.open

    def sync_first_guard_open(
        path: os.PathLike[str] | str, flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        nonlocal synced
        target_path = Path(path)
        if target_path == guard_path and (flags & os.O_EXCL):
            wait_now = False
            with sync_lock:
                if not synced:
                    wait_now = True
            if wait_now:
                if barrier.wait() == 0:
                    with sync_lock:
                        synced = True
        try:
            return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]
        except FileExistsError:
            if (
                target_path == lock_path
                and first_in_cs.is_set()
                and not second_contended.is_set()
            ):
                second_contended.set()
            raise

    monkeypatch.setattr(os, "open", sync_first_guard_open)

    active = 0
    max_active = 0
    completed = 0
    state_lock = threading.Lock()

    def waiter() -> None:
        nonlocal active, max_active, completed
        with shared_file_lock_at(target, timeout=5.0):
            with state_lock:
                active += 1
                max_active = max(max_active, active)
                first = not first_in_cs.is_set()
                if first:
                    first_in_cs.set()
            if first:
                assert second_contended.wait(5)
            with state_lock:
                active -= 1
                completed += 1

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = (pool.submit(waiter), pool.submit(waiter))
        try:
            for fut in futures:
                fut.result(timeout=5)
        finally:
            second_contended.set()

    assert completed == 2
    assert max_active == 1
    assert second_contended.is_set()
    assert not lock_path.exists()
    assert not guard_path.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX hidepid=2 procfs behavior")
def test_2646_hidden_linux_pid_with_missing_procfs_and_eperm_preserves_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psutil

    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    hidden_pid = 424242
    owner = file_lock._with_process_identity(
        {
            "pid": hidden_pid,
            "host": socket.gethostname(),
            "token": "other-user-live",
            "proc_start_ticks": 123456,
            "created": 1700000000.0,
        }
    )
    lock_path.write_text(json.dumps(owner), encoding="utf-8")

    # Simulate Linux hidepid=2: /proc/<pid>/stat yields ENOENT (so both
    # _process_start_ticks returns None and psutil.Process raises NoSuchProcess),
    # while os.kill(pid, 0) returns EPERM (live process owned by another user).
    kill_error: list[OSError] = [
        PermissionError(errno.EPERM, "Operation not permitted")
    ]
    real_kill = os.kill

    def fake_kill(pid: int, sig: int) -> None:
        if pid == hidden_pid and sig == 0:
            raise kill_error[0]
        assert sig == 0, f"Unexpected non-probe signal {sig} in hidepid lock test"
        real_kill(pid, 0)

    real_process = psutil.Process

    def fake_process(pid: int | None = None) -> object:
        if pid == hidden_pid:
            raise psutil.NoSuchProcess(hidden_pid)
        return real_process(pid)

    real_read_text = Path.read_text

    def fake_read_text(self: Path, *args: object, **kwargs: object) -> str:
        if str(self) == f"/proc/{hidden_pid}/stat":
            raise FileNotFoundError(
                errno.ENOENT, "No such file or directory", str(self)
            )
        return real_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_text", fake_read_text)
    monkeypatch.setattr(os, "kill", fake_kill)
    monkeypatch.setattr(psutil, "Process", fake_process)
    _use_fast_lock_clock(monkeypatch)

    # EPERM proves the hidden PID is live -> shared lock MUST be preserved.
    with pytest.raises(WGSExtractError, match="Timed out waiting"):
        with shared_file_lock_at(target, timeout=0.15):
            pytest.fail("overtook live lock hidden by hidepid=2")
    assert (
        json.loads(lock_path.read_text(encoding="utf-8"))["token"] == "other-user-live"
    )

    # Build lock also preserves a hidden live PID when psutil raises NoSuchProcess.
    index_lock = tmp_path / "index.lock"
    index_lock.write_text(json.dumps(owner), encoding="utf-8")
    assert file_lock.held(str(index_lock))

    # Only ESRCH proves the PID exited -> reclaim both locks cleanly.
    kill_error[0] = ProcessLookupError(errno.ESRCH, "No such process")
    assert not file_lock.held(str(index_lock))
    with shared_file_lock_at(target, timeout=2.0):
        assert json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock_path.exists()


def test_2646_windows_shared_lock_creation_time_matching_and_reused_live_pid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import ctypes
    from types import SimpleNamespace
    from typing import Any
    from unittest.mock import Mock

    import psutil

    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    peer_pid = os.getppid() if os.getppid() > 0 else 1
    # Exact 64-bit Windows FILETIME values (> JS Number.MAX_SAFE_INTEGER).
    own_ft = "134150123456789012"
    peer_ft = "134150123456789099"
    stale_ft = "134150123456789001"
    current_peer_ft: list[str | None] = [peer_ft]

    def open_process(access: int, inherit: bool, pid: int) -> int:
        if pid == peer_pid:
            return 0 if current_peer_ft[0] is None else 200
        return 0

    def get_process_times(
        handle: int, created: Any, exited: Any, kernel: Any, user: Any
    ) -> int:
        raw = own_ft if handle == 100 else current_peer_ft[0]
        if raw is None:
            return 0
        ft = int(raw)
        created._obj.dwLowDateTime = ft & 0xFFFFFFFF
        created._obj.dwHighDateTime = (ft >> 32) & 0xFFFFFFFF
        return 1

    kernel32 = SimpleNamespace(
        GetCurrentProcess=Mock(return_value=100),
        OpenProcess=Mock(side_effect=open_process),
        GetProcessTimes=Mock(side_effect=get_process_times),
        CloseHandle=Mock(return_value=1),
    )

    monkeypatch.setattr(file_lock.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", lambda name, **kw: kernel32, raising=False)
    file_lock._process_identity.cache_clear()
    monkeypatch.setattr(psutil, "pid_exists", lambda pid: pid == peer_pid)
    _use_fast_lock_clock(monkeypatch)

    try:
        # 1. Python writer publishes win_proc_creation_time for Node readers.
        record = json.loads(file_lock._shared_lock_record())
        assert record["win_proc_creation_time"] == own_ft

        # 2. Node-written record (win_proc_creation_time only, no 'created') with
        #    matching live PID creation time is preserved.
        live_node_record = json.dumps(
            {
                "pid": peer_pid,
                "host": socket.gethostname(),
                "token": "node-live",
                "win_proc_creation_time": peer_ft,
            }
        )
        lock_path.write_text(live_node_record, encoding="utf-8")
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target, timeout=0.15):
                pytest.fail("overtook matching Windows Node lock owner")
        assert lock_path.read_text(encoding="utf-8") == live_node_record

        # 3. Node-written record for a reused live PID (different FILETIME) is reclaimed.
        reused_node_record = json.dumps(
            {
                "pid": peer_pid,
                "host": socket.gethostname(),
                "token": "node-reused",
                "win_proc_creation_time": stale_ft,
            }
        )
        lock_path.write_text(reused_node_record, encoding="utf-8")
        with shared_file_lock_at(target, timeout=2.0):
            active = json.loads(lock_path.read_text(encoding="utf-8"))
            assert active["pid"] == os.getpid()
            assert active["win_proc_creation_time"] == own_ft
        assert not lock_path.exists()

        # 4. Inaccessible live Windows PID (creation time unreadable) fails closed.
        current_peer_ft[0] = None
        lock_path.write_text(reused_node_record, encoding="utf-8")
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target, timeout=0.15):
                pytest.fail("overtook unreadable live Windows PID")
        assert lock_path.read_text(encoding="utf-8") == reused_node_record
    finally:
        file_lock._process_identity.cache_clear()


@pytest.mark.skipif(sys.platform != "win32", reason="Real Windows GetProcessTimes")
def test_2646_windows_real_get_process_times_matches_and_detects_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    _use_fast_lock_clock(monkeypatch)
    target = tmp_path / "config.toml"
    lock_path = target.with_name(f".{target.name}.lock")
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        actual_ft = file_lock._windows_process_creation_time(child.pid)
        assert actual_ft is not None and actual_ft.isdigit() and int(actual_ft) > 0

        # Matching real creation time -> preserved.
        live_record = json.dumps(
            {
                "pid": child.pid,
                "host": socket.gethostname(),
                "token": "win-real-live",
                "win_proc_creation_time": actual_ft,
            }
        )
        lock_path.write_text(live_record, encoding="utf-8")
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target, timeout=0.2):
                pytest.fail("overtook real live Windows process")
        assert lock_path.read_text(encoding="utf-8") == live_record

        # Mismatched creation time on the same live PID -> reclaimed.
        lock_path.write_text(
            json.dumps(
                {
                    "pid": child.pid,
                    "host": socket.gethostname(),
                    "token": "win-real-reused",
                    "win_proc_creation_time": str(int(actual_ft) - 10_000_000),
                }
            ),
            encoding="utf-8",
        )
        with shared_file_lock_at(target, timeout=2.0):
            assert (
                json.loads(lock_path.read_text(encoding="utf-8"))["pid"] == os.getpid()
            )
        assert not lock_path.exists()
    finally:
        child.terminate()
        child.wait(timeout=5)


@pytest.mark.parametrize("raw", ["null", "[]", '"not-an-object"', "42"])
def test_2646_malformed_non_object_build_lock_uses_age_recovery(
    tmp_path: Path, raw: str
) -> None:
    lock = tmp_path / "index.lock"
    lock.write_text(raw, encoding="utf-8")

    # Fresh malformed record falls back to age-based recovery instead of raising AttributeError.
    assert file_lock.held(str(lock), timeout=1800)

    # Once older than timeout, build_lock reclaims it cleanly.
    old = time.time() - 3600
    os.utime(lock, (old, old))
    assert not file_lock.held(str(lock), timeout=1800)
    with build_lock(str(lock), timeout=0):
        assert json.loads(lock.read_text(encoding="utf-8"))["pid"] == os.getpid()
    assert not lock.exists()


@pytest.mark.skipif(
    sys.platform == "win32", reason="POSIX unlinked-fd write after stall"
)
def test_2294_stalled_lock_maker_writing_after_reclaim_never_overlaps_or_evicts_replacement(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave a stalled lock maker (pausing before os.write
    and before read-back) with a reclaimer (pausing before unlinking the aged
    empty lock): across every schedule, mutual exclusion holds, neither loses
    an acquired lock, and no lock or reclaim guard leaks."""
    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    run_index = 0

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"stall-{run_index}"
        run_dir.mkdir()
        target = run_dir / "config.toml"
        lock_path = target.with_name(f".{target.name}.lock")
        guard_path = lock_path.with_name(f"{lock_path.name}.reclaim")

        real_write = os.write
        real_read_bytes = Path.read_bytes
        real_unlink = Path.unlink
        real_sleep = time.sleep
        maker_stalled_write = False
        maker_stalled_readback = False
        reclaimer_stalled_unlink = False

        def hooked_write(fd: int, data: bytes) -> int:
            nonlocal maker_stalled_write
            if scheduler.current_op() == "maker" and not maker_stalled_write:
                maker_stalled_write = True
                # Age the empty lock past the unwritten-lock threshold.
                minute_ago = time.time() - 60
                os.utime(lock_path, (minute_ago, minute_ago))
                scheduler.hold("maker:before_write")
            return real_write(fd, data)

        def hooked_read_bytes(self: Path) -> bytes:
            nonlocal maker_stalled_readback
            if (
                scheduler.current_op() == "maker"
                and self == lock_path
                and maker_stalled_write
                and not maker_stalled_readback
            ):
                maker_stalled_readback = True
                scheduler.hold("maker:before_readback")
            return real_read_bytes(self)

        def hooked_unlink(self: Path, missing_ok: bool = False) -> None:
            nonlocal reclaimer_stalled_unlink
            op = scheduler.current_op()
            if op == "reclaimer" and self == lock_path and not reclaimer_stalled_unlink:
                reclaimer_stalled_unlink = True
                scheduler.hold("reclaimer:before_unlink")
            real_unlink(self, missing_ok=missing_ok)
            if op is not None and self in (lock_path, guard_path):
                scheduler.unblock()

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        patch = pytest.MonkeyPatch()
        patch.setattr(os, "write", hooked_write)
        patch.setattr(Path, "read_bytes", hooked_read_bytes)
        patch.setattr(Path, "unlink", hooked_unlink)
        patch.setattr(time, "sleep", hooked_sleep)

        active = 0
        max_active = 0
        completed = 0

        def acquire_and_hold(op: str) -> None:
            nonlocal active, max_active, completed
            with shared_file_lock_at(target, timeout=5.0) as confirm_held:
                active += 1
                max_active = max(max_active, active)
                scheduler.hold(f"{op}:in_cs")
                confirm_held()
                active -= 1
                completed += 1

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            assert completed == 2
            assert max_active == 1, (
                f"mutual exclusion violated: max_active={max_active}"
            )
            assert not lock_path.exists()
            assert not guard_path.exists()

        return ScenarioSpec(
            operations={
                "maker": lambda: acquire_and_hold("maker"),
                "reclaimer": lambda: acquire_and_hold("reclaimer"),
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 8


def test_2294_late_reclaimer_past_precheck_never_evicts_new_live_owner(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave two waiters passing the unguarded abandoned-lock
    precheck and racing to acquire the reclaim guard and live lock: across
    every schedule, the late reclaimer preserves the new live owner."""
    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    run_index = 0

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"reclaim-{run_index}"
        run_dir.mkdir()
        target = run_dir / "config.toml"
        lock_path = target.with_name(f".{target.name}.lock")
        guard_path = lock_path.with_name(f"{lock_path.name}.reclaim")
        lock_path.write_text(
            json.dumps(
                file_lock._with_process_identity(
                    {
                        "pid": _NO_SUCH_PID,
                        "host": socket.gethostname(),
                        "token": "stale",
                    }
                )
            ),
            encoding="utf-8",
        )

        real_lstat = os.lstat
        real_open = os.open
        real_unlink = Path.unlink
        real_sleep = time.sleep
        prechecked: set[str] = set()
        guarded: set[str] = set()

        def hooked_lstat(
            path: os.PathLike[str] | str, *, dir_fd: int | None = None
        ) -> os.stat_result:
            info = real_lstat(path, dir_fd=dir_fd)
            op = scheduler.current_op()
            if (
                op is not None
                and dir_fd is None
                and Path(path) == lock_path
                and op not in prechecked
            ):
                prechecked.add(op)
                scheduler.hold(f"{op}:after_precheck")
            return info

        def hooked_open(
            path: os.PathLike[str] | str,
            flags: int,
            mode: int = 0o777,
            **kwargs: object,
        ) -> int:
            op = scheduler.current_op()
            if (
                op is not None
                and Path(path) == guard_path
                and (flags & os.O_EXCL)
                and op not in guarded
            ):
                guarded.add(op)
                scheduler.hold(f"{op}:before_guard")
            return real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]

        def hooked_unlink(self: Path, missing_ok: bool = False) -> None:
            real_unlink(self, missing_ok=missing_ok)
            if scheduler.is_tracked() and self in (lock_path, guard_path):
                scheduler.unblock()

        def hooked_sleep(seconds: float) -> None:
            op = scheduler.current_op()
            if op is not None:
                scheduler.yield_blocked(f"{op}:wait_lock")
                return
            real_sleep(seconds)

        patch = pytest.MonkeyPatch()
        patch.setattr(os, "lstat", hooked_lstat)
        patch.setattr(os, "open", hooked_open)
        patch.setattr(Path, "unlink", hooked_unlink)
        patch.setattr(time, "sleep", hooked_sleep)

        active = 0
        max_active = 0
        completed = 0

        def acquire_and_hold(op: str) -> None:
            nonlocal active, max_active, completed
            with shared_file_lock_at(target, timeout=5.0) as confirm_held:
                active += 1
                max_active = max(max_active, active)
                scheduler.hold(f"{op}:in_cs")
                confirm_held()
                active -= 1
                completed += 1

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            assert completed == 2
            assert max_active == 1
            assert not lock_path.exists()
            assert not guard_path.exists()

        return ScenarioSpec(
            operations={
                "a": lambda: acquire_and_hold("a"),
                "b": lambda: acquire_and_hold("b"),
            },
            check=check,
            cleanup=patch.undo,
        )

    explored = explore_schedules(scenario, max_schedules=200)
    assert explored >= 12


def test_2294_timed_out_maker_during_reclaim_never_strands_live_lock_for_peer_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When a reclaimer holds .reclaim (both after unlinking a stale lock and
    while a stalled maker writes to an aged empty lock) and a racing maker
    times out, no live-looking record is stranded: once .reclaim clears, a
    different OS process acquires the lock while this process is still alive."""
    import subprocess
    import threading

    def acquire_in_peer_process(*targets: Path) -> None:
        code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from wgsextract_cli.core.file_lock import shared_file_lock_at\n"
            "for arg in sys.argv[1:]:\n"
            "    with shared_file_lock_at(Path(arg), timeout=1.0) as confirm:\n"
            "        confirm()\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code, *(str(t) for t in targets)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr

    # Case A: reclaimer unlinks stale lock and pauses before releasing .reclaim
    # -> maker times out -> reclaimer releases .reclaim -> different process acquires.
    dir_a = tmp_path / "case-a"
    dir_a.mkdir()
    target_a = dir_a / "config.toml"
    lock_a = target_a.with_name(f".{target_a.name}.lock")
    guard_a = lock_a.with_name(f"{lock_a.name}.reclaim")
    lock_a.write_text(
        json.dumps(
            file_lock._with_process_identity(
                {"pid": _NO_SUCH_PID, "host": socket.gethostname(), "token": "stale"}
            )
        ),
        encoding="utf-8",
    )

    unlinked_stale = threading.Event()
    release_reclaimer = threading.Event()
    reclaimer_tid: list[int] = []
    real_unlink = Path.unlink

    def pause_after_stale_unlink(self: Path, missing_ok: bool = False) -> None:
        real_unlink(self, missing_ok=missing_ok)
        if (
            reclaimer_tid
            and threading.get_ident() == reclaimer_tid[0]
            and self == lock_a
            and not unlinked_stale.is_set()
        ):
            unlinked_stale.set()
            assert release_reclaimer.wait(5)

    reclaimer_errors: list[BaseException] = []

    def run_reclaimer_a() -> None:
        reclaimer_tid.append(threading.get_ident())
        try:
            with shared_file_lock_at(target_a, timeout=5.0) as confirm:
                confirm()
        except BaseException as exc:  # noqa: BLE001 - asserted below
            reclaimer_errors.append(exc)

    monkeypatch.setattr(Path, "unlink", pause_after_stale_unlink)
    thread_a = threading.Thread(target=run_reclaimer_a)
    try:
        thread_a.start()
        assert unlinked_stale.wait(5)
        assert guard_a.exists()
        assert not lock_a.exists()

        # Maker attempts acquisition while .reclaim is held and times out immediately.
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target_a, timeout=0):
                pytest.fail("acquired lock while .reclaim guard was held")
        # Maker must not have stranded a live-looking lock file.
        assert not lock_a.exists()

        release_reclaimer.set()
        thread_a.join(5)
        assert not thread_a.is_alive()
        assert not reclaimer_errors
    finally:
        release_reclaimer.set()
        if thread_a.is_alive():
            thread_a.join(5)
        monkeypatch.undo()

    assert not lock_a.exists()
    assert not guard_a.exists()

    # Case B: maker creates empty lock and writes record just as .reclaim
    # appears, then times out -> open inode is invalidated so a different
    # process reclaims it immediately even though maker's PID is still alive.
    dir_b = tmp_path / "case-b"
    dir_b.mkdir()
    target_b = dir_b / "config.toml"
    lock_b = target_b.with_name(f".{target_b.name}.lock")
    guard_b = lock_b.with_name(f"{lock_b.name}.reclaim")

    real_write = os.write
    injected_guard = False

    def inject_guard_during_write(fd: int, data: bytes) -> int:
        nonlocal injected_guard
        written = real_write(fd, data)
        if not injected_guard and lock_b.exists():
            injected_guard = True
            guard_b.write_text(
                json.dumps(
                    file_lock._with_process_identity(
                        {
                            "pid": os.getppid(),
                            "host": socket.gethostname(),
                            "token": "active-reclaimer",
                        }
                    )
                ),
                encoding="utf-8",
            )
        return written

    monkeypatch.setattr(os, "write", inject_guard_during_write)
    try:
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target_b, timeout=0):
                pytest.fail("acquired lock after .reclaim appeared during write")
    finally:
        monkeypatch.undo()

    assert injected_guard
    # Reclaimer finishes and releases .reclaim without having unlinked lock_b.
    guard_b.unlink()

    # Case C: .reclaim appears strictly between lock.create() and os.write() ->
    # maker invalidates the fresh empty inode before closing fd so a peer
    # process acquires immediately instead of waiting 10s for unwritten expiry.
    dir_c = tmp_path / "case-c"
    dir_c.mkdir()
    target_c = dir_c / "config.toml"
    lock_c = target_c.with_name(f".{target_c.name}.lock")
    guard_c = lock_c.with_name(f"{lock_c.name}.reclaim")

    real_open = os.open
    injected_after_create = False

    def inject_guard_after_create(
        path: os.PathLike[str] | str, flags: int, mode: int = 0o777, **kwargs: object
    ) -> int:
        nonlocal injected_after_create
        fd = real_open(path, flags, mode, **kwargs)  # type: ignore[arg-type]
        if not injected_after_create and Path(path) == lock_c and (flags & os.O_EXCL):
            injected_after_create = True
            guard_c.write_text(
                json.dumps(
                    file_lock._with_process_identity(
                        {
                            "pid": os.getppid(),
                            "host": socket.gethostname(),
                            "token": "active-reclaimer-c",
                        }
                    )
                ),
                encoding="utf-8",
            )
        return fd

    monkeypatch.setattr(os, "open", inject_guard_after_create)
    try:
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target_c, timeout=0):
                pytest.fail("acquired lock when .reclaim appeared after create")
    finally:
        monkeypatch.undo()

    assert injected_after_create
    guard_c.unlink()

    # Case D: platforms where os.utime is not in os.supports_fd (e.g. Windows,
    # where os.utime(fd, ...) raises TypeError) take the fallback dead-timestamp
    # record branch without calling os.utime(fd, ...).
    dir_d = tmp_path / "case-d"
    dir_d.mkdir()
    target_d = dir_d / "config.toml"
    lock_d = target_d.with_name(f".{target_d.name}.lock")
    guard_d = lock_d.with_name(f"{lock_d.name}.reclaim")

    real_utime = os.utime
    injected_d = False

    def inject_guard_d(fd: int, data: bytes) -> int:
        nonlocal injected_d
        written = real_write(fd, data)
        if not injected_d and lock_d.exists():
            injected_d = True
            guard_d.write_text(
                json.dumps(
                    file_lock._with_process_identity(
                        {
                            "pid": os.getppid(),
                            "host": socket.gethostname(),
                            "token": "active-reclaimer-d",
                        }
                    )
                ),
                encoding="utf-8",
            )
        return written

    def forbid_fd_utime(path: object, *args: object, **kwargs: object) -> None:
        if isinstance(path, int):
            raise AssertionError("must not call os.utime(fd) when unsupported")
        real_utime(path, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "supports_fd", frozenset())
    monkeypatch.setattr(os, "utime", forbid_fd_utime)
    monkeypatch.setattr(os, "write", inject_guard_d)
    try:
        with pytest.raises(WGSExtractError, match="Timed out waiting"):
            with shared_file_lock_at(target_d, timeout=0):
                pytest.fail("acquired lock during fallback discard")
    finally:
        monkeypatch.undo()

    assert injected_d
    fallback_record = json.loads(lock_d.read_text(encoding="utf-8"))
    assert fallback_record["pid"] == os.getpid()
    assert fallback_record["created"] == 0
    assert fallback_record["proc_start_ticks"] == 0
    assert fallback_record["win_proc_creation_time"] == "0"
    guard_d.unlink()

    # A different OS process must acquire all four targets immediately while
    # this process's PID is still alive (no live-looking or unaged empty lock
    # was stranded in any branch).
    acquire_in_peer_process(target_a, target_b, target_c, target_d)
    for lock_file, guard_file in (
        (lock_a, guard_a),
        (lock_b, guard_b),
        (lock_c, guard_c),
        (lock_d, guard_d),
    ):
        assert not lock_file.exists()
        assert not guard_file.exists()


def test_2294_stale_builder_heartbeat_never_refreshes_replacement_lock(
    tmp_path: Path,
) -> None:
    """Exhaustively interleave builder exit, heartbeat wakeup, and lock
    replacement by a peer: across every schedule, a replaced lock keeps both
    its record and its backdated mtime untouched."""
    import threading

    from tests.interleaving_harness import (
        Outcome,
        ScenarioSpec,
        Scheduler,
        explore_schedules,
    )

    run_index = 0
    replacement = json.dumps(
        file_lock._with_process_identity(
            {
                "pid": os.getpid(),
                "created": 12345.0,
                "host": "replacement-peer",
            }
        )
    )

    def scenario(scheduler: Scheduler) -> ScenarioSpec:
        nonlocal run_index
        run_index += 1
        run_dir = tmp_path / f"hb-{run_index}"
        run_dir.mkdir()
        lock = run_dir / "shared.index.lock"
        old_mtime = time.time() - 3600

        real_wait = threading.Event.wait
        real_start = threading.Thread.start
        real_run = threading.Thread.run
        hb_threads: list[threading.Thread] = []
        hb_woke = False
        peer_replaced = False

        def hooked_start(self: threading.Thread) -> None:
            if self.name == "builder-lock-heartbeat" and scheduler.is_tracked():
                hb_threads.append(self)
                scheduler.spawn_expected()
            real_start(self)

        def hooked_run(self: threading.Thread) -> None:
            if self.name == "builder-lock-heartbeat" and self in hb_threads:
                with scheduler.worker("hb", pre_accounted=True):
                    real_run(self)
                return
            real_run(self)

        def hooked_wait(self: threading.Event, timeout: float | None = None) -> bool:
            nonlocal hb_woke
            current = threading.current_thread()
            if current in hb_threads and not hb_woke:
                hb_woke = True
                scheduler.hold("hb:before_refresh")
                # Return False so _heartbeat enters _reclaim_guard and must
                # rely on its ownership check under the guard.
                return False
            if current in hb_threads:
                # Second wait after one refresh: exit cleanly once builder stops.
                return True
            return real_wait(self, timeout)

        patch = pytest.MonkeyPatch()
        patch.setattr(threading.Thread, "start", hooked_start)
        patch.setattr(threading.Thread, "run", hooked_run)
        patch.setattr(threading.Event, "wait", hooked_wait)

        def cleanup() -> None:
            patch.undo()
            for hb in hb_threads:
                if hb.is_alive():
                    hb.join(timeout=5)

        def run_builder() -> None:
            with build_lock(str(lock), timeout=5):
                scheduler.hold("builder:in_cs")

        def run_peer() -> None:
            nonlocal peer_replaced
            if lock.exists():
                lock.write_text(replacement, encoding="utf-8")
                os.utime(lock, (old_mtime, old_mtime))
                peer_replaced = True

        def check(outcomes: dict[str, Outcome], _trace: list[str]) -> None:
            for hb in hb_threads:
                hb.join(timeout=5)
                assert not hb.is_alive()
            for name, out in outcomes.items():
                assert out.status == "returned", f"{name} raised {out.error!r}"
            if peer_replaced:
                assert lock.read_text(encoding="utf-8") == replacement
                assert abs(lock.stat().st_mtime - old_mtime) < 1.0
            else:
                assert not lock.exists()

        return ScenarioSpec(
            operations={"builder": run_builder, "peer": run_peer},
            check=check,
            cleanup=cleanup,
        )

    explored = explore_schedules(scenario, max_schedules=100)
    assert explored >= 6
