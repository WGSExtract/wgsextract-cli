"""Windows fallback implementation for person avatar photo operations."""

from __future__ import annotations

import logging
import os
import secrets
import stat
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ._person_photo_common import (
    UPLOAD_STEM,
    AvatarMediaType,
    DetectedPhoto,
    PhotoChangedError,
    assert_real_dir,
    checked_directory,
    checked_photo_name,
    clear_readonly_for_unlink,
    detected_photo,
    eligible_photo_rank,
    has_reparse_ancestor,
    is_linked,
    is_openable_photo_stat,
    is_regular_photo_stat,
    is_swap_errno,
    is_upload_photo_name,
    matches_detected_photo,
    should_unlink_upload,
    sniff_open_fd,
    verify_uploaded_photo_active,
    write_fd_all,
)

_LOGGER = logging.getLogger("wgsextract_cli.core.person_photo")


def _validate_windows_dir(
    folder: Path, allowed: Callable[[Path], bool] | None
) -> tuple[Path, os.stat_result]:
    if not checked_directory(folder, allowed) or has_reparse_ancestor(folder):
        raise PermissionError("Person folder is not accessible or not allowed.")
    real_folder = Path(os.path.realpath(folder))
    if (allowed is not None and not allowed(real_folder)) or has_reparse_ancestor(
        real_folder
    ):
        raise PermissionError("Person folder is not accessible or not allowed.")
    folder_stat = assert_real_dir(folder)
    expected_stat = assert_real_dir(real_folder)
    if not os.path.samestat(folder_stat, expected_stat):
        raise PermissionError("Person folder is not accessible or not allowed.")
    return real_folder, expected_stat


