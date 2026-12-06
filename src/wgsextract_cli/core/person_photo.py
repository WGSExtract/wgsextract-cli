"""Person avatar photo detection, content sniffing, and safe local storage."""

from __future__ import annotations

import logging
import os
import secrets
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from ._person_photo_common import (
    ALLOWED_EXTENSIONS as ALLOWED_EXTENSIONS,
)
from ._person_photo_common import (
    GENERIC_STEMS as GENERIC_STEMS,
)
from ._person_photo_common import (
    MAX_PHOTO_BYTES as MAX_PHOTO_BYTES,
)
from ._person_photo_common import (
    MEDIA_TYPE_EXTENSION as MEDIA_TYPE_EXTENSION,
)
from ._person_photo_common import (
    SNIFF_BYTES as SNIFF_BYTES,
)
from ._person_photo_common import (
    UPLOAD_STEM as UPLOAD_STEM,
)
from ._person_photo_common import (
    AvatarMediaType as AvatarMediaType,
)
from ._person_photo_common import (
    DetectedPhoto as DetectedPhoto,
)
from ._person_photo_common import (
    PersonPhotoWire as PersonPhotoWire,
)
from ._person_photo_common import (
    PhotoChangedError as PhotoChangedError,
)
from ._person_photo_common import (
    assert_real_dir as _assert_real_dir,
)
from ._person_photo_common import (
    checked_directory as _checked_directory,
)
from ._person_photo_common import (
    checked_photo_name as _checked_photo_name,
)
from ._person_photo_common import (
    clear_readonly_for_unlink as _clear_readonly_for_unlink,
)
from ._person_photo_common import (
    detected_photo as _detected_photo,
)
from ._person_photo_common import (
    eligible_photo_rank as _eligible_photo_rank,
)
from ._person_photo_common import (
    has_reparse_ancestor as _has_reparse_ancestor,
)
from ._person_photo_common import (
    is_linked as is_linked,
)
from ._person_photo_common import (
    is_openable_photo_stat as _is_openable_photo_stat,
)
from ._person_photo_common import (
    is_regular_photo_stat as _is_regular_photo_stat,
)
from ._person_photo_common import (
    is_swap_errno as _is_swap_errno,
)
from ._person_photo_common import (
    is_upload_photo_name as is_upload_photo_name,
)
from ._person_photo_common import (
    matches_detected_photo as _matches_detected_photo,
)
from ._person_photo_common import (
    person_name_keys as _person_name_keys,
)
from ._person_photo_common import (
    photo_etag as photo_etag,
)
from ._person_photo_common import (
    should_unlink_upload as _should_unlink_upload,
)
from ._person_photo_common import (
    sniff_image_type as sniff_image_type,
)
from ._person_photo_common import (
    sniff_open_fd as _sniff_open_fd,
)
from ._person_photo_common import (
    verify_uploaded_photo_active as _verify_uploaded_photo_active,
)
from ._person_photo_common import (
    write_fd_all as _write_fd_all,
)

_LOGGER = logging.getLogger(__name__)
_FOLDER_LOCKS_GUARD = threading.Lock()
_FOLDER_LOCKS: dict[str, tuple[threading.Lock, int]] = {}


@contextmanager
def _person_folder_lock(folder: Path) -> Iterator[None]:
    """Serialize photo writes and removals per canonical folder in-process.

    Concurrent writers from separate OS processes are not coordinated by this lock.
    """
    key = os.path.normcase(os.path.realpath(folder))
    with _FOLDER_LOCKS_GUARD:
        lock, refs = _FOLDER_LOCKS.get(key, (threading.Lock(), 0))
        _FOLDER_LOCKS[key] = (lock, refs + 1)
    lock.acquire()
    try:
        yield
    finally:
        lock.release()
        with _FOLDER_LOCKS_GUARD:
            cur_lock, cur_refs = _FOLDER_LOCKS[key]
            if cur_refs <= 1:
                del _FOLDER_LOCKS[key]
            else:
                _FOLDER_LOCKS[key] = (cur_lock, cur_refs - 1)


