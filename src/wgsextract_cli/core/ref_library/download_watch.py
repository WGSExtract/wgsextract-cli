"""Watch a local download whose timestamps can miss a rewrite."""

import ctypes
import mmap
import os
import select
import signal
import stat
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from wgsextract_cli.core import storage_placement


class WatchTargetChanged(OSError):
    """The path no longer names the file being watched."""


@contextmanager
def _watch_target(path: Path | str, device: int, inode: int) -> Iterator[int]:
    if sys.platform != "linux" and sys.platform != "darwin":
        raise OSError("Download write watches require Linux or macOS")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
            device,
            inode,
        ):
            raise WatchTargetChanged("Download identity changed")
        yield fd
    finally:
        os.close(fd)


def can_reuse_watched(path: str, device: int, inode: int) -> bool:
    """Probe for writable handles (including mappings), then let the caller
    poll the watch for writes or writer closes since hashing began."""
    if sys.platform == "darwin":
        # Leases need an Apple entitlement. The macOS watch checks for mapped
        # writes itself.
        return True
    if sys.platform != "linux":
        return False
    import fcntl

    try:
        with _watch_target(path, device, inode) as fd:
            # A racing lease break must not deliver the default fatal SIGIO.
            fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    except (AttributeError, OSError):
        return False
    return True


def watch_writes(
    path: Path, resources: ExitStack, *, device: int, inode: int
) -> Callable[[], bool] | None:
    """Return a dirty check. Any event, including queue overflow, means rehash.

    The check raises OSError if the watch itself fails, which says nothing about
    the file.
    """
    if sys.platform == "darwin":
        return _watch_macos_writes(path, resources, device, inode)
    if sys.platform != "linux" or not storage_placement.local_write_notifications(path):
        return None
    try:
        with _watch_target(path, device, inode) as target_fd:
            libc = ctypes.CDLL(None)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                return None
            resources.callback(os.close, fd)
            # IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF
            # Bind to the checked inode even if the pathname changes during setup.
            if (
                libc.inotify_add_watch(fd, f"/proc/self/fd/{target_fd}".encode(), 0xC0E)
                < 0
            ):
                return None
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            return lambda: bool(poll.poll(0))
    except (AttributeError, OSError):
        return None


def _flush_mapped_writes(fd: int, size: int) -> None:
    """Make writes through any process's mapping of ``fd`` update its times.

    macOS sends no event for such a write until its page is written back.
    msync writes back every process's dirty pages but skips pages already being
    written; fsync waits for those.
    """
    if sys.platform == "darwin" and size:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.mmap.restype = ctypes.c_void_p
        libc.mmap.argtypes = [
            ctypes.c_void_p,
            ctypes.c_size_t,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int64,
        ]
        libc.msync.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int]
        libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        # Python's mmap.flush() does nothing for a read-only mapping.
        address = libc.mmap(None, size, mmap.PROT_READ, mmap.MAP_SHARED, fd, 0)
        if address == ctypes.c_void_p(-1).value:
            raise OSError(ctypes.get_errno(), "Cannot map download")
        try:
            if libc.msync(address, size, 0x10):  # MS_SYNC
                raise OSError(ctypes.get_errno(), "Cannot sync download")
        finally:
            libc.munmap(address, size)
    os.fsync(fd)


def flush_mapped_writes(path: Path | str, device: int, inode: int) -> os.stat_result:
    """Return macOS file times after writing back dirty pages of this inode."""
    with _watch_target(path, device, inode) as fd:
        _flush_mapped_writes(fd, os.fstat(fd).st_size)
        return os.fstat(fd)


def _times_settled(mtime_ns: int) -> bool:
    """Whether any write from now on must give the file a different time.

    exFAT keeps times in 10 ms steps, or 2 s steps where the driver omits the
    finer field.
    """
    step = 2 * 10**9 if mtime_ns % 10**9 == 0 else 20_000_000
    return time.time_ns() - mtime_ns > step


def _watch_macos_writes(
    path: Path, resources: ExitStack, device: int, inode: int
) -> Callable[[], bool] | None:
    # Darwin 25 is macOS 26, the oldest release this is tested on.
    if sys.platform != "darwin" or int(os.uname().release.split(".")[0]) < 25:
        return None

    def file_state(info: os.stat_result) -> tuple[int, ...]:
        return (
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )

    try:
        # An event-only descriptor lets the user eject the drive.
        watched = os.open(path, os.O_EVTONLY | os.O_NOFOLLOW)
        resources.callback(os.close, watched)
        if storage_placement.macos_local_filesystem(watched) != "exfat":
            return None
        queue = select.kqueue()
        resources.callback(queue.close)
        events = select.kevent(
            watched,
            select.KQ_FILTER_VNODE,
            select.KQ_EV_ADD | select.KQ_EV_CLEAR,
            select.KQ_NOTE_WRITE
            | select.KQ_NOTE_EXTEND
            | select.KQ_NOTE_ATTRIB
            | select.KQ_NOTE_DELETE
            | select.KQ_NOTE_RENAME
            | select.KQ_NOTE_REVOKE,
        )
        queue.control([events], 0)
        before = file_state(flush_mapped_writes(path, device, inode))
        if file_state(os.fstat(watched)) != before or not _times_settled(before[3]):
            return None
        # Hashing has not started, so it reads whatever these events describe.
        queue.control([], 1, 0)
    except OSError:
        return None

    def dirty() -> bool:
        try:
            current = file_state(flush_mapped_writes(path, device, inode))
        except (FileNotFoundError, WatchTargetChanged):
            return True
        # Poll last: an event reveals a write whose time was then restored.
        return (
            current != before
            or file_state(os.fstat(watched)) != before
            or bool(queue.control([], 1, 0))
        )

    return dirty
