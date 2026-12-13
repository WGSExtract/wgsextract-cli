"""Open staged files and cache folders without following links.

Downloads keep ``.partial`` files, a mirror keeps its parts and assembled file,
and the server keeps person-photo thumbnails, in folders another local process
may also write to. A link swapped in there, or a hard link to a file elsewhere
on the volume, would redirect a write outside the folders a run may use.

POSIX: a folder is resolved once and checked against :mod:`read_scope`, then
opened from the filesystem root one component at a time with O_NOFOLLOW, so a
component swapped for a symbolic link after the check fails the open instead
of being followed. Files are opened relative to that folder descriptor with
O_NOFOLLOW. Python has no binding for Linux ``openat2``, so Linux uses the same
walk rather than RESOLVE_BENEATH|RESOLVE_NO_SYMLINKS.

On a local Windows drive, :mod:`windows_no_reparse` walks the folder from the
volume and opens files relative to the last folder. Junctions and symbolic
links are refused, not followed. The walked folders are held without delete
sharing to prevent renames and deletion. Known residual risk: a local writer
can turn the last held folder into a junction in place while it is empty
(see :mod:`windows_no_reparse`). By-path listing, ``lstat``, unlinks and
renames can then pass through it even while the folder is held.

Elsewhere on Windows (network drives or versions before Windows 10 1709),
files are opened by path. A link at the file name is refused before the open.
After it, the opened file must still be the one at its path, compared by file
ID, and the handle's final path must be the expected path. This can catch a
folder swapped for a link that the client follows, but not if a server follows
the link and reports the expected path. For staged files, this check happens
before truncation or write. Known residual risk: O_CREAT may create an empty
file outside the allowed folders before the final-path check refuses it.

On every platform a staged file opened for writing must have no other hard
link. Staged files are opened non-blocking, so a FIFO at a staged name is
refused instead of waiting for a reader.

Known residual risk: download and mirror code still removes and renames its
sidecars (``.source``, ``.segments``, mirror parts) by path, outside a
:class:`PinnedFolder`. Unlink and rename don't follow a link at the final name,
but a parent folder swapped for a link would make them remove or rename a file
with the same fixed name in another folder.
"""

from __future__ import annotations

import errno
import ntpath
import os
import stat
import sys
import warnings
from collections.abc import Callable, Generator
from pathlib import Path
from typing import BinaryIO, cast

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.paths import is_reparse_link, same_stat_file

if sys.platform == "win32":
    from wgsextract_cli.core import windows_no_reparse
else:
    import fcntl

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
# Folders passed through, and the folder of a staged file, need only search
# permission with Linux O_PATH; elsewhere they are opened for reading.
_PASS_THROUGH = getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0)
_LINKED = (errno.ELOOP, errno.EMLINK, errno.ENOTDIR)


def _invalid_component(name: str) -> bool:
    """Reject empty names, dot segments, path separators, and Windows ADS names."""
    if not name or name in {".", ".."} or "/" in name or "\\" in name:
        return True
    return sys.platform == "win32" and ":" in name


def _check_unresolved_folder_components(raw: str) -> None:
    """Validate raw folder segments before Path() strips '.' components."""
    remainder = raw
    if sys.platform == "win32":
        stripped = remainder.removeprefix("\\\\?\\")
        if len(stripped) >= 2 and stripped[0].isalpha() and stripped[1] == ":":
            remainder = stripped[2:]
        else:
            remainder = stripped
    segments = remainder.replace("\\", "/").split("/")
    for segment in segments:
        if not segment:
            continue
        if segment in {".", ".."} or (sys.platform == "win32" and ":" in segment):
            raise StagedPathError(errno.EINVAL, "Invalid folder path component", raw)


class StagedPathError(OSError):
    """A staged path is unsafe or could not be verified."""


class _StagedLinkError(StagedPathError):
    """A staged path is or may pass through a link."""


