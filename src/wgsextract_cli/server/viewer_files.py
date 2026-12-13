"""Read-only guarded byte ranges, streamed without whole-file buffering."""

from __future__ import annotations

import os
import re
import stat
import sys
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.dataless_io import without_dataless_materialization
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_cloud_offline_path,
    online_only_message,
)
from wgsextract_cli.policy import load_default_policy

from .operations import PathGuard, RequestError

if sys.platform == "win32":
    from wgsextract_cli.core.windows_no_reparse import (
        open_windows_viewer,
        windows_directory,
    )

    from .operations import is_network_path

_VIEWER_LIMITS = load_default_policy().limits.viewer
MAX_FALLBACK_BYTES = _VIEWER_LIMITS.max_fallback_bytes
MAX_CLOSED_RANGE_BYTES = _VIEWER_LIMITS.max_closed_range_bytes
CHUNK_BYTES = 64 * 1024


def safe_viewer_reads() -> bool:
    return sys.platform == "win32" or (
        os.open in os.supports_dir_fd
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and hasattr(os, "O_NONBLOCK")
    )


@contextmanager
def open_viewer_file(
    value: str,
    guard: PathGuard,
    *,
    share_write: bool = False,
    share_delete: bool = False,
    permission_error: tuple[int, str] = (403, "path_not_allowed"),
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
            value,
            guard,
            share_write=share_write,
            share_delete=share_delete,
            permission_error=permission_error,
        )
    else:
        opener = _open_posix_viewer(value, guard, permission_error=permission_error)
    with opener as file:
        yield file


@contextmanager
def open_viewer_directory(
    value: str,
    guard: PathGuard,
    *,
    pin: bool = True,
) -> Iterator[int | Path]:
    """Open an allowed directory safely without following symlinks or reparse links.

    Yields a pinned ``dir_fd`` on POSIX or the pinned directory ``Path`` on Windows.
    """
    if not safe_viewer_reads() or (
        sys.platform != "win32" and os.scandir not in os.supports_fd
    ):
        raise RequestError(
            503,
            "viewer_unavailable",
            "This platform lacks safe directory-relative opens; viewer access is unavailable.",
        )
    if "\0" in value or ".." in re.split(r"[\\/]", value):
        raise RequestError(403, "path_not_allowed", "Viewer traversal is refused.")
    if sys.platform == "win32":
        opener = _open_windows_directory(value, guard, pin=pin)
    else:
        opener = _open_posix_directory(value, guard)
    with opener as directory:
        yield directory


def _windows_open_error(
    error: OSError | ValueError, permission_error: tuple[int, str]
) -> RequestError:
    """Map a Windows native viewer open error without masking sharing violations."""
    # Windows maps ERROR_SHARING_VIOLATION (32) to PermissionError,
    # so check winerror before the generic PermissionError branch.
    if getattr(error, "winerror", None) == 32:  # ERROR_SHARING_VIOLATION
        return RequestError(
            409,
            "file_changed",
            "Viewer file is busy; close writers and retry.",
        )
    if isinstance(error, PermissionError):
        status, code = permission_error
        return RequestError(
            status, code, f"Viewer file cannot be opened safely: {error}"
        )
    return RequestError(403, "path_not_allowed", "Viewer file cannot be opened safely.")


if sys.platform == "win32":

    def _match_windows_root(value: str, guard: PathGuard) -> tuple[Path, Path]:
        expanded = os.path.expanduser(value)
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
            if not is_network_path(str(r)) and path.is_relative_to(r)
        ]
        # Case-sensitive NTFS folders can hold roots that differ only by case.
        exact = [r for r in matches if path.parts[: len(r.parts)] == r.parts]
        folded = {str(r).casefold() for r in matches}
        if exact:
            root = exact[0]
        elif matches and len(folded) == len(matches):
            root = matches[0]
        else:
            raise RequestError(
                403, "path_not_allowed", "Viewer path is outside allowed roots."
            )
        return root, path

    @contextmanager
    def _open_windows_directory(
        value: str, guard: PathGuard, *, pin: bool
    ) -> Iterator[Path]:
        root, path = _match_windows_root(value, guard)
        with ExitStack() as stack:
            try:
                stack.enter_context(
                    windows_directory(root, path.relative_to(root).parts, pin=pin)
                )
            except RequestError:
                raise
            except FileNotFoundError:
                raise RequestError(
                    404, "not_found", "Viewer directory does not exist."
                ) from None
            except (OSError, ValueError) as error:
                if getattr(error, "winerror", None) == 32:  # ERROR_SHARING_VIOLATION
                    raise RequestError(
                        409,
                        "file_changed",
                        "Viewer directory is busy; close writers and retry.",
                    ) from None
                raise RequestError(
                    403,
                    "path_not_allowed",
                    "Viewer directory cannot be opened safely.",
                ) from None
            yield path

    @contextmanager
    def _open_windows_viewer(
        value: str,
        guard: PathGuard,
        *,
        share_write: bool,
        share_delete: bool,
        permission_error: tuple[int, str],
    ) -> Iterator[BinaryIO]:
        root, path = _match_windows_root(value, guard)
        if is_cloud_offline_path(path, follow_symlinks=False):
            raise RequestError(409, "file_online_only", online_only_message(path))
        with ExitStack() as stack:
            try:
                file = stack.enter_context(
                    open_windows_viewer(
                        root,
                        path.relative_to(root).parts,
                        share_write=share_write,
                        share_delete=share_delete,
                    )
                )
                if is_cloud_offline(os.fstat(file.fileno())):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    )
            except RequestError:
                raise
            except FileNotFoundError:
                raise RequestError(
                    404, "not_found", "Viewer file does not exist."
                ) from None
            except (OSError, ValueError) as error:
                raise _windows_open_error(error, permission_error) from None
            yield file


