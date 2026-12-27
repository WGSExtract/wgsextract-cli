"""Start test children with posix_spawn(2) on macOS.

``subprocess`` forks there, and fork copies the memory map of the whole pytest
worker, which holds hundreds of megabytes. posix_spawn doesn't. Linux needs no
equivalent because ``subprocess`` already uses vfork.

:func:`spawn_exec` stands in for ``subprocess._fork_exec`` and starts the same
child: same arguments, environment, directory, session and signals, and only the
requested descriptors open. It hands anything it can't express, and every
failure to start, to the original, which then also reports the error.
"""

from __future__ import annotations

import ctypes
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Sequence
from functools import cache
from itertools import takewhile
from typing import Any

_SETPGROUP = 0x0002
_SETSIGDEF = 0x0004
_SETSID = 0x0400
_CLOEXEC_DEFAULT = 0x4000
_C_INT_MAX = 2**31 - 1

_ForkExec = Callable[..., int]
_original: _ForkExec | None = None


class _Unsupported(Exception):
    """The original has to start this child."""


@cache
def _libc() -> ctypes.CDLL:
    # CDLL releases the GIL: posix_spawn returns only once the child has
    # executed, which subprocess also waits for with other threads running.
    return ctypes.CDLL(None)


def _environment() -> list[bytes]:
    """The C environment, copied while no other thread can change it."""
    libc = ctypes.PyDLL(None)
    libc._NSGetEnviron.restype = ctypes.POINTER(ctypes.POINTER(ctypes.c_char_p))
    return list(takewhile(lambda entry: entry is not None, libc._NSGetEnviron()[0]))


def _check(code: int) -> None:
    if code:
        raise _Unsupported(os.strerror(code))


def _strings(values: Sequence[bytes]) -> ctypes.Array[ctypes.c_char_p]:
    if any(b"\0" in value for value in values):
        raise _Unsupported("embedded null byte")
    return (ctypes.c_char_p * (len(values) + 1))(*values, None)


def _standard_streams(sources: Sequence[int]) -> list[tuple[int, int]]:
    """(source, target) pairs for descriptors 0-2, safe to apply in order."""
    pairs = []
    for target, requested in enumerate(sources):
        source = target if requested == -1 else requested
        if source < target and sources[source] not in (-1, source):
            raise _Unsupported("an earlier stream replaces this source")
        try:
            closed_on_exec = requested == -1 and not os.get_inheritable(target)
        except OSError as error:
            raise _Unsupported("standard stream is closed") from error
        if closed_on_exec:
            raise _Unsupported("standard stream closes on exec")
        pairs.append((source, target))
    return pairs


def _spawn(
    args: Sequence[Any],
    executables: Sequence[bytes],
    *,
    close_fds: bool,
    pass_fds: Sequence[int],
    cwd: Any,
    env: Sequence[bytes] | None,
    streams: Sequence[int],
    restore_signals: bool,
    new_session: bool,
    process_group: int,
) -> int:
    directory = None if cwd is None else os.fsencode(cwd)
    if directory is not None and b"\0" in directory:
        raise _Unsupported("embedded null byte")
    argv = _strings([os.fsencode(arg) for arg in args])
    pairs = _standard_streams(streams)
    libc = _libc()
    environment = _strings(_environment() if env is None else env)

    # Both types are pointers to storage the library allocates.
    actions = ctypes.c_void_p()
    attributes = ctypes.c_void_p()
    _check(libc.posix_spawn_file_actions_init(ctypes.byref(actions)))
    try:
        _check(libc.posix_spawnattr_init(ctypes.byref(attributes)))
        try:
            flags = 0
            if close_fds:
                flags |= _CLOEXEC_DEFAULT
            if new_session:
                flags |= _SETSID
            if process_group >= 0:
                flags |= _SETPGROUP
                _check(
                    libc.posix_spawnattr_setpgroup(
                        ctypes.byref(attributes), process_group
                    )
                )
            if restore_signals:
                flags |= _SETSIGDEF
                defaults = ctypes.c_uint32(
                    1 << (signal.SIGPIPE - 1) | 1 << (signal.SIGXFSZ - 1)
                )
                _check(
                    libc.posix_spawnattr_setsigdefault(
                        ctypes.byref(attributes), ctypes.byref(defaults)
                    )
                )
            _check(
                libc.posix_spawnattr_setflags(
                    ctypes.byref(attributes), ctypes.c_short(flags)
                )
            )
            for source, target in pairs:
                if source == target:
                    _check(
                        libc.posix_spawn_file_actions_addinherit_np(
                            ctypes.byref(actions), target
                        )
                    )
                else:
                    _check(
                        libc.posix_spawn_file_actions_adddup2(
                            ctypes.byref(actions), source, target
                        )
                    )
            for fd in pass_fds:
                _check(
                    libc.posix_spawn_file_actions_addinherit_np(
                        ctypes.byref(actions), fd
                    )
                )
            if directory is not None:
                _check(
                    libc.posix_spawn_file_actions_addchdir_np(
                        ctypes.byref(actions), directory
                    )
                )
            pid = ctypes.c_int()
            for executable in executables:
                if b"\0" in executable:
                    raise _Unsupported("embedded null byte")
                if not libc.posix_spawn(
                    ctypes.byref(pid),
                    executable,
                    ctypes.byref(actions),
                    ctypes.byref(attributes),
                    argv,
                    environment,
                ):
                    return pid.value
            raise _Unsupported("nothing could be started")
        finally:
            libc.posix_spawnattr_destroy(ctypes.byref(attributes))
    finally:
        libc.posix_spawn_file_actions_destroy(ctypes.byref(actions))


def spawn_exec(*call: Any) -> int:
    """``_posixsubprocess.fork_exec`` for the calls ``subprocess`` makes."""
    assert _original is not None
    (
        args,
        executables,
        close_fds,
        fds_to_keep,
        cwd,
        env,
        p2cread,
        _p2cwrite,
        _c2pread,
        c2pwrite,
        _errread,
        errwrite,
        _errpipe_read,
        errpipe_write,
        restore_signals,
        new_session,
        process_group,
        gid,
        gids,
        uid,
        umask,
        preexec_fn,
        *_,
    ) = call
    if (
        preexec_fn is not None
        or gid is not None
        or gids is not None
        or uid is not None
        or umask >= 0
        # ctypes would silently truncate these; let the original raise its errors.
        or not all(0 <= fd <= _C_INT_MAX for fd in fds_to_keep)
        or not -1 <= process_group <= _C_INT_MAX
    ):
        return _original(*call)
    try:
        return _spawn(
            args,
            executables,
            close_fds=close_fds,
            pass_fds=[fd for fd in fds_to_keep if fd != errpipe_write],
            cwd=cwd,
            env=env,
            streams=(p2cread, c2pwrite, errwrite),
            restore_signals=restore_signals,
            new_session=new_session,
            process_group=process_group,
        )
    except _Unsupported:
        return _original(*call)


def install() -> None:
    global _original
    if sys.platform == "darwin" and _original is None:
        _original = subprocess._fork_exec  # type: ignore[attr-defined]
        subprocess._fork_exec = spawn_exec  # type: ignore[attr-defined]


def uninstall() -> None:
    global _original
    if _original is not None:
        subprocess._fork_exec = _original  # type: ignore[attr-defined]
        _original = None