class PinnedFolder:
    """A folder opened for staged I/O, held by handle when supported.

    POSIX holds a descriptor for it (``fd``). The Windows walk holds handles
    for it and every folder above it (``handles``, innermost last). Otherwise
    it is named by path. Names given to its methods are single components
    inside it.
    """

    def __init__(
        self, path: Path, fd: int | None, handles: list[int] | None = None
    ) -> None:
        self.path = path
        self.fd = fd
        self.handles = handles or []

    def __enter__(self) -> PinnedFolder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if sys.platform == "win32":
            windows_no_reparse.close_handles(self.handles)

    def child(self, name: str, *, create: bool = False) -> PinnedFolder:
        """The folder ``name`` inside this one, refused if it is a link."""
        if _invalid_component(name):
            raise StagedPathError(errno.EINVAL, "Invalid folder name", name)
        path = self.path / name
        if sys.platform == "win32" and self.handles:
            return _walk_windows(path, create=create)
        if self.fd is None:
            return _by_path_folder(path, create=create)
        if create:
            try:
                os.mkdir(name, dir_fd=self.fd)
            except FileExistsError:
                pass
        try:
            return PinnedFolder(path, os.open(name, _FOLDER, dir_fd=self.fd))
        except OSError as exc:
            if exc.errno in _LINKED:
                raise StagedPathError(f"{path} is not a folder or is a link") from exc
            raise

    def open(self, name: str, flags: int, mode: int = 0o666) -> int:
        """Open ``name`` without following a link at it; returns the descriptor.

        Opened by path on Windows, the file must still be the unlinked file at
        its path, and its final path must be that path.
        """
        if _invalid_component(name):
            raise StagedPathError(errno.EINVAL, "Invalid file name", name)
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        path = self.path / name
        try:
            if sys.platform == "win32" and self.handles:
                return windows_no_reparse.open_file(self.handles[-1], name, flags, mode)
            if self.fd is not None:
                return os.open(name, flags, mode, dir_fd=self.fd)
            _refuse_link(path)
            fd = os.open(path, flags, mode)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise _StagedLinkError(f"{path} must not be a symbolic link") from exc
            raise
        try:
            named = os.lstat(path)
            if is_reparse_link(named):
                raise StagedPathError(f"{path} changed when opened")
            opened = os.fstat(fd)
            if sys.platform == "win32" and not flags & (
                os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC
            ):
                same = same_stat_file(named, opened)
            else:
                same = os.path.samestat(named, opened)
            if not same:
                raise StagedPathError(f"{path} changed when opened")
            if sys.platform == "win32":
                _require_final_path(fd, path)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def lstat(self, name: str) -> os.stat_result:
        if self.fd is None:
            return os.stat(self.path / name, follow_symlinks=False)
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def names(self) -> list[str]:
        """The folder's entries now, read through a fresh descriptor for it.

        Btrfs lists, through a folder descriptor, only the entries that existed
        when it was opened, so entries written since would be missed.
        """
        if self.fd is None:
            return os.listdir(self.path)
        listing = os.open(".", _FOLDER, dir_fd=self.fd)
        try:
            return os.listdir(listing)
        finally:
            os.close(listing)

    def iter_names(self) -> Generator[str, None, None]:
        """``names`` one at a time, so a caller can stop partway through a
        huge folder; the listing closes when the iterator does."""
        if self.fd is None:
            with os.scandir(self.path) as entries:
                for entry in entries:
                    yield entry.name
            return
        listing = os.open(".", _FOLDER, dir_fd=self.fd)
        try:
            with os.scandir(listing) as entries:
                for entry in entries:
                    yield entry.name
        finally:
            os.close(listing)

    def unlink(self, name: str) -> None:
        if self.fd is None:
            os.unlink(self.path / name)
        else:
            os.unlink(name, dir_fd=self.fd)

    def rmdir(self, name: str) -> None:
        if self.fd is None:
            os.rmdir(self.path / name)
        else:
            os.rmdir(name, dir_fd=self.fd)

    def replace(self, source: str, target: str) -> None:
        if self.fd is None:
            os.replace(self.path / source, self.path / target)
        else:
            os.replace(source, target, src_dir_fd=self.fd, dst_dir_fd=self.fd)


