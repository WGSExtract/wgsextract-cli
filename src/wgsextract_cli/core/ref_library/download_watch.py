"""Watch a local download whose timestamps can miss a rewrite."""

import ctypes
import os
import select
import sys
from collections.abc import Callable
from contextlib import ExitStack, closing
from pathlib import Path

from wgsextract_cli.core import storage_placement


def watch_writes(path: Path, resources: ExitStack) -> Callable[[], bool] | None:
    """Return a dirty check. Any event, including queue overflow, means rehash."""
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