def _validate_windows_dir(
    folder: Path, allowed: Callable[[Path], bool] | None
) -> tuple[Path, os.stat_result]:
    if not _checked_directory(folder, allowed) or _has_reparse_ancestor(folder):
        raise PermissionError("Person folder is not accessible or not allowed.")
    real_folder = Path(os.path.realpath(folder))
    if (allowed is not None and not allowed(real_folder)) or _has_reparse_ancestor(
        real_folder
    ):
        raise PermissionError("Person folder is not accessible or not allowed.")
    folder_stat = _assert_real_dir(folder)
    expected_stat = _assert_real_dir(real_folder)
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
    if not _is_openable_photo_stat(linfo):
        raise PhotoChangedError("Person photo changed while opening.")
    try:
        return os.open(candidate, _windows_read_flags())
    except FileNotFoundError:
        raise
    except OSError as exc:
        if _is_swap_errno(exc.errno):
            raise PhotoChangedError("Person photo changed while opening.") from None
        raise


if sys.platform != "win32":
    _SUPPORTS_POSIX_DIR_FD = (
        os.open in os.supports_dir_fd
        and os.rename in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.scandir in os.supports_fd
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
    )

    def _verify_pinned_dir_fd(
        dir_fd: int,
        folder: Path,
        real_folder: Path,
        real_stat: os.stat_result,
        allowed: Callable[[Path], bool] | None,
    ) -> None:
        try:
            fd_stat = os.fstat(dir_fd)
            post_real = Path(os.path.realpath(folder))
            post_stat = _assert_real_dir(post_real)
        except OSError:
            raise PermissionError(
                "Person folder is not accessible or not allowed."
            ) from None
        if (
            not stat.S_ISDIR(fd_stat.st_mode)
            or not os.path.samestat(fd_stat, real_stat)
            or post_real != real_folder
            or (allowed is not None and not allowed(post_real))
            or not os.path.samestat(fd_stat, post_stat)
        ):
            raise PermissionError("Person folder changed while opening.")

    @contextmanager
    def _open_pinned_dir(
        folder: Path, allowed: Callable[[Path], bool] | None
    ) -> Iterator[tuple[int, Path]]:
        if not _checked_directory(folder, allowed):
            raise PermissionError("Person folder is not accessible or not allowed.")
        real_folder = Path(os.path.realpath(folder))
        if allowed is not None and not allowed(real_folder):
            raise PermissionError("Person folder is not accessible or not allowed.")
        lstat_before = _assert_real_dir(folder)
        real_stat = _assert_real_dir(real_folder)
        if not os.path.samestat(lstat_before, real_stat):
            raise PermissionError("Person folder is not accessible or not allowed.")
        try:
            dir_fd = os.open(real_folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise PermissionError(
                "Person folder is not accessible or not allowed."
            ) from None
        try:
            _verify_pinned_dir_fd(dir_fd, folder, real_folder, real_stat, allowed)
            yield dir_fd, real_folder
        finally:
            os.close(dir_fd)

    def _list_dir_fd(dir_fd: int) -> list[str]:
        list_fd = os.open(".", os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
        try:
            with os.scandir(list_fd) as listing:
                return [entry.name for entry in listing]
        finally:
            os.close(list_fd)

    def _sniff_regular_file_posix(
        dir_fd: int, name: str
    ) -> tuple[AvatarMediaType, os.stat_result] | None:
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(name, flags, dir_fd=dir_fd)
        except OSError:
            return None
        try:
            return _sniff_open_fd(fd)
        finally:
            os.close(fd)

    def _detect_in_pinned_dir_posix(
        dir_fd: int,
        folder: Path,
        person_keys: tuple[str, ...],
        allowed: Callable[[Path], bool] | None,
    ) -> DetectedPhoto | None:
        candidates: list[tuple[tuple[int, int], int, str, str]] = []
        for name in _list_dir_fd(dir_fd):
            rank = _eligible_photo_rank(name, person_keys)
            if rank is None:
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if not _is_regular_photo_stat(info):
                continue
            if allowed is not None and not allowed(folder / name):
                continue
            mtime_key = -info.st_mtime_ns if rank[0] == 0 else 0
            candidates.append((rank, mtime_key, name.casefold(), name))
        candidates.sort()
        for rank, _, _, name in candidates:
            sniffed = _sniff_regular_file_posix(dir_fd, name)
            if sniffed is not None:
                media_type, info = sniffed
                return _detected_photo(
                    folder, name, media_type, info, removable=rank[0] == 0
                )
        return None

    def _detect_person_photo_posix(
        folder: Path,
        person_keys: tuple[str, ...],
        allowed: Callable[[Path], bool] | None,
    ) -> DetectedPhoto | None:
        try:
            with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
                return _detect_in_pinned_dir_posix(dir_fd, folder, person_keys, allowed)
        except (OSError, PermissionError):
            return None

    @contextmanager
    def _open_person_photo_posix(
        folder: Path,
        detected: DetectedPhoto,
        allowed: Callable[[Path], bool] | None,
    ) -> Iterator[tuple[BinaryIO, os.stat_result]]:
        name = _checked_photo_name(folder, detected)
        if allowed is not None and not allowed(folder / name):
            raise PermissionError("Person photo is outside allowed folders.")
        with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            try:
                fd = os.open(name, flags, dir_fd=dir_fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if _is_swap_errno(exc.errno):
                    raise PhotoChangedError(
                        "Person photo changed while opening."
                    ) from None
                raise
            file: BinaryIO | None = None
            try:
                info = os.fstat(fd)
                if not _matches_detected_photo(info, detected):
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

    def _cleanup_uploads_posix(
        dir_fd: int, target_name: str, target_stat: os.stat_result
    ) -> OSError | None:
        try:
            names = _list_dir_fd(dir_fd)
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
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                if _should_unlink_upload(info, target_stat):
                    os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                _LOGGER.warning(
                    "Could not remove previous person photo %r after upload: %s",
                    name,
                    exc.strerror or exc,
                )
                if cleanup_error is None:
                    cleanup_error = exc
        return cleanup_error

    def _write_person_photo_posix(
        folder: Path,
        data: bytes,
        media_type: AvatarMediaType,
        target_name: str,
        allowed: Callable[[Path], bool] | None,
    ) -> DetectedPhoto:
        target = folder / target_name
        if target.parent != folder or (allowed is not None and not allowed(target)):
            raise PermissionError("Photo destination is outside allowed folders.")
        with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
            try:
                existing = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                existing = None
            if existing is not None and (
                is_linked(existing) or not stat.S_ISREG(existing.st_mode)
            ):
                raise PermissionError(
                    "Refusing to replace a non-regular file or symlink."
                )

            existing_mode = (
                stat.S_IMODE(existing.st_mode) & 0o777 if existing is not None else None
            )
            create_mode = 0o666 if existing_mode is None else existing_mode
            tmp_name = f".{UPLOAD_STEM}.{secrets.token_hex(8)}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, create_mode, dir_fd=dir_fd)
            try:
                _write_fd_all(fd, data, mode=existing_mode)
                os.replace(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise

            target_stat = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
            saved = _detected_photo(
                folder, target_name, media_type, target_stat, removable=True
            )
            cleanup_error = _cleanup_uploads_posix(dir_fd, target_name, target_stat)
            _verify_uploaded_photo_active(
                cleanup_error,
                saved,
                lambda: _detect_in_pinned_dir_posix(dir_fd, folder, (), allowed),
            )
            return saved

    def _remove_person_photo_posix(
        folder: Path,
        allowed: Callable[[Path], bool] | None,
    ) -> bool:
        removed = False
        with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
            for name in _list_dir_fd(dir_fd):
                if not is_upload_photo_name(name):
                    continue
                try:
                    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                if is_linked(info) or not stat.S_ISREG(info.st_mode):
                    continue
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                removed = True
        return removed


def _try_cleanup_windows_candidate(
    candidate: Path,
    name: str,
    target_stat: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> OSError | None:
    try:
        info = candidate.lstat()
        if not _should_unlink_upload(info, target_stat):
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


def _write_person_photo_windows(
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
        _write_fd_all(fd, data, mode=existing_mode)
        if existing_mode is not None and not hasattr(os, "fchmod"):
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            os.chmod(tmp, existing_mode)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        os.replace(tmp, target)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    except BaseException:
        try:
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            _clear_readonly_for_unlink(tmp)
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    target_stat = target.lstat()
    if is_linked(target_stat) or not stat.S_ISREG(target_stat.st_mode):
        raise PermissionError("Person photo changed during upload.")
    saved = _detected_photo(
        folder, target_name, media_type, target_stat, removable=True
    )
    cleanup_error = _cleanup_uploads_windows(
        folder, real_folder, expected_stat, target_name, target_stat, allowed
    )
    _verify_uploaded_photo_active(
        cleanup_error,
        saved,
        lambda: _detect_in_pinned_dir_windows(
            folder, real_folder, expected_stat, (), allowed, revalidate=True
        ),
    )
    return saved


def _remove_person_photo_windows(
    folder: Path,
    allowed: Callable[[Path], bool] | None,
) -> bool:
    # Same residual Windows TOCTOU caveat as _write_person_photo_windows: no dir_fd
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
    return _is_openable_photo_stat(post_linfo) and os.path.samestat(info, post_linfo)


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
        sniffed = _sniff_open_fd(fd)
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
            rank = _eligible_photo_rank(name, person_keys)
            if rank is None:
                continue
            try:
                info = (real_folder / name).lstat()
            except OSError:
                continue
            if not _is_regular_photo_stat(info):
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
            return _detected_photo(
                folder, name, media_type, info, removable=rank[0] == 0
            )
    return None


def _detect_person_photo_windows(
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
def _open_person_photo_windows(
    folder: Path,
    detected: DetectedPhoto,
    allowed: Callable[[Path], bool] | None,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    name = _checked_photo_name(folder, detected)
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
        ) or not _matches_detected_photo(info, detected):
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


def detect_person_photo(
    folder: Path,
    *,
    person_name: str | None = None,
    allowed: Callable[[Path], bool] | None = None,
) -> DetectedPhoto | None:
    """Detect the highest-precedence valid image in the root of ``folder``.

    Precedence:
      1. ``person_photo.*``
      2. ``<person name>.*`` or ``<folder name>.*`` (case-insensitive; spaces,
         ``-`` and ``_`` treated alike)
      3. ``avatar.*``, ``person.*``, ``photo.*``, ``profile.*``, ``picture.*``
    """
    person_keys = _person_name_keys(folder, person_name)
    if sys.platform != "win32" and _SUPPORTS_POSIX_DIR_FD:
        return _detect_person_photo_posix(folder, person_keys, allowed)
    return _detect_person_photo_windows(folder, person_keys, allowed)


@contextmanager
def open_person_photo(
    folder: Path,
    detected: DetectedPhoto,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """Open a detected photo without following symlinks and verify its identity."""
    if sys.platform != "win32" and _SUPPORTS_POSIX_DIR_FD:
        cm = _open_person_photo_posix(folder, detected, allowed)
    else:
        cm = _open_person_photo_windows(folder, detected, allowed)
    with cm as result:
        yield result


def write_person_photo(
    folder: Path,
    data: bytes,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> DetectedPhoto:
    """Atomically write ``person_photo.<ext>`` in ``folder`` and remove older
    ``person_photo.*`` files. Leaves all other files untouched."""
    if not data:
        raise ValueError("Photo upload cannot be empty.")
    if len(data) > MAX_PHOTO_BYTES:
        raise ValueError("Photo exceeds the 20 MiB size limit.")
    media_type = sniff_image_type(data[:SNIFF_BYTES])
    if media_type is None:
        raise ValueError("Unsupported image format.")
    target_name = f"{UPLOAD_STEM}{MEDIA_TYPE_EXTENSION[media_type]}"
    with _person_folder_lock(folder):
        if sys.platform != "win32" and _SUPPORTS_POSIX_DIR_FD:
            return _write_person_photo_posix(
                folder, data, media_type, target_name, allowed
            )
        return _write_person_photo_windows(
            folder, data, media_type, target_name, allowed
        )


def remove_person_photo(
    folder: Path,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> bool:
    """Delete only ``person_photo.*`` regular files from the root of ``folder``."""
    with _person_folder_lock(folder):
        if sys.platform != "win32" and _SUPPORTS_POSIX_DIR_FD:
            return _remove_person_photo_posix(folder, allowed)
        return _remove_person_photo_windows(folder, allowed)
