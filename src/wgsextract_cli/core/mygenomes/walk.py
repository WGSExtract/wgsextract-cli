"""The folder walk behind a My Genomes scan: bounded, cancellable, and never
following a link.

Folders are held open by descriptor (``PinnedFolder``) and every child is
opened beneath its parent with O_NOFOLLOW, so a symbolic link or junction in
a scanned tree is skipped, and one swapped in mid-scan fails the open instead
of leading outside the tree. Online-only cloud files are listed from their
folder's metadata and never opened, so a scan never downloads one.

A quick scan stops at ``QUICK_LIMITS``; a deep one (the CLI's, or the
desktop's "Scan deeper") at ``DEEP_LIMITS``. Either says which limit it hit.
"""

from __future__ import annotations

import os
import stat
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, TypedDict

from wgsextract_cli.core.mygenomes.catalog import path_key
from wgsextract_cli.core.mygenomes.not_genomes import (
    in_reference_folder,
    reference_folder,
)
from wgsextract_cli.core.paths import is_cloud_offline, is_reparse_link
from wgsextract_cli.core.pinned_folder import PinnedFolder, pin_folder

LimitReason = Literal["depth", "entries", "files"]
_SKIPPED_FOLDERS = frozenset({"$RECYCLE.BIN", "System Volume Information"})
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)


@dataclass(frozen=True)
class ScanLimits:
    """How far a scan goes: folder levels below a scanned folder, folder
    entries read, and genome files kept. None is no limit."""

    depth: int | None
    entries: int | None
    files: int | None


QUICK_LIMITS = ScanLimits(depth=8, entries=10_000, files=500)
# Deep enough for a whole drive; the depth cap bounds the folders held open.
DEEP_LIMITS = ScanLimits(depth=64, entries=None, files=None)


class ScanLimited(TypedDict):
    reason: LimitReason
    limit: int


class ScanProgress(TypedDict):
    folders: int
    entries: int
    files: int


class ScanCancelled(Exception):
    """The scan was cancelled before it finished."""


@dataclass(frozen=True)
class WalkedFile:
    """A regular file a walk found: never a link, ``info`` read without
    following one, and opened only beneath its held ``folder``."""

    path: Path
    info: os.stat_result
    folder: PinnedFolder

    @property
    def online_only(self) -> bool:
        return is_cloud_offline(self.info)

    @contextmanager
    def open(self) -> Iterator[BinaryIO]:
        """The file opened for reading; refused if it changed since the walk
        listed it."""
        fd = self.folder.open(self.path.name, os.O_RDONLY | _NONBLOCK)
        try:
            opened = os.fstat(fd)
            if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(
                opened, self.info
            ):
                raise OSError(f"{self.path} changed while it was scanned")
            stream = os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise
        with stream:
            yield stream


class FolderWalk:
    """Lists the files under scanned folders within ``limits``.

    ``files``, ``folders`` and ``entries`` count as the walk goes, so another
    thread can read them as progress; setting ``cancel`` stops the walk with
    ``ScanCancelled``.
    """

    def __init__(
        self, limits: ScanLimits, *, cancel: threading.Event | None = None
    ) -> None:
        self.limits = limits
        self.cancel = cancel
        self.folders = 0
        self.entries = 0
        self.files = 0
        self.limited: ScanLimited | None = None
        self._seen: set[str] = set()

    def progress(self) -> ScanProgress:
        return {"folders": self.folders, "entries": self.entries, "files": self.files}

    def keep(self) -> bool:
        """Count a genome file the scan keeps; False, ending the walk, once
        the file limit is reached."""
        if self.limits.files is not None and self.files >= self.limits.files:
            self._limit("files", self.limits.files)
            return False
        self.files += 1
        return True

    def walk(
        self,
        paths: Iterable[Path],
        *,
        skip: Iterable[Path] = (),
        references: tuple[Path, ...] = (),
    ) -> Iterator[WalkedFile]:
        """The files under each of ``paths`` (a file stands for the files
        beside it), folders first-listed first. Leaves out the folders in
        ``skip`` found beneath them, anything in a reference folder (one of
        ``references`` or laid out like one), hidden folders and links."""
        skip_keys = frozenset(
            key
            for p in (*skip, *references)
            for key in (path_key(p), path_key(p.resolve()))
        )
        for path in paths:
            if self._stopped:
                return
            recurse = not path.is_file()
            folder_path = path if recurse else path.parent
            if in_reference_folder(folder_path, references):
                continue
            try:
                folder = pin_folder(folder_path)
            except OSError:
                continue
            with folder:
                yield from self._folder(folder, folder_path, 0, recurse, skip_keys)

    @property
    def _stopped(self) -> bool:
        return self.limited is not None and self.limited["reason"] != "depth"

    def _limit(self, reason: LimitReason, limit: int) -> None:
        if not self._stopped:
            self.limited = {"reason": reason, "limit": limit}

    def _folder(
        self,
        folder: PinnedFolder,
        path: Path,
        depth: int,
        recurse: bool,
        skip_keys: frozenset[str],
    ) -> Iterator[WalkedFile]:
        self.folders += 1
        try:
            names = sorted(folder.names())
        except OSError:
            return
        subfolders: list[str] = []
        for name in names:
            if self.cancel is not None and self.cancel.is_set():
                raise ScanCancelled
            if self._stopped:
                return
            if self.limits.entries is not None and self.entries >= self.limits.entries:
                self._limit("entries", self.limits.entries)
                return
            self.entries += 1
            try:
                info = folder.lstat(name)
            except OSError:
                continue
            if is_reparse_link(info):
                continue
            child = path / name
            if stat.S_ISDIR(info.st_mode):
                if (
                    recurse
                    and not name.startswith(".")
                    and name not in _SKIPPED_FOLDERS
                    and path_key(child) not in skip_keys
                    and not reference_folder(child)
                ):
                    subfolders.append(name)
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            key = path_key(child)
            if key not in self._seen:
                self._seen.add(key)
                yield WalkedFile(child, info, folder)
        for name in subfolders:
            if self._stopped:
                return
            if self.limits.depth is not None and depth >= self.limits.depth:
                self._limit("depth", self.limits.depth)
                return
            try:
                inner = folder.child(name)
            except OSError:
                continue
            with inner:
                yield from self._folder(inner, path / name, depth + 1, True, skip_keys)
