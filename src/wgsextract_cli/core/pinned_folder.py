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

Windows has no folder-relative open. A file that is a link or reparse point
is refused before the open, and after it the opened file must still be the
one at its path, compared by file ID. Known residual risk: a folder swapped
for a junction or symbolic link between those checks isn't caught, and
O_CREAT may first create an empty file outside the allowed folders. It needs
a concurrent local writer in the library or the app's state folder.

On every platform a staged file opened for writing must have no other hard
link.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO, cast

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.paths import is_reparse_link

_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FOLDER = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | _NOFOLLOW
# Folders passed through need only search permission with Linux O_PATH;
# elsewhere they are opened for reading.
_PASS_THROUGH = getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0)
_LINKED = (errno.ELOOP, errno.EMLINK, errno.ENOTDIR)


class StagedPathError(OSError):
    """A staged file or one of its folders is a link, hard link or out of scope."""


class PinnedFolder:
    """A folder held open by descriptor (POSIX) or named by path (Windows).

    Names given to its methods are single path components inside it.
    """

    def __init__(self, path: Path, fd: int | None) -> None:
        self.path = path
        self.fd = fd

    def __enter__(self) -> PinnedFolder:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def child(self, name: str, *, create: bool = False) -> PinnedFolder:
        """The folder ``name`` inside this one, refused if it is a link."""
        path = self.path / name
        if create:
            try:
                if self.fd is None:
                    os.mkdir(path)
                else:
                    os.mkdir(name, dir_fd=self.fd)
            except FileExistsError:
                pass
        if self.fd is None:
            info = os.lstat(path)
            if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
                raise StagedPathError(f"{path} is not a folder or is a link")
            return PinnedFolder(path, None)
        try:
            return PinnedFolder(path, os.open(name, _FOLDER, dir_fd=self.fd))
        except OSError as exc:
            if exc.errno in _LINKED:
                raise StagedPathError(f"{path} is not a folder or is a link") from exc
            raise

    def open(self, name: str, flags: int, mode: int = 0o666) -> int:
        """Open ``name`` without following a link at it; returns the descriptor.

        On Windows the opened file must still be the unlinked file at its path.
        """
        flags |= _NOFOLLOW | getattr(os, "O_BINARY", 0)
        path = self.path / name
        try:
            if self.fd is not None:
                return os.open(name, flags, mode, dir_fd=self.fd)
            _refuse_link(path)
            fd = os.open(path, flags, mode)
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.EMLINK):
                raise StagedPathError(f"{path} must not be a symbolic link") from exc
            raise
        try:
            named = os.lstat(path)
            if is_reparse_link(named) or not os.path.samestat(named, os.fstat(fd)):
                raise StagedPathError(f"{path} changed when opened")
        except BaseException:
            os.close(fd)
            raise
        return fd

    def lstat(self, name: str) -> os.stat_result:
        if self.fd is None:
            return os.lstat(self.path / name)
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def names(self) -> list[str]:
        if self.fd is None:
            return os.listdir(self.path)
        return os.listdir(self.fd)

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


def _refuse_link(path: Path) -> None:
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return
    if is_reparse_link(info):
        raise StagedPathError(f"{path} must not be a symbolic link")


def _by_descriptor() -> bool:
    """Whether folders can be held open and files opened relative to them."""
    return os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")


def _walk(real: str) -> PinnedFolder:
    """Open the resolved folder ``real`` without following any link on the way."""
    path = Path(real)
    if not _by_descriptor():
        if not stat.S_ISDIR(os.stat(path).st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "Not a folder", str(path))
        return PinnedFolder(path, None)
    anchor, *parts = path.parts
    fd = os.open(anchor, _PASS_THROUGH if parts else _FOLDER)
    try:
        for index, part in enumerate(parts):
            last = index == len(parts) - 1
            try:
                inner = os.open(
                    part, _FOLDER if last else _PASS_THROUGH | _NOFOLLOW, dir_fd=fd
                )
            except OSError as exc:
                if exc.errno in _LINKED:
                    walked = Path(anchor, *parts[: index + 1])
                    raise StagedPathError(
                        f"{walked} is not a folder or is a link"
                    ) from exc
                raise
            os.close(fd)
            fd = inner
    except BaseException:
        os.close(fd)
        raise
    return PinnedFolder(path, fd)


def pin_folder(folder: str | os.PathLike[str]) -> PinnedFolder:
    """Hold ``folder``, as it resolves now, open against later link swaps."""
    return _walk(os.path.realpath(folder))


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
    try:
        with _walk(real) as folder:
            fd = folder.open(path.name, flags & ~os.O_TRUNC)
    except StagedPathError as exc:
        raise StagedPathError(linked) from exc
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise StagedPathError(f"{label} ({path}) is not a regular file")
        if flags & (os.O_WRONLY | os.O_RDWR) and opened.st_nlink != 1:
            raise StagedPathError(f"{label} ({path}) has another hard link")
        if flags & os.O_TRUNC:
            os.ftruncate(fd, 0)
        return cast(BinaryIO, os.fdopen(fd, mode))
    except BaseException:
        os.close(fd)
        raise