@contextmanager
def _open_posix_directory(value: str, guard: PathGuard) -> Iterator[int]:
    if sys.platform == "win32":
        raise NotImplementedError("POSIX directory-relative opens are unavailable.")
    guard.check_path("path", value)
    path = Path(value).expanduser()
    try:
        canonical = path.resolve(strict=True)
    except (OSError, ValueError):
        raise RequestError(
            404, "not_found", "Viewer directory does not exist."
        ) from None
    root = next((r for r in guard.roots if canonical.is_relative_to(r)), None)
    if root is None:
        raise RequestError(
            403, "path_not_allowed", "Viewer path is outside allowed roots."
        )
    descriptor = -1
    try:
        try:
            descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            for part in canonical.relative_to(root).parts:
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                    dir_fd=descriptor,
                )
                previous = descriptor
                descriptor = child
                os.close(previous)
            finfo = os.fstat(descriptor)
            if not stat.S_ISDIR(finfo.st_mode):
                raise RequestError(
                    409, "file_changed", "Viewer directory changed; open it again."
                )
            guard.check_path("path", path)
            if not os.path.samestat(finfo, canonical.lstat()):
                raise RequestError(
                    409, "file_changed", "Viewer directory changed; open it again."
                )
        except RequestError:
            raise
        except NotADirectoryError:
            raise RequestError(
                409, "file_changed", "Viewer directory changed; open it again."
            ) from None
        except (OSError, ValueError):
            raise RequestError(
                403, "path_not_allowed", "Viewer directory cannot be opened safely."
            ) from None
        yield descriptor
    finally:
        if descriptor >= 0:
            os.close(descriptor)


@contextmanager
def _open_posix_viewer(
    value: str,
    guard: PathGuard,
    *,
    permission_error: tuple[int, str] = (403, "path_not_allowed"),
) -> Iterator[BinaryIO]:
    if sys.platform == "win32":
        raise NotImplementedError("POSIX directory-relative opens are unavailable.")
    guard.check_path("path", value)
    path = Path(value).expanduser()
    try:
        canonical = path.resolve(strict=True)
    except (OSError, ValueError):
        raise RequestError(404, "not_found", "Viewer file does not exist.") from None
    root = next((r for r in guard.roots if canonical.is_relative_to(r)), None)
    if root is None:
        raise RequestError(
            403, "path_not_allowed", "Viewer path is outside allowed roots."
        )
    if is_cloud_offline_path(canonical, follow_symlinks=False):
        raise RequestError(409, "file_online_only", online_only_message(path))
    descriptor = -1
    file_descriptor = -1
    file: BinaryIO | None = None
    with without_dataless_materialization():
        try:
            try:
                # Pin each directory: a concurrent rename or symlink retarget cannot
                # redirect the final open outside the configured root.
                descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                parts = canonical.relative_to(root).parts
                for part in parts[:-1]:
                    child = os.open(
                        part,
                        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                        dir_fd=descriptor,
                    )
                    previous = descriptor
                    descriptor = child
                    os.close(previous)
                try:
                    file_descriptor = os.open(
                        parts[-1] if parts else ".",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=descriptor,
                    )
                except PermissionError as error:
                    status, code = permission_error
                    raise RequestError(
                        status, code, f"Can't read {path}: {error}"
                    ) from None
                finfo = os.fstat(file_descriptor)
                if is_cloud_offline(finfo):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    )
                if not stat.S_ISREG(finfo.st_mode):
                    raise RequestError(
                        403, "not_regular", "Viewer paths must be regular files."
                    )
                file = os.fdopen(file_descriptor, "rb")
                file_descriptor = -1
                guard.check_path("path", path)
                if not os.path.samestat(finfo, canonical.lstat()):
                    raise RequestError(
                        409, "file_changed", "Viewer file changed; open it again."
                    )
            except RequestError:
                raise
            except (OSError, ValueError) as error:
                if isinstance(error, OSError) and dataless_read_refused(error):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                raise RequestError(
                    403, "path_not_allowed", "Viewer file cannot be opened safely."
                ) from None
            try:
                yield file
            except OSError as error:
                if dataless_read_refused(error):
                    raise RequestError(
                        409, "file_online_only", online_only_message(path)
                    ) from None
                raise
        finally:
            try:
                if file is not None:
                    file.close()
            finally:
                try:
                    if file_descriptor >= 0:
                        os.close(file_descriptor)
                finally:
                    if descriptor >= 0:
                        os.close(descriptor)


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
