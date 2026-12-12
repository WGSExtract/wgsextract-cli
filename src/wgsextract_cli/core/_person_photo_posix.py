"""POSIX directory-fd implementation for person avatar photo operations."""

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
    detected_photo,
    eligible_photo_rank,
    is_linked,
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

if sys.platform != "win32":
    SUPPORTS_POSIX_DIR_FD = (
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
            post_stat = assert_real_dir(post_real)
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
        if not checked_directory(folder, allowed):
            raise PermissionError("Person folder is not accessible or not allowed.")
        real_folder = Path(os.path.realpath(folder))
        if allowed is not None and not allowed(real_folder):
            raise PermissionError("Person folder is not accessible or not allowed.")
        lstat_before = assert_real_dir(folder)
        real_stat = assert_real_dir(real_folder)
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
            return sniff_open_fd(fd)
        finally:
            os.close(fd)

    def _detect_in_pinned_dir_posix(
        dir_fd: int,
        folder: Path,
        person_keys: tuple[str, ...],
        allowed: Callable[[Path], bool] | None,
        *,
        on_candidate: Callable[[Path], None] | None = None,
    ) -> DetectedPhoto | None:
        candidates: list[tuple[tuple[int, int], int, str, str]] = []
        for name in _list_dir_fd(dir_fd):
            rank = eligible_photo_rank(name, person_keys)
            if rank is None:
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                continue
            if allowed is not None and not allowed(folder / name):
                continue
            if (
                on_candidate is not None
                and not is_linked(info)
                and stat.S_ISREG(info.st_mode)
            ):
                on_candidate(folder / name)
            if not is_regular_photo_stat(info):
                continue
            mtime_key = -info.st_mtime_ns if rank[0] == 0 else 0
            candidates.append((rank, mtime_key, name.casefold(), name))
        candidates.sort()
        for rank, _, _, name in candidates:
            sniffed = _sniff_regular_file_posix(dir_fd, name)
            if sniffed is not None:
                media_type, info = sniffed
                return detected_photo(
                    folder, name, media_type, info, removable=rank[0] == 0
                )
        return None

    def detect_person_photo_posix(
        folder: Path,
        person_keys: tuple[str, ...],
        allowed: Callable[[Path], bool] | None,
        *,
        on_candidate: Callable[[Path], None] | None = None,
    ) -> DetectedPhoto | None:
        try:
            with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
                return _detect_in_pinned_dir_posix(
                    dir_fd, folder, person_keys, allowed, on_candidate=on_candidate
                )
        except (OSError, PermissionError):
            return None

    @contextmanager
    def open_person_photo_posix(
        folder: Path,
        detected: DetectedPhoto,
        allowed: Callable[[Path], bool] | None,
    ) -> Iterator[tuple[BinaryIO, os.stat_result]]:
        name = checked_photo_name(folder, detected)
        if allowed is not None and not allowed(folder / name):
            raise PermissionError("Person photo is outside allowed folders.")
        with _open_pinned_dir(folder, allowed) as (dir_fd, _real_folder):
            flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0)
            try:
                fd = os.open(name, flags, dir_fd=dir_fd)
            except FileNotFoundError:
                raise
            except OSError as exc:
                if is_swap_errno(exc.errno):
                    raise PhotoChangedError(
                        "Person photo changed while opening."
                    ) from None
                raise
            file: BinaryIO | None = None
            try:
                info = os.fstat(fd)
                if not matches_detected_photo(info, detected):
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
                if should_unlink_upload(info, target_stat):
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

    def write_person_photo_posix(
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
                write_fd_all(fd, data, mode=existing_mode)
                os.replace(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise

            target_stat = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
            saved = detected_photo(
                folder, target_name, media_type, target_stat, removable=True
            )
            cleanup_error = _cleanup_uploads_posix(dir_fd, target_name, target_stat)
            verify_uploaded_photo_active(
                cleanup_error,
                saved,
                lambda: _detect_in_pinned_dir_posix(dir_fd, folder, (), allowed),
            )
            return saved

    def remove_person_photo_posix(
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
else:
    SUPPORTS_POSIX_DIR_FD = False
