"""Cooperating builders serialize publication with an exclusive lock file."""

from __future__ import annotations

import contextlib
import errno
import functools
import json
import logging
import os
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.execution_context import context_thread

_REMOTE_STALE_SECONDS = 7 * 24 * 60 * 60
_HEARTBEAT_INTERVAL = 60
_RELEASE_TIMEOUT = 30


class LockTimeoutError(WGSExtractError):
    """Another holder kept the guard locked until the deadline."""


# Chosen at import, so tests that patch sys.platform still lock natively.
if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextlib.contextmanager
def try_local_lock(path: str | Path, *, dir_fd: int | None = None) -> Iterator[bool]:
    """Try a local kernel lock; the caller must serialize inode creation/removal.

    ``dir_fd`` opens ``path`` relative to that held directory.
    """
    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, dir_fd=dir_fd)
    try:
        try:
            _try_lock(fd)
        except OSError as error:
            if error.errno not in {errno.EAGAIN, errno.EACCES}:
                raise
            yield False
        else:
            try:
                yield True
            finally:
                _unlock(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _reclaim_guard(
    path: Path,
    deadline: float,
    checkpoint: Callable[[], None] | None = None,
) -> Iterator[None]:
    # Keep this inode: deleting it would let concurrent reclaimers lock different files.
    guard = Path(f"{path}.guard")
    try:
        try:
            # The kernel applies the current umask; never replace the inode.
            fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o666)
        except FileExistsError:
            # O_CREAT can deny another user's file in a sticky shared directory.
            fd = os.open(guard, os.O_RDWR)
    except PermissionError as error:
        raise WGSExtractError(
            f"Cannot open lock guard {guard}: {error.strerror or error} "
            f"(errno {error.errno}). Ask the file "
            "owner or administrator to grant read/write access to this file "
            "and access to its parent directory for users sharing the library. "
            "Do not delete the guard while any run may be using the library."
        ) from error
    try:
        while True:
            if checkpoint is not None:
                checkpoint()
            try:
                _try_lock(fd)
                break
            except OSError as error:
                if error.errno not in {errno.EAGAIN, errno.EACCES}:
                    raise
                if time.monotonic() >= deadline:
                    raise LockTimeoutError(
                        f"Timed out waiting for lock: {path}.guard"
                    ) from None
                time.sleep(min(0.05, max(0, deadline - time.monotonic())))
        try:
            if checkpoint is not None:
                checkpoint()
            yield
        finally:
            _unlock(fd)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _try_publication_guard(guard: Path) -> Iterator[bool]:
    if sys.platform == "win32":
        import _winapi

        # OPEN_ALWAYS, no sharing, DELETE_ON_CLOSE | OPEN_REPARSE_POINT.
        # Only the owner gets a handle. Even a crashed owner releases it;
        # waiters retry by name through the delete-pending interval.
        try:
            handle = _winapi.CreateFile(str(guard), 0xC0000000, 0, 0, 4, 0x04200000, 0)
        except OSError as error:
            if error.winerror not in {5, 32}:  # Access denied or sharing violation.
                raise
            yield False
        else:
            try:
                yield True
            finally:
                _winapi.CloseHandle(handle)
        return

    fd = os.open(guard, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o666)
    try:
        try:
            _try_lock(fd)
        except OSError as error:
            if error.errno not in {errno.EAGAIN, errno.EACCES}:
                raise
            yield False
            return
        # An earlier holder may have unlinked our inode after open. Only
        # enter on the current name, and retire it before dropping the lock.
        try:
            current = guard.lstat()
        except FileNotFoundError:
            yield False
            return
        if not os.path.samestat(os.fstat(fd), current):
            yield False
            return
        try:
            yield True
        finally:
            with contextlib.suppress(FileNotFoundError):
                if os.path.samestat(current, guard.lstat()):
                    guard.unlink()
    finally:
        os.close(fd)


@contextlib.contextmanager
def exclusive_lock(
    path: Path,
    timeout: float = 30,
    *,
    checkpoint: Callable[[], None] | None = None,
    transient: bool = False,
) -> Iterator[None]:
    """Hold an advisory lock on ``<path>.guard`` (kept unless transient) for a short
    read-modify-write; waits up to ``timeout`` seconds for another holder.
    ``checkpoint``, when supplied, may raise to cancel acquisition or waiting."""
    deadline = time.monotonic() + timeout
    if not transient:
        with _reclaim_guard(path, deadline, checkpoint):
            yield
        return

    guard = Path(f"{path}.guard")
    while True:
        if checkpoint is not None:
            checkpoint()
        with _try_publication_guard(guard) as acquired:
            if acquired:
                if checkpoint is not None:
                    checkpoint()
                yield
                return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise LockTimeoutError(f"Timed out waiting for lock: {guard}")
        time.sleep(min(0.05, remaining))


