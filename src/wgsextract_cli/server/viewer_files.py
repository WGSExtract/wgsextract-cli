"""Read-only guarded byte ranges, streamed without whole-file buffering."""

from __future__ import annotations

import errno
import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.dataless_io import (
    OnlineOnlyError,
    without_dataless_materialization,
)
from wgsextract_cli.core.folder_scope import (
    is_device_path,
    is_disallowed_root_path,
    is_network_path,
    open_resolved_dir_in_root,
    open_resolved_leaf_in_root,
    path_in_root,
    supports_safe_dir_fd_links,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_reparse_link,
    online_only_message,
)

from .operations import PathGuard, RequestError

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import open_windows_viewer

MAX_FALLBACK_BYTES = 32 * 1024 * 1024
MAX_CLOSED_RANGE_BYTES = 64 * 1024 * 1024
CHUNK_BYTES = 64 * 1024


def safe_viewer_reads() -> bool:
    return sys.platform == "win32" or (
        supports_safe_dir_fd_links() and hasattr(os, "O_NONBLOCK")
    )


@contextmanager
def open_viewer_file(
    value: str,
    guard: PathGuard,
    *,
    share_write: bool = False,
    share_delete: bool = False,
) -> Iterator[BinaryIO]:
    if not safe_viewer_reads():
        raise RequestError(
            503,
            "viewer_unavailable",
            "This platform lacks safe directory-relative file opens; viewer files are unavailable.",
        )
    if "\0" in value or ".." in re.split(r"[\\/]", value):
        raise RequestError(403, "path_not_allowed", "Viewer traversal is refused.")
    if sys.platform == "win32":
        opener = _open_windows_viewer(
            value, guard, share_write=share_write, share_delete=share_delete
        )
    else:
        opener = _open_posix_viewer(value, guard)
    with opener as file:
        yield file


if sys.platform == "win32":

    def _same_windows_root(path: Path, candidate_root: Path) -> bool:
        """Verify ``path``'s root prefix names the same real directory as ``candidate_root``."""
        supplied = Path(*path.parts[: len(candidate_root.parts)])
        try:
            info = supplied.lstat()
            if is_reparse_link(info) or not stat.S_ISDIR(info.st_mode):
                return False
            if not os.path.samefile(supplied, candidate_root):
                return False
            resolved = os.path.realpath(supplied, strict=True)
        except OSError:
            return False
        return path_in_root(resolved, candidate_root, pathmod=os.path)

    @contextmanager
    def _open_windows_viewer(
        value: str, guard: PathGuard, *, share_write: bool, share_delete: bool
    ) -> Iterator[BinaryIO]:
        expanded = os.path.expanduser(value)
        if is_device_path(value) or is_device_path(expanded):
            raise RequestError(
                403, "path_not_allowed", "Viewer device paths are refused."
            )
        # Windows lacks handle-pinned no-reparse opens with viewer sharing
        # restrictions on SMB/UNC shares, so viewer network paths fail closed.
        if is_network_path(value) or is_network_path(expanded):
            raise RequestError(
                403, "path_not_allowed", "Viewer network paths are refused."
            )
        path = Path(expanded)
        if not path.is_absolute():
            raise RequestError(400, "usage", "Viewer paths must be absolute.")
        matches = [
            r
            for r in guard.roots
            if not is_disallowed_root_path(str(r))
            and not is_network_path(str(r))
            and path.is_relative_to(r)
        ]
        # Case-sensitive NTFS folders can hold siblings that differ only by case.
        exact = [r for r in matches if path.parts[: len(r.parts)] == r.parts]
        folded = {str(r).casefold() for r in matches}
        if exact:
            root = exact[0]
        elif (
            matches
            and len(folded) == len(matches)
            and _same_windows_root(path, matches[0])
        ):
            root = matches[0]
        else:
            raise RequestError(
                403, "path_not_allowed", "Viewer path is outside allowed roots."
            )
        with ExitStack() as stack:
            try:
                file = stack.enter_context(
                    open_windows_viewer(
                        root,
                        path.relative_to(root).parts,
                        share_write=share_write,
                        share_delete=share_delete,
                        check_offline=True,
                    )
                )
            except OnlineOnlyError:
                raise RequestError(
                    409, "file_online_only", online_only_message(path.name)
                ) from None
            except FileNotFoundError:
                raise RequestError(
                    404, "not_found", "Viewer file does not exist."
                ) from None
            except (OSError, ValueError) as error:
                if getattr(error, "winerror", None) == 32:  # ERROR_SHARING_VIOLATION
                    raise RequestError(
                        409,
                        "file_changed",
                        "Viewer file is busy; close writers and retry.",
                    ) from None
                raise RequestError(
                    403, "path_not_allowed", "Viewer file cannot be opened safely."
                ) from None
            yield file


