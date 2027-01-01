"""Leaf atomic file writer shared by configuration modules without pulling in core.atomic_output."""

from __future__ import annotations

import os
import stat
import sys
import uuid
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

from wgsextract_cli.core.paths import PathInput, is_reparse_link


class _Unset:
    pass


_UNSET = _Unset()


def _discard_staged(staged: Path, created: os.stat_result | None) -> None:
    """Best-effort cleanup after checking the staged file's identity.

    Windows checks identity and marks deletion through the same handle.
    POSIX checks identity before a separate unlink, so concurrent replacement
    is not excluded. Neither identity check excludes file-ID reuse.
    """
    if created is None or not created.st_ino:
        raise OSError("file identity unavailable")
    if sys.platform != "win32":
        if not os.path.samestat(created, staged.lstat()):
            raise OSError("file identity changed")
        staged.unlink()
        return

    import _winapi
    import ctypes
    import msvcrt
    from ctypes import wintypes

    access = 0x10080  # DELETE | FILE_READ_ATTRIBUTES
    if not created.st_mode & stat.S_IWRITE:
        access |= 0x100  # FILE_WRITE_ATTRIBUTES for the read-only staged copy
    # Share read/write/delete, OPEN_EXISTING, OPEN_REPARSE_POINT. Check and
    # remove through one handle without following a substituted link.
    handle = _winapi.CreateFile(str(staged), access, 7, 0, 3, 0x00200000, 0)
    try:
        fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    except BaseException:
        _winapi.CloseHandle(handle)
        raise
    try:
        current = os.fstat(fd)
        if not os.path.samestat(created, current) or is_reparse_link(current):
            raise OSError("file identity changed")
        if not current.st_mode & stat.S_IWRITE:
            if current.st_nlink != 1:
                raise OSError("clearing read-only would affect another name")
            os.chmod(fd, stat.S_IWRITE)
        # FileDispositionInfo also works without FileDispositionInfoEx support.
        delete = wintypes.BOOL(True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        if not kernel.SetFileInformationByHandle(
            wintypes.HANDLE(handle), 4, ctypes.byref(delete), ctypes.sizeof(delete)
        ):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        os.close(fd)


def _atomic_write_impl(
    path: PathInput,
    data: bytes,
    *,
    new_mode: int = 0o600,
    before_replace: Callable[[], None] | None = None,
) -> None:
    """Replace ``path`` with ``data`` atomically. An existing file keeps its
    permissions; a new one gets ``new_mode`` (private by default; 0o666 gives
    the umask's ordinary permissions). If ``before_replace`` is supplied, it
    runs after staging and fsync immediately before ``os.replace``."""
    final = Path(path)
    try:
        existing_mode: int | None = stat.S_IMODE(final.stat().st_mode)
    except FileNotFoundError:
        existing_mode = None
    mode = new_mode if existing_mode is None else existing_mode
    suffix = "".join(final.suffixes)
    base = final.name[: -len(suffix)] if suffix else final.name
    staged = final.with_name(f".{base}.{uuid.uuid4().hex}.partial{suffix}")
    fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, mode)
    created = None
    try:
        with os.fdopen(fd, "wb") as stream:
            try:
                stream.write(data)
                stream.flush()
                if existing_mode is not None:
                    if hasattr(os, "fchmod"):
                        os.fchmod(stream.fileno(), existing_mode)
                    else:
                        os.chmod(staged, existing_mode)
                os.fsync(stream.fileno())
            finally:
                # Allocation can change the file ID. A failed lookup must not
                # replace the write error; identity is needed only for cleanup.
                with suppress(OSError):
                    created = os.fstat(fd)
        if before_replace is not None:
            before_replace()
        os.replace(staged, final)
    except BaseException as error:
        try:
            _discard_staged(staged, created)
        except FileNotFoundError:
            pass
        except OSError as cleanup_error:
            error.add_note(f"Could not remove staged file: {cleanup_error}")
        raise


def atomic_write(
    path: PathInput,
    data: bytes,
    *,
    new_mode: int | _Unset = _UNSET,
    before_replace: Callable[[], None] | None | _Unset = _UNSET,
) -> None:
    """Write ``data`` to ``path`` atomically, honoring live ``core.atomic_output`` patches."""
    atomic_mod = sys.modules.get(f"{__package__}.atomic_output")
    patched = (
        getattr(atomic_mod, "atomic_write", None) if atomic_mod is not None else None
    )
    if (
        callable(patched)
        and patched is not _atomic_write_impl
        and patched is not atomic_write
    ):
        extra: dict[str, object] = {}
        if not isinstance(new_mode, _Unset):
            extra["new_mode"] = new_mode
        if not isinstance(before_replace, _Unset):
            extra["before_replace"] = before_replace
        patched(path, data, **extra)
        return
    _atomic_write_impl(
        path,
        data,
        new_mode=0o600 if isinstance(new_mode, _Unset) else new_mode,
        before_replace=(None if isinstance(before_replace, _Unset) else before_replace),
    )