# Where Linux keeps the ID it gives this installation; containers may lack both.
MACHINE_ID_FILES = ("/etc/machine-id", "/var/lib/dbus/machine-id")


def _machine_id() -> str | None:
    for source in MACHINE_ID_FILES:
        try:
            text = Path(source).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if text.strip():
            return text.strip()
    return None


@functools.cache
def _process_identity() -> tuple[str | None, str] | None:
    """Which machine and process table this process's ID is in: on Linux,
    the machine ID, or None where the machine has none, and this boot and PID
    namespace; None where the boot or namespace can't be told. Machines, or
    containers, that share this computer's name and a library number their
    processes apart, so a lock record carries these and a process ID from
    another table is never checked here.
    gui/app/web/src/server/settings-lock.ts reads the same values."""
    if sys.platform != "linux":
        return None
    try:
        boot_id = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8")
        namespace = os.readlink("/proc/self/ns/pid")
    except OSError:
        return None
    if not boot_id.strip():
        return None
    return _machine_id(), f"{boot_id.strip()}/{namespace}"


def _process_start_ticks(pid: int) -> int | None:
    """Kernel clock-tick start time of ``pid`` on Linux (``/proc/<pid>/stat`` field 22).

    Returns ``None`` off Linux or when unreadable/unparseable (including
    ``hidepid=2`` where ``/proc/<pid>/stat`` yields ``ENOENT`` for another
    user's live process). Never treat ``None`` as proof that ``pid`` exited.
    """
    if sys.platform != "linux":
        return None
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen == -1:
        return None
    fields = raw[rparen + 1 :].split()
    if len(fields) <= 19:
        return None
    try:
        return int(fields[19])
    except ValueError:
        return None