@contextmanager
def _open_posix_viewer(value: str, guard: PathGuard) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        raise NotImplementedError("POSIX directory-relative opens are unavailable.")
    guard.check_path("path", value)
    expanded = os.path.expanduser(value)
    lex = guard._lexical(expanded)
    matched = guard._match_lexical_root(lex, guard._lexical_roots)
    if matched is None:
        raise RequestError(
            403, "path_not_allowed", "Viewer path is outside allowed roots."
        )
    matched_lex, rel_parts = matched
    root = Path(guard._lexical_to_real[matched_lex])
    if not rel_parts:
        raise RequestError(403, "not_regular", "Viewer paths must be regular files.")
    file_descriptor = -1
    file: BinaryIO | None = None
    try:
        try:
            with (
                without_dataless_materialization(),
                open_resolved_dir_in_root(root, rel_parts[:-1]) as (
                    parent_fd,
                    parent_parts,
                    _visited,
                ),
                open_resolved_leaf_in_root(
                    root, parent_fd, parent_parts, rel_parts[-1]
                ) as (target_dir_fd, target_parts, leaf_info),
            ):
                if not target_parts:
                    raise RequestError(
                        403, "not_regular", "Viewer paths must be regular files."
                    )
                leaf = target_parts[-1]
                if stat.S_ISLNK(leaf_info.st_mode):
                    raise RequestError(
                        403,
                        "path_not_allowed",
                        "Viewer file cannot be opened safely.",
                    )
                if not stat.S_ISREG(leaf_info.st_mode):
                    raise RequestError(
                        403, "not_regular", "Viewer paths must be regular files."
                    )
                if is_cloud_offline(leaf_info):
                    raise RequestError(
                        409, "file_online_only", online_only_message(leaf)
                    )
                file_descriptor = os.open(
                    leaf,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=target_dir_fd,
                )
                finfo = os.fstat(file_descriptor)
                if not stat.S_ISREG(finfo.st_mode):
                    raise RequestError(
                        403, "not_regular", "Viewer paths must be regular files."
                    )
                if is_cloud_offline(finfo):
                    raise RequestError(
                        409, "file_online_only", online_only_message(leaf)
                    )
                if not os.path.samestat(leaf_info, finfo):
                    raise RequestError(
                        409, "file_changed", "Viewer file changed; open it again."
                    )
                file = os.fdopen(file_descriptor, "rb")
                file_descriptor = -1
        except RequestError:
            raise
        except FileNotFoundError:
            raise RequestError(
                404, "not_found", "Viewer file does not exist."
            ) from None
        except OSError as error:
            if dataless_read_refused(error):
                raise RequestError(
                    409, "file_online_only", online_only_message(rel_parts[-1])
                ) from None
            if error.errno == errno.ENOENT:
                raise RequestError(
                    404, "not_found", "Viewer file does not exist."
                ) from None
            raise RequestError(
                403, "path_not_allowed", "Viewer file cannot be opened safely."
            ) from None
        except ValueError:
            raise RequestError(
                403, "path_not_allowed", "Viewer file cannot be opened safely."
            ) from None
        yield file
    finally:
        try:
            if file is not None:
                file.close()
        finally:
            if file_descriptor >= 0:
                os.close(file_descriptor)


def byte_range(
    header: str | None, size: int, *, bodyless: bool = False, unlimited: bool = False
) -> tuple[int, int, bool] | None:
    """Bound ranged bodies; a HEAD can report a file or range of any size."""
    if not header:
        return (
            (0, size - 1, False)
            if bodyless or unlimited or size <= MAX_FALLBACK_BYTES
            else None
        )
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header)
    if not match or not any(match.groups()) or size == 0:
        return None
    first, last = (int(v) if v else None for v in match.groups())
    start = first if first is not None else max(0, size - (last or 0))
    end = (
        size - 1
        if first is None
        else min(size - 1, last if last is not None else size - 1)
    )
    explicit = first is not None and last is not None
    maximum = MAX_CLOSED_RANGE_BYTES if explicit else MAX_FALLBACK_BYTES
    if (
        start > end
        or start >= size
        or (not (bodyless or unlimited) and end - start + 1 > maximum)
    ):
        return None
    return start, end, True
