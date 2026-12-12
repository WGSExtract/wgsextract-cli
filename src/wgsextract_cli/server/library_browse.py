"""List one allowed directory at a time without publishing filesystem paths."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, BinaryIO, Protocol

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.folder_scope import (
    is_disallowed_root_path,
    is_unc_share_path,
    path_in_root,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    online_only_message,
)

from .library import _id, _kind, _linked, _visible, file_stamp
from .operations import PathGuard, RequestError
from .transport import BrowseEntry, GenomeKind, LibraryBrowse

if TYPE_CHECKING:
    from .http_api import Handler, Server

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import (
        open_windows_viewer,
        windows_directory,
    )


def _apple_path(descriptor: int) -> Path:
    if sys.platform == "win32":
        raise OSError("Apple path lookup requires macOS.")
    import fcntl

    # F_GETPATH reports the names on disk, including on case-insensitive APFS.
    command = getattr(fcntl, "F_GETPATH", None)
    if not isinstance(command, int):
        raise OSError("Open library path lookup is unavailable.")
    data = fcntl.fcntl(descriptor, command, bytes(1024))
    path = Path(os.fsdecode(data.split(b"\0", 1)[0]))
    if not path.is_absolute():
        raise OSError("Could not identify the open library path.")
    return path


MAX_BROWSE_ENTRIES = 2_000
MAX_PATH_DEPTH = 24
MAX_PATH_LENGTH = 4096
_INVALID_PART = re.compile(r"[:\\\x00-\x1f\ud800-\udfff]")
_WINDOWS_SPECIAL = re.compile(r'[<>"/|?*]')
_SAMPLE = 4096


@dataclass(frozen=True)
class GenomeSelection:
    root: Path
    path: Path
    kind: GenomeKind
    info: os.stat_result
    fingerprint: str
    file_version: str
    online_only: bool = False


def _denied() -> RequestError:
    return RequestError(403, "path_not_allowed", "This location is not available.")


def _missing() -> RequestError:
    return RequestError(404, "not_found", "This location is no longer available.")


def _online_only(name: str) -> RequestError:
    return RequestError(409, "file_online_only", online_only_message(name))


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
    guard: PathGuard, root_id: str, relative: str, *, durable: bool = False
) -> tuple[Path, tuple[str, ...]]:
    root = next((path for path in guard.roots if _id(path) == root_id), None)
    if (
        root is None
        or is_disallowed_root_path(str(root))
        or (not durable and len(relative) > MAX_PATH_LENGTH)
    ):
        raise _denied()
    parts = tuple(relative.split("/")) if relative else ()
    if (not durable and len(parts) > MAX_PATH_DEPTH) or any(
        not _valid_part(part) for part in parts
    ):
        raise _denied()
    return root, parts


@contextmanager
def _directory(
    root: Path, parts: tuple[str, ...], *, pin: bool = True
) -> Iterator[int | Path]:
    """Hold the no-reparse chain from ``root`` to ``parts`` open.

    On Windows ``pin`` also denies write sharing on that chain, which keeps
    entries from being renamed in while scandir reopens the directory. Writers
    that rename into the directory pass ``pin=False``: Windows refuses a rename
    target folder that another handle opened without write sharing.
    """
    try:
        if sys.platform == "win32":
            with windows_directory(root, parts, pin=pin):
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


def _real_root(root: Path) -> Path:
    try:
        return Path(os.path.realpath(root, strict=True))
    except OSError as error:
        if error.errno == errno.ENOENT:
            raise _missing() from None
        raise _denied() from None


def _resolve_intra_root_target(real_root: Path, candidate: Path) -> Path | None:
    """Resolve a symlink canonically inside ``real_root``; return None on escape, loop, or broken link."""
    try:
        target = Path(os.path.realpath(candidate, strict=True))
    except OSError:
        return None
    if not path_in_root(target, real_root):
        return None
    return target


def _resolve_browse_dir(
    root: Path, parts: tuple[str, ...]
) -> tuple[Path, tuple[str, ...], frozenset[str]]:
    """Resolve ``parts`` under ``root`` allowing intra-root directory symlinks with cycle detection."""
    real_root = _real_root(root)
    visited: set[str] = {os.path.normcase(str(real_root))}
    current = real_root
    for part in parts:
        candidate = current / part
        try:
            info = candidate.lstat()
        except OSError as error:
            if error.errno == errno.ENOENT:
                raise _missing() from None
            raise _denied() from None
        if stat.S_ISLNK(info.st_mode) or _linked(info):
            target = _resolve_intra_root_target(real_root, candidate)
            if target is None:
                raise _denied()
            target_key = os.path.normcase(str(target))
            if target_key in visited:
                raise _denied()
            try:
                target_info = target.lstat()
            except OSError:
                raise _denied() from None
            if (
                not stat.S_ISDIR(target_info.st_mode)
                or stat.S_ISLNK(target_info.st_mode)
                or _linked(target_info)
            ):
                raise _denied()
            visited.add(target_key)
            current = target
        else:
            if not stat.S_ISDIR(info.st_mode):
                raise _denied()
            current = candidate
            visited.add(os.path.normcase(str(current)))
    try:
        resolved_parts = current.relative_to(real_root).parts
    except ValueError:
        raise _denied() from None
    return real_root, resolved_parts, frozenset(visited)


@contextmanager
def _browse_directory(
    real_root: Path, resolved_parts: tuple[str, ...]
) -> Iterator[int | Path]:
    """Open a canonical directory under ``real_root`` for read-only browsing."""
    if sys.platform == "win32" and is_unc_share_path(str(real_root)):
        target = real_root.joinpath(*resolved_parts)
        try:
            info = target.lstat()
            if (
                not stat.S_ISDIR(info.st_mode)
                or stat.S_ISLNK(info.st_mode)
                or _linked(info)
            ):
                raise _denied()
            resolved = Path(os.path.realpath(target, strict=True))
            if not path_in_root(resolved, real_root):
                raise _denied()
            yield target
        except OSError as error:
            if error.errno == errno.ENOENT:
                raise _missing() from None
            raise _denied() from None
        return
    with _directory(real_root, resolved_parts) as directory:
        yield directory


@contextmanager
def _resolved_file_in_root(
    real_root: Path,
    parent_dir: int | Path,
    parent_parts: tuple[str, ...],
    leaf_name: str,
) -> Iterator[tuple[int | Path, tuple[str, ...], os.stat_result, bool]]:
    """Open the canonical parent directory and stat for ``leaf_name`` inside ``real_root``.

    Follows an intra-root symlink only when its canonical ``realpath`` resolves
    strictly inside ``real_root`` to a regular non-link file; refuses escaping,
    broken, and looping links.
    """
    info = _entry_info(parent_dir, leaf_name)
    cloud_reparse = _verified_cloud_reparse(parent_dir, leaf_name, info)
    if not _disallowed_link(info, cloud_reparse=cloud_reparse):
        yield parent_dir, (*parent_parts, leaf_name), info, cloud_reparse
        return
    candidate = real_root.joinpath(*parent_parts, leaf_name)
    target = _resolve_intra_root_target(real_root, candidate)
    if target is None:
        raise _denied()
    target_parts = target.relative_to(real_root).parts
    if not target_parts:
        raise _denied()
    with _browse_directory(real_root, target_parts[:-1]) as target_dir:
        target_info = _entry_info(target_dir, target_parts[-1])
        target_cloud_reparse = _verified_cloud_reparse(
            target_dir, target_parts[-1], target_info
        )
        if _disallowed_link(target_info, cloud_reparse=target_cloud_reparse):
            raise _denied()
        yield target_dir, target_parts, target_info, target_cloud_reparse


def canonical_library_scope(guard: PathGuard) -> PathGuard:
    if sys.platform != "darwin":
        return guard
    roots: list[Path] = []
    for root in guard.roots:
        try:
            with _directory(root, ()) as directory:
                assert isinstance(directory, int)
                actual = _apple_path(directory)
                if os.path.samestat(root.stat(), actual.stat()):
                    roots.append(actual)
                else:
                    roots.append(root)
        except (OSError, RequestError):
            roots.append(root)
    return (
        PathGuard(
            roots,
            allow_destructive=guard.allow_destructive,
            allow_reference_removal=guard.allow_reference_removal,
            catalog_root=guard.catalog_root,
        )
        if tuple(roots) != guard.roots
        else guard
    )


def _entry_info(directory: int | Path, name: str) -> os.stat_result:
    if isinstance(directory, int):
        return os.stat(name, dir_fd=directory, follow_symlinks=False)
    return (directory / name).lstat()


def _is_cloud_reparse(info: os.stat_result) -> bool:
    return bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    ) and not _linked(info)


def _disallowed_link(info: os.stat_result, *, cloud_reparse: bool = False) -> bool:
    return stat.S_ISLNK(info.st_mode) or (
        _linked(info)
        and not (cloud_reparse and getattr(info, "st_reparse_tag", 0) == 0)
    )


def _verified_cloud_reparse(
    directory: int | Path, name: str, info: os.stat_result
) -> bool:
    """Confirm a zero-tag reparse point from DirEntry.stat when lstat zeroes it."""
    if stat.S_ISLNK(info.st_mode) or not (
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        and getattr(info, "st_reparse_tag", 0) == 0
    ):
        return False
    target = name.casefold() if os.name == "nt" else name
    try:
        with os.scandir(directory) as listing:
            for item in listing:
                candidate = item.name.casefold() if os.name == "nt" else item.name
                if candidate == target:
                    return _is_cloud_reparse(item.stat(follow_symlinks=False))
    except OSError:
        return False
    return False


def _same_file(
    before: os.stat_result, after: os.stat_result, *, cloud_reparse: bool = False
) -> bool:
    return (
        stat.S_ISREG(after.st_mode)
        and not _disallowed_link(after, cloud_reparse=cloud_reparse)
        and os.path.samestat(before, after)
        and before.st_mtime_ns == after.st_mtime_ns
        and before.st_ctime_ns == after.st_ctime_ns
        and before.st_size == after.st_size
    )


@contextmanager
def _open_file(
    directory: int | Path,
    root: Path,
    parts: tuple[str, ...],
    info: os.stat_result,
    *,
    cloud_reparse: bool = False,
) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        if is_unc_share_path(str(root)):
            target = root.joinpath(*parts)
            try:
                resolved = Path(os.path.realpath(target, strict=True))
            except OSError:
                raise _denied() from None
            if not path_in_root(resolved, root):
                raise _denied()
            with target.open("rb") as stream:
                if not _same_file(
                    info,
                    _entry_info(directory, parts[-1]),
                    cloud_reparse=cloud_reparse,
                ):
                    raise _changed()
                yield stream
                if not _same_file(
                    info,
                    _entry_info(directory, parts[-1]),
                    cloud_reparse=cloud_reparse,
                ):
                    raise _changed()
            return
        with open_windows_viewer(root, parts) as stream:
            if not _same_file(
                info,
                _entry_info(directory, parts[-1]),
                cloud_reparse=cloud_reparse,
            ):
                raise _changed()
            yield stream
        return
    assert isinstance(directory, int)
    descriptor = os.open(
        parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
    )
    with os.fdopen(descriptor, "rb") as stream:
        if not _same_file(info, os.fstat(descriptor), cloud_reparse=cloud_reparse):
            raise _changed()
        yield stream
        if not _same_file(info, os.fstat(descriptor), cloud_reparse=cloud_reparse):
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


class BrowseFileOpener(Protocol):
    def __call__(
        self,
        directory: int | Path,
        root: Path,
        parts: tuple[str, ...],
        info: os.stat_result,
        *,
        cloud_reparse: bool = False,
    ) -> AbstractContextManager[BinaryIO]: ...


def _file_kind(
    directory: int | Path,
    root: Path,
    parts: tuple[str, ...],
    info: os.stat_result,
    *,
    name: str | None = None,
    cloud_reparse: bool = False,
    open_file: BrowseFileOpener = _open_file,
) -> GenomeKind | None:
    if not stat.S_ISREG(info.st_mode) or _disallowed_link(
        info, cloud_reparse=cloud_reparse
    ):
        return None
    display = Path(name if name is not None else parts[-1])
    if is_cloud_offline(info):
        return _kind(display, allow_read=False)

    def read_head(path: Path) -> bytes:
        with open_file(
            directory, root, parts, info, cloud_reparse=cloud_reparse
        ) as stream:
            return stream.read(_SAMPLE)

    return _kind(display, read_head)


def _file_version(
    root: Path, parts: tuple[str, ...], info: os.stat_result, fingerprint: str
) -> str:
    digest = hashlib.sha256(os.fsencode(root.joinpath(*parts)))
    digest.update(f":{file_stamp(info)}:{fingerprint}".encode())
    return digest.hexdigest()


@contextmanager
def _report_dataless_read_refusal(name: str) -> Iterator[None]:
    # Report a refused read before the directory scope maps it to a path error.
    try:
        yield
    except OSError as error:
        if dataless_read_refused(error):
            raise _online_only(name) from error
        raise


@contextmanager
def opened_genome(
    guard: PathGuard,
    root_id: str,
    relative: str,
    *,
    allowed_storage: Callable[[Path], bool] | None = None,
    durable: bool = False,
) -> Iterator[tuple[GenomeSelection, BinaryIO]]:
    root, parts = _selection(guard, root_id, relative, durable=durable)
    if not parts:
        raise RequestError(400, "usage", "Choose a supported genome file.")
    if allowed_storage is not None and not allowed_storage(root.joinpath(*parts)):
        raise _denied()
    real_root, parent_parts, _ = _resolve_browse_dir(root, parts[:-1])
    with (
        _browse_directory(real_root, parent_parts) as parent_dir,
        _report_dataless_read_refusal(parts[-1]),
        _resolved_file_in_root(real_root, parent_dir, parent_parts, parts[-1]) as (
            target_dir,
            target_parts,
            info,
            cloud_reparse,
        ),
    ):
        if is_cloud_offline(info):
            raise _online_only(parts[-1])
        target_path = real_root.joinpath(*target_parts)
        if allowed_storage is not None and not allowed_storage(target_path):
            raise _denied()
        kind = _file_kind(
            target_dir,
            real_root,
            target_parts,
            info,
            name=parts[-1],
            cloud_reparse=cloud_reparse,
        )
        if kind is not None:
            with _open_file(
                target_dir,
                real_root,
                target_parts,
                info,
                cloud_reparse=cloud_reparse,
            ) as stream:
                fingerprint = _fingerprint(stream, info)
                path = target_path
                if sys.platform == "win32":
                    # The pinned file supplies the real spelling, not a caller's
                    # case or short-name alias. Case-distinct entries stay distinct.
                    path = path.resolve(strict=True)
                    if not guard.allows(path) or not _same_file(
                        info, path.lstat(), cloud_reparse=cloud_reparse
                    ):
                        raise _changed()
                elif sys.platform == "darwin":
                    supplied = path
                    path = _apple_path(stream.fileno())
                    if not _same_file(
                        info, path.lstat(), cloud_reparse=cloud_reparse
                    ) or not _same_file(
                        info, supplied.lstat(), cloud_reparse=cloud_reparse
                    ):
                        raise _changed()
                stream.seek(0)
                selected = GenomeSelection(
                    root,
                    path,
                    kind,
                    info,
                    fingerprint,
                    _file_version(root, parts, info, fingerprint),
                )
                yield selected, stream
            return
    raise RequestError(400, "usage", "Choose a supported genome file.")


def _resolve_online_only(
    guard: PathGuard, root_id: str, relative: str, *, durable: bool = False
) -> GenomeSelection | None:
    root, parts = _selection(guard, root_id, relative, durable=durable)
    if not parts:
        raise RequestError(400, "usage", "Choose a supported genome file.")
    real_root, parent_parts, _ = _resolve_browse_dir(root, parts[:-1])
    with (
        _browse_directory(real_root, parent_parts) as parent_dir,
        _resolved_file_in_root(real_root, parent_dir, parent_parts, parts[-1]) as (
            _target_dir,
            target_parts,
            info,
            cloud_reparse,
        ),
    ):
        if not is_cloud_offline(info):
            return None
        if not stat.S_ISREG(info.st_mode):
            raise _denied()
        kind = _kind(Path(parts[-1]), allow_read=False)
        if kind is None:
            raise RequestError(400, "usage", "Choose a supported genome file.")
        path = real_root.joinpath(*target_parts)
        if sys.platform == "win32":
            resolved = path.resolve(strict=True)
            if not guard.allows(resolved) or not _same_file(
                info, resolved.lstat(), cloud_reparse=cloud_reparse
            ):
                raise _changed()
            path = resolved
        return GenomeSelection(
            root,
            path,
            kind,
            info,
            fingerprint="",
            file_version="",
            online_only=True,
        )


def genome_selection(
    guard: PathGuard,
    root_id: str,
    relative: str,
    *,
    durable: bool = False,
    allow_online_only: bool = False,
) -> GenomeSelection:
    if allow_online_only:
        offline = _resolve_online_only(guard, root_id, relative, durable=durable)
        if offline is not None:
            return offline
    try:
        with opened_genome(guard, root_id, relative, durable=durable) as (selection, _):
            return selection
    except RequestError as error:
        if allow_online_only and error.code == "file_online_only":
            # Recheck the placeholder without retrying the content open.
            offline = _resolve_online_only(guard, root_id, relative, durable=durable)
            if offline is not None:
                return offline
        raise


@contextmanager
def open_library_resource(root: Path, parts: tuple[str, ...]) -> Iterator[BinaryIO]:
    """Open a known regular resource without following links under its root."""
    with _directory(root, parts[:-1]) as directory:
        info = _entry_info(directory, parts[-1])
        if is_cloud_offline(info):
            raise _online_only(parts[-1])
        cloud_reparse = _verified_cloud_reparse(directory, parts[-1], info)
        if not stat.S_ISREG(info.st_mode) or _disallowed_link(
            info, cloud_reparse=cloud_reparse
        ):
            raise _denied()
        with _open_file(
            directory, root, parts, info, cloud_reparse=cloud_reparse
        ) as stream:
            yield stream


def _browse_file_entry(
    root: Path,
    root_id: str,
    child: tuple[str, ...],
    path: str,
    name: str,
    target_dir: int | Path,
    real_root: Path,
    target_parts: tuple[str, ...],
    info: os.stat_result,
    *,
    online_only: bool,
    all_files: bool,
    cloud_reparse: bool,
    open_file: BrowseFileOpener,
) -> BrowseEntry | None:
    if not stat.S_ISREG(info.st_mode):
        return None
    if all_files:
        return {
            "root": root_id,
            "path": path,
            "name": name,
            "kind": "file",
            "size_bytes": info.st_size,
        }
    if not online_only:
        try:
            kind = _file_kind(
                target_dir,
                real_root,
                target_parts,
                info,
                name=name,
                cloud_reparse=cloud_reparse,
                open_file=open_file,
            )
            if kind is None:
                return None
            with open_file(
                target_dir,
                real_root,
                target_parts,
                info,
                cloud_reparse=cloud_reparse,
            ) as stream:
                fingerprint = _fingerprint(stream, info)
        except OSError as error:
            if not dataless_read_refused(error):
                raise
            online_only = True
        else:
            return {
                "root": root_id,
                "path": path,
                "name": name,
                "kind": kind,
                "file_version": _file_version(root, child, info, fingerprint),
            }
    if online_only and (kind := _kind(Path(name), allow_read=False)):
        return {
            "root": root_id,
            "path": path,
            "name": name,
            "kind": kind,
            "online_only": True,
        }
    return None


@without_dataless_materialization()
def browse(
    guard: PathGuard,
    root_id: str,
    relative: str,
    *,
    all_files: bool = False,
    open_file: BrowseFileOpener = _open_file,
) -> LibraryBrowse:
    if not root_id:
        if relative:
            raise _denied()
        entries: list[BrowseEntry] = [
            {
                "root": _id(root),
                "path": "",
                "name": (
                    PureWindowsPath(str(root)).name
                    if is_unc_share_path(str(root))
                    else root.name
                )
                or "Allowed folder",
                "kind": "directory",
            }
            for root in guard.roots
            if not is_disallowed_root_path(str(root))
        ]
        return {"entries": entries, "truncated": False}
    root, parts = _selection(guard, root_id, relative)
    real_root, resolved_parts, visited = _resolve_browse_dir(root, parts)
    entries = []
    truncated = False
    with (
        _browse_directory(real_root, resolved_parts) as directory,
        os.scandir(directory) as listing,
    ):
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
                item_info = item.stat(follow_symlinks=False)
                item_cloud_reparse = _is_cloud_reparse(item_info)
                info = _entry_info(directory, item.name)
                is_link = _linked(item_info) or _disallowed_link(
                    info, cloud_reparse=item_cloud_reparse
                )
                if is_link:
                    candidate = real_root.joinpath(*resolved_parts, item.name)
                    target = _resolve_intra_root_target(real_root, candidate)
                    if target is None:
                        continue
                    target_parts = target.relative_to(real_root).parts
                    if not target_parts:
                        continue
                    target_info = target.lstat()
                    if stat.S_ISLNK(target_info.st_mode) or _linked(target_info):
                        continue
                    if stat.S_ISDIR(target_info.st_mode):
                        if os.path.normcase(str(target)) in visited:
                            continue
                        entries.append(
                            {
                                "root": root_id,
                                "path": path,
                                "name": item.name,
                                "kind": "directory",
                            }
                        )
                        continue
                    if not stat.S_ISREG(target_info.st_mode):
                        continue
                    with _browse_directory(real_root, target_parts[:-1]) as target_dir:
                        target_entry_info = _entry_info(target_dir, target_parts[-1])
                        target_cloud_reparse = _verified_cloud_reparse(
                            target_dir, target_parts[-1], target_entry_info
                        )
                        if _disallowed_link(
                            target_entry_info, cloud_reparse=target_cloud_reparse
                        ):
                            continue
                        entry = _browse_file_entry(
                            root,
                            root_id,
                            child,
                            path,
                            item.name,
                            target_dir,
                            real_root,
                            target_parts,
                            target_entry_info,
                            online_only=is_cloud_offline(target_info)
                            or is_cloud_offline(target_entry_info),
                            all_files=all_files,
                            cloud_reparse=target_cloud_reparse,
                            open_file=open_file,
                        )
                    if entry is not None:
                        entries.append(entry)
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
                entry = _browse_file_entry(
                    root,
                    root_id,
                    child,
                    path,
                    item.name,
                    directory,
                    real_root,
                    (*resolved_parts, item.name),
                    info,
                    online_only=is_cloud_offline(item_info) or is_cloud_offline(info),
                    all_files=all_files,
                    cloud_reparse=item_cloud_reparse,
                    open_file=open_file,
                )
                if entry is not None:
                    entries.append(entry)
            except (OSError, ValueError, RequestError):
                continue
    entries.sort(
        key=lambda entry: (entry["kind"] != "directory", entry["name"].casefold())
    )
    return {"entries": entries, "truncated": truncated}


def state_dir_in_library_roots(server: Server) -> bool:
    """Return True when the server state directory is inside a genome or browse root."""
    state = canonical_library_scope(
        PathGuard([server.library_registry.path.parent])
    ).roots[0]
    return any(
        canonical_library_scope(guard).allows(state)
        for guard in (server.guard, server.browse_guard)
    )


def require_local_library_edit(
    http: Handler,
    query: dict[str, list[str]],
    *,
    subject: str = "Library edits",
    query_message: str | None = None,
) -> None:
    """Enforce loopback, bearer token, isolated state dir, and empty query for edits."""
    server = http.server
    if not server.loopback:
        raise RequestError(
            403, "library_read_only", f"{subject} require a local server."
        )
    if not server.token:
        raise RequestError(401, "unauthorized", f"{subject} require a server token.")
    if state_dir_in_library_roots(server):
        raise RequestError(
            403,
            "library_read_only",
            f"{subject} need state outside the genome folders.",
        )
    if query:
        raise RequestError(
            400,
            "usage",
            query_message or f"{subject} do not accept query parameters.",
        )