def _by_path_folder(path: Path, *, create: bool) -> PinnedFolder:
    if create:
        try:
            os.mkdir(path)
        except FileExistsError:
            pass
    info = os.lstat(path)
    if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
        raise _StagedLinkError(f"{path} is not a folder or is a link")
    return PinnedFolder(path, None)


def _refuse_link(path: Path) -> None:
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    if is_reparse_link(info):
        raise _StagedLinkError(f"{path} must not be a symbolic link")


def _dos_path(path: str) -> str:
    """A Windows path without its ``\\\\?\\`` or ``\\\\?\\UNC\\`` prefix."""
    if path.startswith("\\\\?\\UNC\\"):
        return "\\\\" + path[len("\\\\?\\UNC\\") :]
    return path.removeprefix("\\\\?\\")


def _same_windows_path(final: str, expected: str) -> bool:
    """Whether an opened file's final path is ``expected``, ignoring case and
    a long-path prefix on either side."""
    return ntpath.normcase(ntpath.normpath(_dos_path(final))) == ntpath.normcase(
        ntpath.normpath(_dos_path(expected))
    )


if sys.platform == "win32":

    def _require_final_path(fd: int, path: Path) -> None:
        """Refuse a final path we cannot verify or that the client redirected."""
        try:
            final = windows_no_reparse.final_path(fd)
        except OSError as exc:
            raise StagedPathError(
                f"Cannot verify the drive for {path}: Windows could not read the "
                "opened file's final path. Use a different drive."
            ) from exc
        if not _same_windows_path(final, str(path)):
            raise StagedPathError(f"{path} changed when opened")

    def _walk_windows(path: Path, *, create: bool = False) -> PinnedFolder:
        """Hold ``path`` and its folders, opened without following links."""
        try:
            handles = windows_no_reparse.open_folders(path, create_last=create)
        except OSError as exc:
            if exc.errno in _LINKED:
                raise _StagedLinkError(f"{path} is not a folder or is a link") from exc
            if exc.errno == errno.EINVAL and sys.getwindowsversion().build < 16299:
                warnings.warn(
                    "The staging folder walk requires Windows 10 version 1709 "
                    "or later; checking staged paths by name instead.",
                    RuntimeWarning,
                    stacklevel=2,
                )
                return _by_path_folder(path, create=create)
            raise
        return PinnedFolder(path, None, handles)


def _by_descriptor() -> bool:
    """Whether folders can be held open and files opened relative to them."""
    return os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")


def _walk(real: str, *, readable: bool) -> PinnedFolder:
    """Open the resolved folder ``real`` without following any link on the way.

    A folder that isn't ``readable`` can't list its names, but on Linux needs
    only search permission.
    """
    path = Path(real)
    if sys.platform == "win32" and windows_no_reparse.on_local_drive(path):
        return _walk_windows(path)
    if not _by_descriptor():
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "Not a folder", str(path))
        return PinnedFolder(path, None)
    anchor, *parts = path.parts
    folder = _FOLDER if readable else _PASS_THROUGH | _NOFOLLOW
    fd = os.open(anchor, _PASS_THROUGH if parts else folder)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            try:
                inner = os.open(
                    part, folder if last else _PASS_THROUGH | _NOFOLLOW, dir_fd=fd
                )
            except OSError as exc:
                if exc.errno in _LINKED:
                    walked = Path(anchor, *parts[: index + 1])
                    raise _StagedLinkError(
                        f"{walked} is not a folder or is a link"
                    ) from exc
                raise
            os.close(fd)
            fd = inner
    except BaseException:
        os.close(fd)
        raise
    return PinnedFolder(path, fd)


def pin_folder(folder: str | os.PathLike[str], *, resolve: bool = True) -> PinnedFolder:
    """Open ``folder`` using a handle walk when supported. With ``resolve``
    false the absolute folder path is already known and must not redirect."""
    if not resolve:
        _check_unresolved_folder_components(os.fspath(folder))
    real = os.path.realpath(folder) if resolve else os.fspath(folder)
    return _walk(real, readable=True)


