"""Watch a local download whose timestamps can miss a rewrite."""

import ctypes
import os
import select
import signal
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from wgsextract_cli.core import storage_placement


@contextmanager
def _watch_target(path: Path | str, device: int, inode: int) -> Iterator[int]:
    if sys.platform != "linux":
        raise OSError("Download write watches require Linux")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or (info.st_dev, info.st_ino) != (
            device,
            inode,
        ):
            raise OSError("Download identity changed")
        yield fd
    finally:
        os.close(fd)


def can_reuse_watched(path: str, device: int, inode: int) -> bool:
    """Probe for writable handles (including mappings), then let the caller
    poll the watch for writes or writer closes since hashing began."""
    if sys.platform != "linux":
        # macOS vnode notifications alone miss writes through live mappings.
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
    """Return a dirty check. Any event, including queue overflow, means rehash."""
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
