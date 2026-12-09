"""Keep offline library operations on macOS from materializing cloud files."""

import ctypes
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager

from wgsextract_cli.core.paths import PathInput, online_only_message
from wgsextract_cli.core.utils import UsageError

# Darwin <sys/resource.h>.
_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
_IOPOL_SCOPE_THREAD = 1
_IOPOL_MATERIALIZE_DATALESS_FILES_OFF = 1


class OnlineOnlyError(UsageError):
    def __init__(self, path: PathInput) -> None:
        super().__init__(online_only_message(path))


@contextmanager
def without_dataless_materialization() -> Iterator[None]:
    """Set policy only for the calling thread and restore it even on failure.

    Darwin may refuse a read with EDEADLK even when opening the file succeeded.
    """
    if sys.platform != "darwin":
        yield
        return
    libc = ctypes.CDLL(None, use_errno=True)
    get_policy = libc.getiopolicy_np
    set_policy = libc.setiopolicy_np
    get_policy.argtypes = [ctypes.c_int, ctypes.c_int]
    set_policy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    args = (_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, _IOPOL_SCOPE_THREAD)
    previous = get_policy(*args)
    if previous == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if previous == _IOPOL_MATERIALIZE_DATALESS_FILES_OFF:
        yield
        return

    def change(policy: int) -> None:
        if set_policy(*args, policy) == -1:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    change(_IOPOL_MATERIALIZE_DATALESS_FILES_OFF)
    try:
        yield
    finally:
        change(previous)
