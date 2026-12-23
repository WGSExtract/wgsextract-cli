"""Watch a local download whose timestamps can miss a rewrite."""

import ctypes
import os
import select
import signal
import sys
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path

from wgsextract_cli.core import storage_placement

# Vnode notifications miss writes through an existing shared mapping. macOS
# has no equivalent of the Linux read-lease probe to rule out a live writer.
_ALLOW_MACOS_VNODE_ONLY_REUSE = False


def can_reuse_watched(path: str) -> bool:
    """Probe for writable handles (including mappings), then let the caller
    poll the watch for writes or writer closes since hashing began."""
    if sys.platform != "linux":
        return sys.platform == "darwin" and _ALLOW_MACOS_VNODE_ONLY_REUSE
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        try:
            # A racing lease break must not deliver the default fatal SIGIO.
            fcntl.fcntl(fd, fcntl.F_SETSIG, signal.SIGURG)
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
            fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_UNLCK)
        finally:
            os.close(fd)
    except (AttributeError, OSError):
        return False
    return True


def watch_writes(path: Path, resources: ExitStack) -> Callable[[], bool] | None:
    """Return a dirty check. Any event, including queue overflow, means rehash."""
    if sys.platform == "darwin" and not _ALLOW_MACOS_VNODE_ONLY_REUSE:
        return None
    if not storage_placement.local_write_notifications(path):
        return None
    try:
        if sys.platform == "darwin":
            fd = os.open(path, os.O_EVTONLY)
            resources.callback(os.close, fd)
            queue = resources.enter_context(closing(select.kqueue()))
            event = select.kevent(
                fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=(
                    select.KQ_NOTE_WRITE
                    | select.KQ_NOTE_DELETE
                    | select.KQ_NOTE_RENAME
                    | select.KQ_NOTE_ATTRIB
                    | select.KQ_NOTE_REVOKE
                ),
            )
            queue.control([event], 0, 0)
            return lambda: bool(queue.control(None, 1, 0))
        if sys.platform == "linux":
            libc = ctypes.CDLL(None)
            fd = libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
            if fd < 0:
                return None
            resources.callback(os.close, fd)
            # IN_MODIFY | IN_ATTRIB | IN_CLOSE_WRITE | IN_DELETE_SELF | IN_MOVE_SELF
            if libc.inotify_add_watch(fd, os.fsencode(path), 0xC0E) < 0:
                return None
            poll = select.poll()
            poll.register(fd, select.POLLIN)
            return lambda: bool(poll.poll(0))
    except (AttributeError, OSError):
        return None
    return None