def _revalidate_windows_dir(
    folder: Path,
    expected_real: Path,
    expected_stat: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> None:
    real_folder, current_stat = _validate_windows_dir(folder, allowed)
    if real_folder != expected_real or not os.path.samestat(
        current_stat, expected_stat
    ):
        raise PermissionError("Person folder changed during photo operation.")


def _windows_read_flags() -> int:
    return (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )


def _open_windows_candidate_fd(candidate: Path) -> int:
    linfo = candidate.lstat()
    if not is_openable_photo_stat(linfo):
        raise PhotoChangedError("Person photo changed while opening.")
    try:
        return os.open(candidate, _windows_read_flags())
    except FileNotFoundError:
        raise
    except OSError as exc:
        if is_swap_errno(exc.errno):
            raise PhotoChangedError("Person photo changed while opening.") from None
        raise


def _try_cleanup_windows_candidate(
    candidate: Path,
    name: str,
    target_stat: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> OSError | None:
    try:
        info = candidate.lstat()
        if not should_unlink_upload(info, target_stat):
            return None
        if allowed is not None and not allowed(candidate):
            return None
        candidate.unlink()
    except FileNotFoundError:
        return None
    except OSError as exc:
        _LOGGER.warning(
            "Could not remove previous person photo %r after upload: %s",
            name,
            exc.strerror or exc,
        )
        return exc
    return None


def _cleanup_uploads_windows(
    folder: Path,
    real_folder: Path,
    expected_stat: os.stat_result,
    target_name: str,
    target_stat: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> OSError | None:
    try:
        with os.scandir(real_folder) as listing:
            names = [entry.name for entry in listing]
    except OSError as exc:
        _LOGGER.warning(
            "Could not list previous person photos during cleanup: %s",
            exc.strerror or exc,
        )
        return exc
    cleanup_error: OSError | None = None
    for name in names:
        if name == target_name or not is_upload_photo_name(name):
            continue
        try:
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            err = _try_cleanup_windows_candidate(
                real_folder / name, name, target_stat, allowed
            )
            if err is not None and cleanup_error is None:
                cleanup_error = err
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        except (OSError, PermissionError) as exc:
            _LOGGER.warning(
                "Stopped person photo cleanup because folder changed: %s",
                exc.strerror or exc,
            )
            return cleanup_error or exc
    return cleanup_error


def _check_windows_write_target(
    folder: Path,
    real_folder: Path,
    target_name: str,
    allowed: Callable[[Path], bool] | None,
) -> tuple[Path, os.stat_result | None]:
    target = real_folder / target_name
    if target.parent != real_folder or (
        allowed is not None
        and (not allowed(folder / target_name) or not allowed(target))
    ):
        raise PermissionError("Photo destination is outside allowed folders.")
    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (
        is_linked(existing) or not stat.S_ISREG(existing.st_mode)
    ):
        raise PermissionError("Refusing to replace a non-regular file or symlink.")
    return target, existing


def write_person_photo_windows(
    folder: Path,
    data: bytes,
    media_type: AvatarMediaType,
    target_name: str,
    allowed: Callable[[Path], bool] | None,
) -> DetectedPhoto:
    # Python's Windows os.open/os.replace/os.unlink lack dir_fd support, so a narrow
    # TOCTOU window remains if an ancestor is renamed to a reparse point between
    # validation and the syscall; re-validating every component before and after each
    # step and rejecting reparse points mitigates this as far as portable APIs allow.
    real_folder, expected_stat = _validate_windows_dir(folder, allowed)
    target, existing = _check_windows_write_target(
        folder, real_folder, target_name, allowed
    )
    existing_mode = (
        stat.S_IMODE(existing.st_mode) & 0o777
        if existing is not None and sys.platform != "win32"
        else None
    )
    create_mode = 0o666 if existing_mode is None else existing_mode
    tmp = real_folder / f".{UPLOAD_STEM}.{secrets.token_hex(8)}.tmp"
    if allowed is not None and not allowed(tmp):
        raise PermissionError("Temporary photo path is outside allowed folders.")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    fd = os.open(tmp, flags, create_mode)
    try:
        write_fd_all(fd, data, mode=existing_mode)
        if existing_mode is not None and not hasattr(os, "fchmod"):
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            os.chmod(tmp, existing_mode)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        os.replace(tmp, target)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    except BaseException:
        try:
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            clear_readonly_for_unlink(tmp)
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    target_stat = target.lstat()
    if is_linked(target_stat) or not stat.S_ISREG(target_stat.st_mode):
        raise PermissionError("Person photo changed during upload.")
    saved = detected_photo(folder, target_name, media_type, target_stat, removable=True)
    cleanup_error = _cleanup_uploads_windows(
        folder, real_folder, expected_stat, target_name, target_stat, allowed
    )
    verify_uploaded_photo_active(
        cleanup_error,
        saved,
        lambda: _detect_in_pinned_dir_windows(
            folder, real_folder, expected_stat, (), allowed, revalidate=True
        ),
    )
    return saved


def remove_person_photo_windows(
    folder: Path,
    allowed: Callable[[Path], bool] | None,
) -> bool:
    # Same residual Windows TOCTOU caveat as write_person_photo_windows: no dir_fd
    # for unlink on Windows, so every component is re-validated before and after each
    # unlink and any reparse point is refused.
    real_folder, expected_stat = _validate_windows_dir(folder, allowed)
    removed = False
    with os.scandir(real_folder) as listing:
        names = [entry.name for entry in listing]
    for name in names:
        if not is_upload_photo_name(name):
            continue
        candidate = real_folder / name
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if is_linked(info) or not stat.S_ISREG(info.st_mode):
            continue
        if allowed is not None and not allowed(candidate):
            continue
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        removed = True
    return removed


def _verify_windows_opened_stat(
    folder: Path,
    real_folder: Path,
    expected_stat: os.stat_result,
    candidate: Path,
    info: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> bool:
    _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    post_linfo = candidate.lstat()
    return is_openable_photo_stat(post_linfo) and os.path.samestat(info, post_linfo)


def _sniff_regular_file_windows(
    folder: Path,
    real_folder: Path,
    expected_stat: os.stat_result,
    name: str,
    allowed: Callable[[Path], bool] | None,
) -> tuple[AvatarMediaType, os.stat_result] | None:
    candidate = real_folder / name
    try:
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        fd = _open_windows_candidate_fd(candidate)
    except (OSError, PermissionError):
        return None
    try:
        sniffed = sniff_open_fd(fd)
        if sniffed is None:
            return None
        media_type, info = sniffed
        if not _verify_windows_opened_stat(
            folder, real_folder, expected_stat, candidate, info, allowed
        ):
            return None
        return media_type, info
    except (OSError, PermissionError):
        return None
    finally:
        os.close(fd)


def _detect_in_pinned_dir_windows(
    folder: Path,
    real_folder: Path,
    expected_stat: os.stat_result,
    person_keys: tuple[str, ...],
    allowed: Callable[[Path], bool] | None,
    *,
    revalidate: bool = False,
) -> DetectedPhoto | None:
    if revalidate:
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    candidates: list[tuple[tuple[int, int], int, str, str]] = []
    with os.scandir(real_folder) as listing:
        for entry in listing:
            name = entry.name
            rank = eligible_photo_rank(name, person_keys)
            if rank is None:
                continue
            try:
                info = (real_folder / name).lstat()
            except OSError:
                continue
            if not is_regular_photo_stat(info):
                continue
            if allowed is not None and (
                not allowed(folder / name) or not allowed(real_folder / name)
            ):
                continue
            mtime_key = -info.st_mtime_ns if rank[0] == 0 else 0
            candidates.append((rank, mtime_key, name.casefold(), name))

    candidates.sort()
    for rank, _, _, name in candidates:
        sniffed = _sniff_regular_file_windows(
            folder, real_folder, expected_stat, name, allowed
        )
        if sniffed is not None:
            media_type, info = sniffed
            return detected_photo(
                folder, name, media_type, info, removable=rank[0] == 0
            )
    return None


def detect_person_photo_windows(
    folder: Path,
    person_keys: tuple[str, ...],
    allowed: Callable[[Path], bool] | None,
) -> DetectedPhoto | None:
    try:
        real_folder, expected_stat = _validate_windows_dir(folder, allowed)
        return _detect_in_pinned_dir_windows(
            folder, real_folder, expected_stat, person_keys, allowed
        )
    except (OSError, PermissionError):
        return None


@contextmanager
def open_person_photo_windows(
    folder: Path,
    detected: DetectedPhoto,
    allowed: Callable[[Path], bool] | None,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    name = checked_photo_name(folder, detected)
    real_folder, expected_stat = _validate_windows_dir(folder, allowed)
    candidate = real_folder / name
    if candidate.parent != real_folder or (
        allowed is not None and (not allowed(folder / name) or not allowed(candidate))
    ):
        raise PermissionError("Person photo is outside allowed folders.")
    _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    fd = _open_windows_candidate_fd(candidate)
    file: BinaryIO | None = None
    try:
        info = os.fstat(fd)
        if not _verify_windows_opened_stat(
            folder, real_folder, expected_stat, candidate, info, allowed
        ) or not matches_detected_photo(info, detected):
            raise PhotoChangedError("Person photo changed while opening.")
        file = os.fdopen(fd, "rb")
        fd = -1
    except BaseException:
        if file is not None:
            file.close()
        elif fd >= 0:
            os.close(fd)
        raise
    try:
        yield file, info
    finally:
        file.close()
