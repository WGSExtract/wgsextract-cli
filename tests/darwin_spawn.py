"""Start test children on macOS without copying the test process.

CPython forks for every ``Popen`` there, and forking a pytest worker that has
grown to several hundred megabytes takes longer than most htslib calls run. Linux
uses ``vfork`` and Windows has no fork. ``posix_spawn`` gives the child the same
files, session, folder, environment and signals; any option or error it does not
cover goes to CPython's own ``fork_exec``, which also reports the failure.
"""

from __future__ import annotations

import ctypes
import errno
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from typing import Any

# <spawn.h>
_SETPGROUP = 0x0002
_SETSIGDEF = 0x0004
_SETSID = 0x0400
_CLOEXEC_DEFAULT = 0x4000


def _spawner(fork_exec: Callable[..., int]) -> Callable[..., int]:
    libc = ctypes.CDLL(None)
    libc._NSGetEnviron.restype = ctypes.POINTER(ctypes.c_void_p)
    default_signals = ctypes.c_uint32(
        1 << (signal.SIGPIPE - 1) | 1 << (signal.SIGXFSZ - 1)
    )

    def check(code: int) -> None:
        if code:
            raise OSError(code, os.strerror(code))

    def spawn(
        args: Sequence[Any],
        executables: Sequence[bytes],
        keep: Sequence[int],
        cwd: Any,
        env: Sequence[bytes] | None,
        stdio: tuple[int, int, int],
        restore_signals: bool,
        new_session: bool,
        process_group: int,
    ) -> int | None:
        argv = (ctypes.c_char_p * (len(args) + 1))(*map(os.fsencode, args), None)
        envp: Any = libc._NSGetEnviron().contents
        if env is not None:
            envp = (ctypes.c_char_p * (len(env) + 1))(*env, None)
        flags = _CLOEXEC_DEFAULT
        flags |= _SETSID if new_session else 0
        flags |= _SETSIGDEF if restore_signals else 0
        flags |= _SETPGROUP if process_group >= 0 else 0
        attributes, actions = ctypes.c_void_p(), ctypes.c_void_p()
        attr, files = ctypes.byref(attributes), ctypes.byref(actions)
        check(libc.posix_spawnattr_init(attr))
        try:
            check(libc.posix_spawn_file_actions_init(files))
            try:
                check(libc.posix_spawnattr_setflags(attr, ctypes.c_short(flags)))
                check(
                    libc.posix_spawnattr_setsigdefault(
                        attr, ctypes.byref(default_signals)
                    )
                )
                if process_group >= 0:
                    check(libc.posix_spawnattr_setpgroup(attr, process_group))
                for target, source in enumerate(stdio):
                    if source == -1:
                        check(
                            libc.posix_spawn_file_actions_addinherit_np(files, target)
                        )
                    else:
                        check(
                            libc.posix_spawn_file_actions_adddup2(files, source, target)
                        )
                for fd in keep:
                    check(libc.posix_spawn_file_actions_addinherit_np(files, fd))
                if cwd is not None:
                    check(
                        libc.posix_spawn_file_actions_addchdir_np(
                            files, os.fsencode(cwd)
                        )
                    )
                pid = ctypes.c_int()
                for executable in executables:
                    code = libc.posix_spawn(
                        ctypes.byref(pid), executable, files, attr, argv, envp
                    )
                    if code == 0:
                        return pid.value
                    if code not in (errno.ENOENT, errno.ENOTDIR):
                        break
                return None
            finally:
                libc.posix_spawn_file_actions_destroy(files)
        finally:
            libc.posix_spawnattr_destroy(attr)

    def spawn_or_fork(*call: Any) -> int:
        (
            args, executables, close_fds, keep, cwd, env,
            stdin, _, _, stdout, _, stderr, _, error_pipe,
            restore_signals, new_session, process_group,
            gid, gids, uid, umask, preexec_fn, _,
        ) = call  # fmt: skip
        stdio = (stdin, stdout, stderr)
        if (
            close_fds
            and all(fd == -1 or fd > 2 for fd in stdio)
            and gid is gids is uid is preexec_fn is None
            and umask < 0
            and (cwd is None or all(map(os.path.isabs, executables)))
        ):
            try:
                pid = spawn(
                    args,
                    executables,
                    # Only a failed exec writes to the error pipe.
                    [fd for fd in keep if fd != error_pipe],
                    cwd,
                    env,
                    stdio,
                    restore_signals,
                    new_session,
                    process_group,
                )
            except OSError:
                pid = None
            if pid is not None:
                return pid
        return fork_exec(*call)

    return spawn_or_fork


def install() -> None:
    """Use ``posix_spawn`` for the children of this macOS test process.

    ``fork_exec`` is private to CPython, so each Python version needs a check of its
    arguments; the suite still passes, only slower, on one not listed here.
    """
    if sys.platform == "darwin" and sys.version_info[:2] == (3, 13):
        fork_exec = subprocess._fork_exec  # type: ignore[attr-defined]
        if fork_exec.__module__ == "_posixsubprocess":
            subprocess._fork_exec = _spawner(fork_exec)  # type: ignore[attr-defined]