def open_staged(
    path: str | os.PathLike[str], flags: int, mode: str, *, label: str
) -> BinaryIO:
    """Open a staged file in binary ``mode`` without following links.

    Its folder, as it resolves now, must be one :mod:`read_scope` allows. The
    file must be a regular file. Opened for writing, it must have no other
    hard link, which could be a file outside the allowed folders; O_TRUNC is
    applied only after that check. ``label`` names the file in refusals.
    """
    path = Path(path)
    linked = f"{label} ({path}) must not be or pass through a symbolic link"
    try:
        _refuse_link(path)
    except StagedPathError as exc:
        raise StagedPathError(linked) from exc
    real = os.path.realpath(path.parent)
    if not read_scope.may_follow(Path(real) / path.name):
        raise StagedPathError(f"{label} ({path}) is outside the allowed folders")
    irregular = f"{label} ({path}) is not a regular file"
    try:
        with _walk(real, readable=False) as folder:
            fd = folder.open(path.name, flags & ~os.O_TRUNC | _NONBLOCK)
    except _StagedLinkError as exc:
        raise StagedPathError(linked) from exc
    except OSError as exc:
        # A FIFO opened for writing with no reader.
        if exc.errno == errno.ENXIO:
            raise StagedPathError(irregular) from exc
        raise
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise StagedPathError(irregular)
        if sys.platform != "win32" and not flags & _NONBLOCK:
            fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) & ~_NONBLOCK)
        if flags & (os.O_WRONLY | os.O_RDWR) and opened.st_nlink != 1:
            raise StagedPathError(f"{label} ({path}) has another hard link")
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        return cast(BinaryIO, os.fdopen(fd, mode))
    except BaseException:
        os.close(fd)
        raise


def require_held(
    staged: BinaryIO,
    path: str | os.PathLike[str],
    dest: str | os.PathLike[str],
    *,
    label: str,
) -> Callable[[], None]:
    """Refuse a file at ``path`` other than the one ``staged`` holds open, and
    return the check that ``dest`` is that file once ``path`` is renamed to it.

    ``staged`` is the file opened at ``path`` and checked and hashed through
    that descriptor. While it is open its inode can't be freed, so no file
    swapped in at ``path`` can have its inode number.

    Run the returned check right after the rename, inside the publication lock
    on ``dest`` and before the previous ``dest`` is discarded: pass it as
    ``publish_output_set``'s ``finalize`` with ``retain_staged_on_error=True``.
    A file the rename by name moved to ``dest`` instead is then refused, the
    rollback moves it back to ``path`` and restores the previous ``dest``. If
    another file has taken ``path`` since, the moved file is removed from
    ``dest`` instead, or the refusal says it was left there.

    A Windows rename needs delete sharing, which ``staged`` doesn't grant, so it
    is closed first and compared by its saved file ID. NTFS file IDs carry a
    sequence number that changes when one is reused, and so do ReFS IDs on
    Python 3.12 and later, where ``st_ino`` holds the whole 128-bit ID. Known
    residual risk: FAT and exFAT IDs, and ReFS IDs packed into 64 bits on older
    Pythons, may repeat.
    """
    held = os.fstat(staged.fileno())
    if sys.platform == "win32":
        staged.close()
    named = os.lstat(path)
    if is_reparse_link(named) or not os.path.samestat(named, held):
        raise StagedPathError(f"{label} ({path}) changed after it was checked")

    def require_published() -> None:
        published = os.lstat(dest)
        if (
            not is_reparse_link(published)
            and os.path.samestat(published, held)
            and published.st_size == held.st_size
        ):
            return
        changed = f"{label} ({path}) changed while it was published"
        if not os.path.lexists(path):
            raise StagedPathError(changed)
        left = f"{changed}; it was left at {dest}"
        if stat.S_ISDIR(published.st_mode):
            raise StagedPathError(left)
        try:
            os.unlink(dest)
        except OSError as exc:
            raise StagedPathError(left) from exc
        raise StagedPathError(f"{changed}; it was removed from {dest}")

    return require_published
