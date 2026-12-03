"""List one allowed directory at a time without publishing filesystem paths."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import BinaryIO

from wgsextract_cli.core.folder_scope import is_network_path

from .library import _id, _kind, _linked, _visible
from .operations import PathGuard, RequestError
from .transport import BrowseEntry, GenomeKind, LibraryBrowse

if sys.platform == "win32":
    from ._viewer_windows import open_windows_viewer, windows_directory

MAX_BROWSE_ENTRIES = 2_000
MAX_PATH_DEPTH = 24
MAX_PATH_LENGTH = 4096
_INVALID_PART = re.compile(r"[:\\\x00-\x1f\ud800-\udfff]")
_WINDOWS_SPECIAL = re.compile(r'[<>"/|?*]')
_SAMPLE = 4096


@dataclass(frozen=True)
class GenomeSelection:
    path: Path
    kind: GenomeKind
    info: os.stat_result

    fingerprint: str


def _denied() -> RequestError:
    return RequestError(403, "path_not_allowed", "This location is not available.")


def _missing() -> RequestError:
    return RequestError(404, "not_found", "This location is no longer available.")


def _changed() -> RequestError:
    return RequestError(
        409, "file_changed", "The genome file changed; choose it again."
    )


def _valid_part(part: str) -> bool:
    return bool(part and _visible(part) and not _INVALID_PART.search(part)) and (
        os.name != "nt"
        or (
            not part.endswith((".", " "))
            and not _WINDOWS_SPECIAL.search(part)
            and not PureWindowsPath(part).is_reserved()
        )
    )


def _selection(
    guard: PathGuard, root_id: str, relative: str
) -> tuple[Path, tuple[str, ...]]:
    root = next((path for path in guard.roots if _id(path) == root_id), None)
    if root is None or is_network_path(str(root)) or len(relative) > MAX_PATH_LENGTH:
        raise _denied()
    parts = tuple(relative.split("/")) if relative else ()
    if len(parts) > MAX_PATH_DEPTH or any(not _valid_part(part) for part in parts):
        raise _denied()
    return root, parts


@contextmanager
def _directory(root: Path, parts: tuple[str, ...]) -> Iterator[int | Path]:
    try:
        if sys.platform == "win32":
            # Keep the no-reparse chain pinned while scandir reopens the directory.
            with windows_directory(root, parts, pin=True):
                yield root.joinpath(*parts)
            return
        if (
            os.scandir not in os.supports_fd
            or os.open not in os.supports_dir_fd
            or not hasattr(os, "O_NOFOLLOW")
            or not hasattr(os, "O_DIRECTORY")
        ):
            raise RequestError(
                503, "browse_unavailable", "Safe directory browsing is unavailable."
            )
        flags = os.O_DIRECTORY | os.O_NOFOLLOW
        search = getattr(os, "O_SEARCH", getattr(os, "O_PATH", os.O_RDONLY))
        names = (*root.parts[1:], *parts)
        descriptor = os.open(root.anchor, flags | (search if names else os.O_RDONLY))
        try:
            for index, name in enumerate(names, start=1):
                access = os.O_RDONLY if index == len(names) else search
                child = os.open(name, flags | access, dir_fd=descriptor)
                os.close(descriptor)
                descriptor = child
            yield descriptor
        finally:
            os.close(descriptor)
    except OSError as error:
        if error.errno == errno.ENOENT:
            raise _missing() from None
        raise _denied() from None
    except ValueError:
        raise _denied() from None


def _entry_info(directory: int | Path, name: str) -> os.stat_result:
    if isinstance(directory, int):
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    return (directory / name).lstat()


def _same_file(before: os.stat_result, after: os.stat_result) -> bool:
    return (
        stat.S_ISREG(after.st_mode)
        and not _linked(after)
        and os.path.samestat(before, after)
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and before.st_size == after.st_size
    )


@contextmanager
def _open_file(
    directory: int | Path, root: Path, parts: tuple[str, ...], info: os.stat_result
) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        with open_windows_viewer(root, parts) as stream:
            if not _same_file(info, _entry_info(directory, parts[-1])):
                raise _changed()
            yield stream
        return
    assert isinstance(directory, int)
    descriptor = os.open(
        parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
    )
    with os.fdopen(descriptor, "rb") as stream:
        if not _same_file(info, os.fstat(descriptor)):
            raise _changed()
        yield stream
        if not _same_file(info, os.fstat(descriptor)):
            raise _changed()


def _fingerprint(stream: BinaryIO, info: os.stat_result) -> str:
    # Metadata alone cannot distinguish replacements or survive a remount.
    size = info.st_size
    digest = hashlib.sha256(f"{size}:{info.st_mtime_ns}:".encode())
    if size <= 3 * _SAMPLE:
        digest.update(stream.read(3 * _SAMPLE))
    else:
        for offset in (0, (size - _SAMPLE) // 2, size - _SAMPLE):
            stream.seek(offset)
            digest.update(stream.read(_SAMPLE))
    return digest.hexdigest()


def _file_kind(
    directory: int | Path,
    root: Path,
    parts: tuple[str, ...],
    info: os.stat_result,
) -> GenomeKind | None:
    if not stat.S_ISREG(info.st_mode) or _linked(info):
        return None

    def read_head(path: Path) -> bytes:
        with _open_file(directory, root, parts, info) as stream:
            return stream.read(_SAMPLE)

    return _kind(Path(parts[-1]), read_head)


@contextmanager
def opened_genome(
    guard: PathGuard,
    root_id: str,
    relative: str,
    *,
    allowed_storage: Callable[[Path], bool] | None = None,
) -> Iterator[tuple[GenomeSelection, BinaryIO]]:
    root, parts = _selection(guard, root_id, relative)
    if not parts:
        raise RequestError(400, "usage", "Choose a supported genome file.")
    if allowed_storage is not None and not allowed_storage(root.joinpath(*parts)):
        raise _denied()
    with _directory(root, parts[:-1]) as directory:
        info = _entry_info(directory, parts[-1])
        if _linked(info):
            raise _denied()
        kind = _file_kind(directory, root, parts, info)
        if kind is not None:
            with _open_file(directory, root, parts, info) as stream:
                fingerprint = _fingerprint(stream, info)
                stream.seek(0)
                yield (
                    GenomeSelection(root.joinpath(*parts), kind, info, fingerprint),
                    stream,
                )
            return
    raise RequestError(400, "usage", "Choose a supported genome file.")


def genome_selection(guard: PathGuard, root_id: str, relative: str) -> GenomeSelection:
    with opened_genome(guard, root_id, relative) as (selection, _):
        return selection


@contextmanager
def open_library_resource(root: Path, parts: tuple[str, ...]) -> Iterator[BinaryIO]:
    """Open a known regular resource without following links under its root."""
    with _directory(root, parts[:-1]) as directory:
        info = _entry_info(directory, parts[-1])
        if not stat.S_ISREG(info.st_mode) or _linked(info):
            raise _denied()
        with _open_file(directory, root, parts, info) as stream:
            yield stream


def browse(guard: PathGuard, root_id: str, relative: str) -> LibraryBrowse:
    if not root_id:
        if relative:
            raise _denied()
        entries: list[BrowseEntry] = [
            {
                "root": _id(root),
                "path": "",
                "name": root.name or "Allowed folder",
                "kind": "directory",
            }
            for root in guard.roots
            if not is_network_path(str(root))
        ]
        return {"entries": entries, "truncated": False}
    root, parts = _selection(guard, root_id, relative)
    entries = []
    truncated = False
    with _directory(root, parts) as directory, os.scandir(directory) as listing:
        for count, item in enumerate(listing):
            if count >= MAX_BROWSE_ENTRIES:
                truncated = True
                break
            if not _valid_part(item.name):
                continue
            child = (*parts, item.name)
            path = "/".join(child)
            if len(child) > MAX_PATH_DEPTH or len(path) > MAX_PATH_LENGTH:
                truncated = True
                continue
            try:
                info = _entry_info(directory, item.name)
                if _linked(info):
                    continue
                if stat.S_ISDIR(info.st_mode):
                    entries.append(
                        {
                            "root": root_id,
                            "path": path,
                            "name": item.name,
                            "kind": "directory",
                        }
                    )
                    continue
                kind = _file_kind(directory, root, child, info)
            except (OSError, ValueError, RequestError):
                continue
            if kind:
                entries.append(
                    {"root": root_id, "path": path, "name": item.name, "kind": kind}
                )
    entries.sort(
        key=lambda entry: (entry["kind"] != "directory", entry["name"].casefold())
    )
    return {"entries": entries, "truncated": truncated}
