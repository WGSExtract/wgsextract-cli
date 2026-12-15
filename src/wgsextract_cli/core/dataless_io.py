"""Keep offline library operations on macOS from materializing cloud files."""

import ctypes
import os
from collections.abc import Iterator
from contextlib import contextmanager

from wgsextract_cli.core.errors import UsageError
from wgsextract_cli.core.paths import PathInput, online_only_message

# Use the host kernel: command tests can spoof sys.platform even before import.
IS_DARWIN = hasattr(os, "uname") and os.uname().sysname == "Darwin"

# Darwin <sys/resource.h>.
_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES = 3
_IOPOL_SCOPE_THREAD = 1
_IOPOL_MATERIALIZE_DATALESS_FILES_OFF = 1
_IOPOL_MATERIALIZE_DATALESS_FILES_ON = 2


class OnlineOnlyError(UsageError):
    def __init__(
        self, path: PathInput, *other_paths: PathInput, approval_flag: str | None = None
    ) -> None:
        paths = (path, *other_paths)
        message = " ".join(map(online_only_message, paths))
        if approval_flag:
            names = "\n".join(f"  {item}" for item in paths)
            message += (
                f" To approve a download for this run, use {approval_flag} PATH "
                f"for each online-only file you allow:\n{names}"
            )
        super().__init__(message)


@contextmanager
def without_dataless_materialization() -> Iterator[None]:
    """Prevent Darwin from materializing cloud files on this thread (EDEADLK)."""
    with _dataless_materialization(_IOPOL_MATERIALIZE_DATALESS_FILES_OFF):
        yield


@contextmanager
def with_dataless_materialization() -> Iterator[None]:
    """Allow an approved read even inside a scope that prevents materialization."""
    with _dataless_materialization(_IOPOL_MATERIALIZE_DATALESS_FILES_ON):
        yield


@contextmanager
def _dataless_materialization(policy: int) -> Iterator[None]:
    """Set only the calling thread's policy and restore it even on failure."""
    if not IS_DARWIN:
        yield
        return
    libc = ctypes.CDLL(None, use_errno=True)
    get_policy = libc.getiopolicy_np
    set_policy = libc.setiopolicy_np
    get_policy.argtypes = [ctypes.c_int, ctypes.c_int]
    get_policy.restype = ctypes.c_int
    set_policy.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_int]
    set_policy.restype = ctypes.c_int
    args = (_IOPOL_TYPE_VFS_MATERIALIZE_DATALESS_FILES, _IOPOL_SCOPE_THREAD)
    previous = get_policy(*args)
    if previous == -1:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))
    if previous == policy:
        yield
        return

    def change(policy: int) -> None:
        if set_policy(*args, policy) == -1:
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error))

    change(policy)
    try:
        yield
    finally:
        change(previous)