def _pid_is_absent_posix(pid: int) -> bool:
    """Whether ``os.kill(pid, 0)`` proves ``pid`` does not exist (``ESRCH``).

    ``PermissionError`` (``EPERM``) proves a live process owned by another user
    exists, so it returns ``False`` to preserve the lock.
    """
    if type(pid) is not int or pid <= 0:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def _windows_process_creation_time(pid: int) -> str | None:
    """Exact 64-bit Windows ``FILETIME`` creation timestamp of ``pid`` as a decimal string.

    Shared with ``gui/app/web/src/server/settings-lock.ts`` so both CLI and
    desktop writers can detect Windows PID reuse with full 100ns precision.
    Returns ``None`` off Windows or when the process cannot be queried.
    """
    if sys.platform != "win32" or pid <= 0:
        return None
    import ctypes
    from ctypes import wintypes

    loader = getattr(ctypes, "WinDLL", None)
    if loader is None:
        return None

    class _FileTime(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    kernel32 = loader("kernel32", use_last_error=True)
    get_current_process = kernel32.GetCurrentProcess
    get_current_process.argtypes = ()
    get_current_process.restype = wintypes.HANDLE
    open_process = kernel32.OpenProcess
    open_process.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    open_process.restype = wintypes.HANDLE
    get_process_times = kernel32.GetProcessTimes
    get_process_times.argtypes = (
        wintypes.HANDLE,
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
        ctypes.POINTER(_FileTime),
    )
    get_process_times.restype = wintypes.BOOL
    close_handle = kernel32.CloseHandle
    close_handle.argtypes = (wintypes.HANDLE,)
    close_handle.restype = wintypes.BOOL

    process_query_limited_information = 0x1000
    is_self = pid == os.getpid()
    handle = (
        get_current_process()
        if is_self
        else open_process(process_query_limited_information, False, pid)
    )
    if not handle:
        return None
    try:
        created, exited, kernel, user = (
            _FileTime(),
            _FileTime(),
            _FileTime(),
            _FileTime(),
        )
        if not get_process_times(
            handle,
            ctypes.byref(created),
            ctypes.byref(exited),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            return None
        filetime = (int(created.dwHighDateTime) << 32) | int(created.dwLowDateTime)
        return str(filetime) if filetime > 0 else None
    finally:
        if not is_self:
            close_handle(handle)


def _process_table_relation(
    owner: dict[str, object],
) -> Literal["same", "previous_boot", "other"]:
    """Classify ``owner``'s process table relative to this process.

    - ``"same"``: same machine and PID namespace (or a legacy record with no
      machine ID / PID namespace).
    - ``"previous_boot"``: same machine ID, but from a boot prior to the
      current one — every process from that boot has provably exited.
    - ``"other"``: another machine, another PID namespace on this boot, or an
      uncheckable identity (e.g. macOS/Windows reading a WSL lock).
    """
    machine_id = owner.get("machine_id")
    namespace = owner.get("pid_namespace")
    if machine_id is None and namespace is None:
        return "same"
    ours = _process_identity()
    if ours is None or machine_id != ours[0] or not isinstance(namespace, str):
        return "other"
    if namespace == ours[1]:
        return "same"
    if machine_id is None:
        return "other"
    boot_id, slash, _ = namespace.partition("/")
    if bool(slash and boot_id) and boot_id != ours[1].partition("/")[0]:
        return "previous_boot"
    return "other"


def _same_process_table(owner: dict[str, object]) -> bool:
    """Whether ``owner``'s process ID can be checked or proven dead here."""
    return _process_table_relation(owner) != "other"


def _with_process_identity(record: dict[str, object]) -> dict[str, object]:
    identity = _process_identity()
    if identity is None:
        return record
    machine_id, namespace = identity
    if machine_id is None:
        return {**record, "pid_namespace": namespace}
    return {**record, "machine_id": machine_id, "pid_namespace": namespace}


def _abandoned(path: Path, timeout: float) -> bool:
    import psutil

    try:
        record = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            raise TypeError("Lock record must be a JSON object")
        relation = _process_table_relation(record)
        if record["host"] != socket.gethostname() or relation == "other":
            return time.time() - path.stat().st_mtime > _REMOTE_STALE_SECONDS
        if relation == "previous_boot":
            return True
        raw_pid = record["pid"]
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
            raise ValueError("Invalid lock owner PID")
        try:
            process = psutil.Process(raw_pid)
            return bool(process.create_time() != record["created"])
        except psutil.NoSuchProcess:
            return True if sys.platform == "win32" else _pid_is_absent_posix(raw_pid)
        except psutil.AccessDenied:
            return False
    except (ValueError, KeyError, TypeError):
        return time.time() - path.stat().st_mtime > timeout


def held(lock: str, timeout: float = 1800) -> bool:
    """Whether a live run holds ``build_lock(lock)``. Call it inside
    ``exclusive_lock(Path(lock))`` so no builder takes the lock meanwhile."""
    path = Path(lock)
    return path.exists() and not _abandoned(path, timeout)


def _heartbeat(path: Path, record: str, stop: threading.Event) -> None:
    while not stop.wait(_HEARTBEAT_INTERVAL):
        try:
            with _reclaim_guard(path, time.monotonic() + _RELEASE_TIMEOUT):
                if (
                    stop.is_set()
                    or not path.exists()
                    or path.read_text(encoding="utf-8") != record
                ):
                    return
                os.utime(path, None)
        except (OSError, WGSExtractError):
            logging.warning("Could not refresh builder lock %s", path, exc_info=True)


# How often a waiting builder checks whether another run released its lock.
BUILD_LOCK_POLL_SECONDS = 5.0


@contextlib.contextmanager
def build_lock(lock: str, timeout: float = 1800) -> Iterator[None]:
    """Reclaim dead local owners without expiring live local builders.

    Remote owners cannot be checked by PID. Their lock expires seven days
    after its last modification (the latest heartbeat, or creation for older
    writers), independent of the acquisition timeout.
    """
    import psutil

    path = Path(lock)
    deadline = time.monotonic() + timeout
    record = json.dumps(
        _with_process_identity(
            {
                "pid": os.getpid(),
                "created": psutil.Process().create_time(),
                "host": socket.gethostname(),
            }
        )
    )
    poll = min(0.05, BUILD_LOCK_POLL_SECONDS)
    next_log = 0.0
    while True:
        acquired = False
        with _reclaim_guard(path, deadline):
            if path.exists():
                if _abandoned(path, timeout):
                    path.unlink(missing_ok=True)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666)
            except FileExistsError:
                pass
            else:
                try:
                    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
                        stream.write(record)
                except BaseException:
                    path.unlink(missing_ok=True)
                    raise
                acquired = True
        if acquired:
            break
        now = time.monotonic()
        if now >= deadline:
            raise WGSExtractError(
                f"Timed out waiting for index builder lock: {path}"
            ) from None
        if now >= next_log:
            logging.info(
                "Waiting for another run to finish building %s...",
                lock.removesuffix(".lock"),
            )
            next_log = now + BUILD_LOCK_POLL_SECONDS
        time.sleep(min(poll, max(0, deadline - now)))
        poll = min(poll * 2, BUILD_LOCK_POLL_SECONDS)
    stop = threading.Event()
    body_failed = False
    try:
        context_thread(
            _heartbeat,
            args=(path, record, stop),
            name="builder-lock-heartbeat",
            daemon=True,
        ).start()
        yield
    except BaseException:
        body_failed = True
        raise
    finally:
        stop.set()
        try:
            with _reclaim_guard(path, time.monotonic() + _RELEASE_TIMEOUT):
                if path.exists() and path.read_text(encoding="utf-8") == record:
                    path.unlink(missing_ok=True)
        except Exception:
            if not body_failed:
                raise
            logging.exception("Could not release builder lock %s", path)


# The desktop app's Node backend shares these locks but has no flock, so they
# are files made with O_EXCL; gui/app/web/src/server/settings-lock.ts mirrors
# this protocol. A holder keeps one for a single read-modify-write.

# A lock is written straight after it is made; still empty after this long, its
# maker stopped in between.
_UNWRITTEN_SECONDS = 10
# The records of the locks this process holds, or is making.
_HELD: set[bytes] = set()


def _shared_lock_record() -> bytes:
    import psutil

    payload: dict[str, object] = {
        "pid": os.getpid(),
        "host": socket.gethostname(),
        "token": uuid.uuid4().hex,
        "created": psutil.Process().create_time(),
    }
    ticks = _process_start_ticks(os.getpid())
    if ticks is not None:
        payload["proc_start_ticks"] = ticks
    win_created = _windows_process_creation_time(os.getpid())
    if win_created is not None:
        payload["win_proc_creation_time"] = win_created
    return json.dumps(_with_process_identity(payload)).encode()


def _owner_exited(record: bytes) -> bool:
    """Whether the process that wrote ``record`` has provably exited, or is
    this one and no longer holds the lock (its removal failed). An owner from
    a prior boot on this machine has provably exited even if its PID was reused.
    Within the same boot and PID namespace, ``proc_start_ticks`` (Linux),
    ``win_proc_creation_time`` (Windows) and ``created`` detect same-boot PID
    reuse. An owner on another computer or machine, in another PID namespace,
    or whose same process is still alive (including a ``hidepid=2`` hidden PID
    that yields ``EPERM``), keeps its lock until it is released. Raises
    ValueError, KeyError or TypeError for a record that is not one."""
    owner = json.loads(record)
    if not isinstance(owner, dict):
        raise TypeError("Lock record must be a JSON object")
    raw_pid = owner["pid"]
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
        raise ValueError("Invalid lock owner PID")
    pid, host = raw_pid, str(owner["host"])
    if host.casefold() != socket.gethostname().casefold():
        return False
    relation = _process_table_relation(owner)
    if relation == "other":
        return False
    if relation == "previous_boot":
        return True
    if pid == os.getpid():
        return record not in _HELD

    if sys.platform != "win32":
        # Independently check PID liveness first: only ESRCH proves absence;
        # EPERM (or success) proves a live process even when procfs hides it.
        if _pid_is_absent_posix(pid):
            return True
        owner_ticks = owner.get("proc_start_ticks")
        if (
            sys.platform == "linux"
            and isinstance(owner_ticks, int)
            and not isinstance(owner_ticks, bool)
        ):
            current_ticks = _process_start_ticks(pid)
            if current_ticks is not None:
                return current_ticks != owner_ticks
            return _pid_is_absent_posix(pid)
        owner_created = owner.get("created")
        if isinstance(owner_created, (int, float)) and not isinstance(
            owner_created, bool
        ):
            import psutil

            try:
                current_created = psutil.Process(pid).create_time()
            except psutil.NoSuchProcess:
                # On Linux hidepid=2, psutil raises NoSuchProcess on /proc ENOENT;
                # confirm via os.kill(pid, 0) so a live hidden PID is never evicted.
                return _pid_is_absent_posix(pid)
            except psutil.AccessDenied:
                return False
            return bool(abs(float(current_created) - float(owner_created)) > 0.05)
        return _pid_is_absent_posix(pid)

    import psutil

    if not psutil.pid_exists(pid):
        return True
    owner_win_created = owner.get("win_proc_creation_time")
    if isinstance(owner_win_created, str) and owner_win_created.isdigit():
        current_win_created = _windows_process_creation_time(pid)
        if current_win_created is not None:
            return current_win_created != owner_win_created
        return not psutil.pid_exists(pid)
    owner_created = owner.get("created")
    if isinstance(owner_created, (int, float)) and not isinstance(owner_created, bool):
        try:
            current_created = psutil.Process(pid).create_time()
        except psutil.NoSuchProcess:
            return True
        except psutil.AccessDenied:
            return False
        return bool(abs(float(current_created) - float(owner_created)) > 0.05)
    return not psutil.pid_exists(pid)


def _windows_busy(error: OSError) -> bool:
    # Windows refuses to create or delete a file another process is deleting
    # or reading.
    return sys.platform == "win32" and isinstance(error, PermissionError)


# Windows has none; there a lock is only ever named by a verified path.
_NOFOLLOW: int = getattr(os, "O_NOFOLLOW", 0)


class _LockFile:
    """A shared lock file named by its path, or, with ``dir_fd``, by its name
    inside that open folder without following links, so a renamed or relinked
    ancestor can't move it. ``path`` names it in messages either way."""

    def __init__(self, path: Path, dir_fd: int | None = None) -> None:
        if dir_fd is not None and not _NOFOLLOW:
            raise OSError(errno.ENOTSUP, "Can't open a lock without following links")
        self.path = path
        self.dir_fd = dir_fd

    def __str__(self) -> str:
        return str(self.path)

    def sibling(self, name: str) -> _LockFile:
        return _LockFile(self.path.with_name(name), self.dir_fd)

    def create(self) -> int:
        """Open a new lock for writing; FileExistsError if there is one."""
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        if self.dir_fd is None:
            return os.open(self.path, flags, 0o666)
        return os.open(self.path.name, flags | _NOFOLLOW, 0o666, dir_fd=self.dir_fd)

    def read(self) -> bytes:
        if self.dir_fd is None:
            return self.path.read_bytes()
        fd = os.open(self.path.name, os.O_RDONLY | _NOFOLLOW, dir_fd=self.dir_fd)
        with os.fdopen(fd, "rb") as stream:
            return stream.read()

    def lstat(self) -> os.stat_result:
        if self.dir_fd is None:
            return os.lstat(self.path)
        return os.stat(self.path.name, dir_fd=self.dir_fd, follow_symlinks=False)

    def exists(self) -> bool:
        try:
            self.lstat()
        except FileNotFoundError:
            return False
        except OSError as error:
            if _windows_busy(error):
                return True
            raise
        return True

    def mtime(self) -> float:
        return self.lstat().st_mtime

    def unlink(self) -> None:
        if self.dir_fd is None:
            self.path.unlink()
        else:
            os.unlink(self.path.name, dir_fd=self.dir_fd)


def _check_reclaim_guard(lock: _LockFile, guard: _LockFile) -> None:
    record = _read_abandoned_record(guard)
    if record is None:
        return
    # The owner can unlink the guard and drop its record from _HELD between
    # our read and the liveness check. Only report the same guard still there.
    try:
        if guard.read() != record:
            return
    except FileNotFoundError:
        return
    raise WGSExtractError(
        f"Abandoned lock reclaim guard {guard} prevents automatic "
        f"recovery of {lock}. If no other WGS Extract command or "
        f"the app is saving this file, delete {guard} and {lock} "
        "and try again."
    )


def _discard_unclaimed_fd(fd: int) -> None:
    """Make an open lock inode immediately reclaimable without touching any path."""
    os.ftruncate(fd, 0)
    if os.utime in os.supports_fd:
        try:
            os.utime(fd, (0, 0))
            return
        except OSError:
            pass
    # Platforms without fd-based utime (e.g. Windows, where os.utime(fd, ...)
    # raises TypeError): overwrite with a same-PID record whose creation
    # timestamps cannot match this live process, so both this process and any
    # peer reclaim it immediately.
    cancelled = json.dumps(
        _with_process_identity(
            {
                "pid": os.getpid(),
                "host": socket.gethostname(),
                "token": uuid.uuid4().hex,
                "created": 0,
                "proc_start_ticks": 0,
                "win_proc_creation_time": "0",
            }
        )
    ).encode()
    os.lseek(fd, 0, os.SEEK_SET)
    offset = 0
    while offset < len(cancelled):
        written = os.write(fd, cancelled if offset == 0 else cancelled[offset:])
        if written <= 0:
            break
        offset += written


def _create_shared_lock(
    lock: _LockFile,
    record: bytes,
    *,
    reclaim_guard: _LockFile | None = None,
) -> bool:
    """Create ``lock`` holding ``record``; False if another holds it. One this
    leaves behind on failing, this process reclaims."""
    _HELD.add(record)
    created = False
    try:
        created = _publish_shared_lock(lock, record, reclaim_guard=reclaim_guard)
    finally:
        if not created:
            _HELD.discard(record)
    return created


def _publish_shared_lock(
    lock: _LockFile,
    record: bytes,
    *,
    reclaim_guard: _LockFile | None = None,
) -> bool:
    if reclaim_guard is not None and reclaim_guard.exists():
        _check_reclaim_guard(lock, reclaim_guard)
        return False
    try:
        fd = lock.create()
    except FileExistsError:
        return False
    try:
        if reclaim_guard is not None and reclaim_guard.exists():
            _discard_unclaimed_fd(fd)
            os.close(fd)
            return False
        offset = 0
        while offset < len(record):
            written = os.write(fd, record if offset == 0 else record[offset:])
            if written <= 0:
                raise OSError(errno.EIO, "Short write on lock file")
            offset += written
        if reclaim_guard is not None and reclaim_guard.exists():
            # A reclaimer acquired the guard while we wrote; it may have read
            # an empty file and be poised to unlink it. Invalidate our open
            # inode directly (never by pathname) so we neither overlap the
            # reclaimer nor strand a live-looking record if this attempt fails.
            _discard_unclaimed_fd(fd)
            os.close(fd)
            return False
    except BaseException:
        # Never unlink by pathname after a failed write: another saver may have
        # reclaimed and replaced an empty lock during a stall. The guarded
        # reclaimer removes an unwritten file safely once it ages out.
        with contextlib.suppress(OSError):
            os.close(fd)
        raise
    os.close(fd)
    # A maker that stalled before writing may have lost its empty lock.
    try:
        return lock.read() == record
    except FileNotFoundError:
        return False
    except OSError as error:
        if not _windows_busy(error):
            raise
        return False


def _remove_shared_lock(lock: _LockFile, record: bytes) -> bool:
    """Delete ``lock`` if it still holds ``record``; False if it is busy."""
    try:
        if lock.read() == record:
            lock.unlink()
    except FileNotFoundError:
        pass
    except OSError as error:
        if not _windows_busy(error):
            raise
        return False
    return True


def _release_shared_lock(lock: _LockFile, record: bytes) -> None:
    try:
        for _ in range(100):
            if _remove_shared_lock(lock, record):
                return
            time.sleep(0.02)
        logging.warning(f"Could not remove lock {lock}; the next save removes it")
    finally:
        _HELD.discard(record)


def _read_abandoned_record(lock: _LockFile) -> bytes | None:
    """Return ``lock``'s bytes if it is provably abandoned, else ``None``."""
    try:
        record = lock.read()
        age = time.time() - lock.mtime()
    except FileNotFoundError:
        return None
    except OSError as error:
        if _windows_busy(error):
            return None
        raise
    try:
        abandoned = _owner_exited(record)
    except (ValueError, KeyError, TypeError):
        abandoned = age > _UNWRITTEN_SECONDS
    return record if abandoned else None


def _remove_if_abandoned(lock: _LockFile) -> None:
    record = _read_abandoned_record(lock)
    if record is not None and _remove_shared_lock(lock, record):
        logging.info(f"Removed abandoned lock {lock}")


def _reclaim_abandoned_shared_lock(lock: _LockFile) -> None:
    # Avoid creating the reclaim guard while the main lock is held by a live saver.
    if _read_abandoned_record(lock) is None:
        return
    # One reclaimer at a time, so none deletes the lock a saver has just made
    # in place of the abandoned one another reclaimer removed. Never unlink
    # another process's reclaim guard: two waiters racing to unlink a stale
    # guard can delete each other's fresh guard and overlap on the main lock.
    guard = lock.sibling(f"{lock.path.name}.reclaim")
    record = _shared_lock_record()
    try:
        if not _create_shared_lock(guard, record):
            _check_reclaim_guard(lock, guard)
            return
    except OSError as error:
        if _windows_busy(error):
            return
        raise
    try:
        _remove_if_abandoned(lock)
    finally:
        _release_shared_lock(guard, record)


@contextlib.contextmanager
def shared_file_lock(
    path: Path,
    timeout: float = 60,
    *,
    follow_symlinks: bool = True,
    busy_with: str | None = None,
) -> Iterator[Path]:
    """Hold ``.<name>.lock`` beside the real file behind ``path`` while one
    read-modify-write of it runs, and yield that real path. Every alias of the
    file takes the same lock, and the desktop app's own saves take it too.
    Use ``follow_symlinks=False`` to lock an entry that may itself be removed."""
    target = path.resolve() if follow_symlinks else path.parent.resolve() / path.name
    target.parent.mkdir(parents=True, exist_ok=True)
    lock = _LockFile(target.with_name(f".{target.name}.lock"))
    with _hold_shared_lock(lock, timeout, busy_with):
        yield target


@contextlib.contextmanager
def shared_file_lock_at(
    path: Path,
    timeout: float = 60,
    *,
    dir_fd: int | None = None,
    busy_with: str | None = None,
) -> Iterator[Callable[[], None]]:
    """Hold ``.<name>.lock`` beside ``path`` in a folder the caller has
    verified, as ``shared_file_lock`` does, without resolving the path or
    creating any folder. With ``dir_fd``, an open descriptor of that folder,
    the lock is made inside it by name without following links; ``path`` then
    only names it in messages.

    Yields a check to call just before publishing: it raises WGSExtractError
    when the lock no longer holds this writer's record, because someone
    deleted it by hand and another save may since have taken it."""
    lock = _LockFile(path.with_name(f".{path.name}.lock"), dir_fd)
    with _hold_shared_lock(lock, timeout, busy_with) as confirm_held:
        yield confirm_held


@contextlib.contextmanager
def _hold_shared_lock(
    lock: _LockFile,
    timeout: float,
    busy_with: str | None,
) -> Iterator[Callable[[], None]]:
    deadline = time.monotonic() + timeout
    reclaim_guard = lock.sibling(f"{lock.path.name}.reclaim")
    busy_since: float | None = None
    while True:
        # A new record each try: one left by a failed try is reclaimable.
        record = _shared_lock_record()
        try:
            if _create_shared_lock(lock, record, reclaim_guard=reclaim_guard):
                break
            busy_since = None
            _reclaim_abandoned_shared_lock(lock)
        except OSError as error:
            # A lock being deleted is busy for moments; a denial that lasts is
            # the folder refusing writes.
            busy_since = busy_since or time.monotonic()
            if not _windows_busy(error) or time.monotonic() - busy_since > 2:
                raise
        if time.monotonic() >= deadline:
            if busy_with is not None:
                # Its owner may be alive, so only a person can clear it.
                host = _lock_owner_host(lock) or "any computer sharing this folder"
                raise WGSExtractError(
                    f"Timed out waiting for {lock}: a WGS Extract run on {host} "
                    f"is {busy_with}. Try again after it finishes. If no other "
                    f"WGS Extract run on {host} is {busy_with}, delete {lock} "
                    "and try again."
                )
            raise WGSExtractError(
                f"Timed out waiting for {lock}: another WGS Extract command or "
                "the app is saving this file. If neither is, delete the lock "
                "and try again."
            )
        time.sleep(0.02)

    def confirm_held() -> None:
        try:
            current = lock.read()
        except FileNotFoundError:
            current = b""
        if current != record:
            raise WGSExtractError(
                f"Lost the lock {lock} before saving: it was deleted while this "
                "run held it, so another run may be saving the same file. "
                "Nothing was saved; try again."
            )

    try:
        yield confirm_held
    finally:
        _release_shared_lock(lock, record)


def _lock_owner_host(lock: _LockFile) -> str | None:
    """The computer named in ``lock``, or None when it can't be read."""
    try:
        host = json.loads(lock.read())["host"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return host if isinstance(host, str) and host else None
