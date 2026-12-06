"""Person avatar photo detection, content sniffing, and safe local storage."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from wgsextract_cli.core.paths import stat_identity_time_ns

AvatarMediaType = Literal[
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
    "image/avif",
    "image/heic",
    "image/heif",
]


class PersonPhotoWire(TypedDict):
    path: str
    mtime: int
    media_type: AvatarMediaType
    etag: str
    removable: bool


MAX_PHOTO_BYTES = 20 << 20
SNIFF_BYTES = 512
UPLOAD_STEM = "person_photo"
GENERIC_STEMS: tuple[str, ...] = (
    "avatar",
    "person",
    "photo",
    "profile",
    "picture",
)

ALLOWED_EXTENSIONS: dict[str, AvatarMediaType] = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".gif": "image/gif",
    ".avif": "image/avif",
    ".heic": "image/heic",
    ".heif": "image/heif",
}

MEDIA_TYPE_EXTENSION: dict[AvatarMediaType, str] = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/avif": ".avif",
    "image/heic": ".heic",
    "image/heif": ".heif",
}

_NAME_SEPARATORS = re.compile(r"[\s_-]+")
_AVIF_BRANDS = frozenset({b"avif", b"avis"})
_HEIC_BRANDS = frozenset({b"heic", b"heix", b"hevc", b"hevx"})
_HEIF_CONTAINERS = frozenset({b"mif1", b"msf1"})
_HEIF_BRANDS = frozenset({b"mif1", b"msf1", b"heim", b"heis", b"hevm", b"hevs"})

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


def _is_linked(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _name_key(value: str) -> str:
    return _NAME_SEPARATORS.sub("_", value.casefold()).strip("_")


def sniff_image_type(head: bytes) -> AvatarMediaType | None:
    """Identify a supported raster image format from its leading bytes.

    Rejects non-images and active formats such as SVG regardless of filename.
    """
    if len(head) < 3:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "image/webp"
    if len(head) >= 16 and head[4:8] == b"ftyp":
        box_size = int.from_bytes(head[:4], "big")
        if box_size != 0 and (box_size < 16 or box_size % 4 != 0):
            return None
        end = len(head) if box_size == 0 else min(len(head), box_size)
        major = head[8:12]
        compat = [head[i : i + 4] for i in range(16, end, 4) if i + 4 <= end]
        if major in _AVIF_BRANDS or (
            major in _HEIF_CONTAINERS and any(b in _AVIF_BRANDS for b in compat)
        ):
            return "image/avif"
        if major in _HEIC_BRANDS or (
            major in _HEIF_CONTAINERS and any(b in _HEIC_BRANDS for b in compat)
        ):
            return "image/heic"
        if major in _HEIF_BRANDS:
            return "image/heif"
    return None


def photo_etag(info: os.stat_result) -> str:
    """Stable content-version token for HTTP cache validators and cache-busting."""
    version = (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
    )
    return hashlib.sha256(repr(version).encode("ascii")).hexdigest()[:32]


def is_upload_photo_name(name: str) -> bool:
    stem, ext = os.path.splitext(name)
    return stem.casefold() == UPLOAD_STEM and ext.casefold() in ALLOWED_EXTENSIONS


@dataclass(frozen=True)
class DetectedPhoto:
    path: Path
    rel_path: str
    media_type: AvatarMediaType
    size_bytes: int
    mtime_ns: int
    mtime_ms: int
    etag: str
    removable: bool

    def to_wire(self) -> PersonPhotoWire:
        return {
            "path": self.rel_path,
            "mtime": self.mtime_ms,
            "media_type": self.media_type,
            "etag": self.etag,
            "removable": self.removable,
        }


def _candidate_rank(stem: str, person_keys: tuple[str, ...]) -> tuple[int, int] | None:
    folded = stem.casefold()
    if folded == UPLOAD_STEM:
        return (0, 0)
    key = _name_key(stem)
    if key and key in person_keys:
        return (1, person_keys.index(key))
    if folded in GENERIC_STEMS:
        return (2, GENERIC_STEMS.index(folded))
    return None


def _sniff_regular_file(
    path: Path,
) -> tuple[AvatarMediaType, os.stat_result] | None:
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    if hasattr(os, "O_NONBLOCK"):
        flags |= os.O_NONBLOCK
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_PHOTO_BYTES:
            return None
        head = os.read(fd, SNIFF_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)
    media_type = sniff_image_type(head)
    if media_type is None:
        return None
    return media_type, info


def _checked_directory(folder: Path, allowed: Callable[[Path], bool] | None) -> bool:
    if allowed is not None and not allowed(folder):
        return False
    try:
        info = folder.lstat()
    except OSError:
        return False
    return not _is_linked(info) and stat.S_ISDIR(info.st_mode)


def _has_reparse_ancestor(path: Path) -> bool:
    """Return True if ``path`` or any ancestor is a symlink or reparse point."""
    current = path
    while True:
        try:
            info = current.lstat()
        except OSError:
            return True
        if _is_linked(info):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def _assert_real_dir(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError:
        raise PermissionError("Person folder is not writable or not allowed.") from None
    if _is_linked(info) or not stat.S_ISDIR(info.st_mode):
        raise PermissionError("Person folder is not writable or not allowed.")
    return info


def _write_fd_all(fd: int, data: bytes) -> None:
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.fsync(fd)
    finally:
        os.close(fd)


def _validate_windows_dir(
    folder: Path, allowed: Callable[[Path], bool] | None
) -> tuple[Path, os.stat_result]:
    if not _checked_directory(folder, allowed) or _has_reparse_ancestor(folder):
        raise PermissionError("Person folder is not writable or not allowed.")
    real_folder = Path(os.path.realpath(folder))
    if (allowed is not None and not allowed(real_folder)) or _has_reparse_ancestor(
        real_folder
    ):
        raise PermissionError("Person folder is not writable or not allowed.")
    folder_stat = _assert_real_dir(folder)
    expected_stat = _assert_real_dir(real_folder)
    if not os.path.samestat(folder_stat, expected_stat):
        raise PermissionError("Person folder is not writable or not allowed.")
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
        raise PermissionError("Person folder changed during photo update.")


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
                "Person folder is not writable or not allowed."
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
            raise PermissionError("Person folder is not writable or not allowed.")
        real_folder = Path(os.path.realpath(folder))
        if allowed is not None and not allowed(real_folder):
            raise PermissionError("Person folder is not writable or not allowed.")
        lstat_before = _assert_real_dir(folder)
        real_stat = _assert_real_dir(real_folder)
        if not os.path.samestat(lstat_before, real_stat):
            raise PermissionError("Person folder is not writable or not allowed.")
        try:
            dir_fd = os.open(real_folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            raise PermissionError(
                "Person folder is not writable or not allowed."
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

    def _cleanup_uploads_posix(
        dir_fd: int, target_name: str, target_stat: os.stat_result
    ) -> None:
        for name in _list_dir_fd(dir_fd):
            if name == target_name or not is_upload_photo_name(name):
                continue
            try:
                info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if (
                _is_linked(info)
                or not stat.S_ISREG(info.st_mode)
                or os.path.samestat(info, target_stat)
            ):
                continue
            try:
                os.unlink(name, dir_fd=dir_fd)
            except FileNotFoundError:
                continue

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
                _is_linked(existing) or not stat.S_ISREG(existing.st_mode)
            ):
                raise PermissionError(
                    "Refusing to replace a non-regular file or symlink."
                )

            tmp_name = f".{UPLOAD_STEM}.{secrets.token_hex(8)}.tmp"
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            fd = os.open(tmp_name, flags, 0o600, dir_fd=dir_fd)
            try:
                _write_fd_all(fd, data)
                os.replace(tmp_name, target_name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            except BaseException:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
                raise

            target_stat = os.stat(target_name, dir_fd=dir_fd, follow_symlinks=False)
            _cleanup_uploads_posix(dir_fd, target_name, target_stat)
            return DetectedPhoto(
                path=target,
                rel_path=target_name,
                media_type=media_type,
                size_bytes=target_stat.st_size,
                mtime_ns=target_stat.st_mtime_ns,
                mtime_ms=target_stat.st_mtime_ns // 1_000_000,
                etag=photo_etag(target_stat),
                removable=True,
            )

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
                if _is_linked(info) or not stat.S_ISREG(info.st_mode):
                    continue
                try:
                    os.unlink(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                removed = True
        return removed


def _cleanup_uploads_windows(
    folder: Path,
    real_folder: Path,
    expected_stat: os.stat_result,
    target_name: str,
    target_stat: os.stat_result,
    allowed: Callable[[Path], bool] | None,
) -> None:
    with os.scandir(real_folder) as listing:
        names = [entry.name for entry in listing]
    for name in names:
        if name == target_name or not is_upload_photo_name(name):
            continue
        candidate = real_folder / name
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if (
            _is_linked(info)
            or not stat.S_ISREG(info.st_mode)
            or os.path.samestat(info, target_stat)
        ):
            continue
        if allowed is not None and not allowed(candidate):
            continue
        try:
            candidate.unlink()
        except FileNotFoundError:
            continue
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)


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
        _is_linked(existing) or not stat.S_ISREG(existing.st_mode)
    ):
        raise PermissionError("Refusing to replace a non-regular file or symlink.")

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
    fd = os.open(tmp, flags, 0o600)
    try:
        _write_fd_all(fd, data)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
        os.replace(tmp, target)
        _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
    except BaseException:
        try:
            _revalidate_windows_dir(folder, real_folder, expected_stat, allowed)
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    target_stat = target.lstat()
    _cleanup_uploads_windows(
        folder, real_folder, expected_stat, target_name, target_stat, allowed
    )
    return DetectedPhoto(
        path=folder / target_name,
        rel_path=target_name,
        media_type=media_type,
        size_bytes=target_stat.st_size,
        mtime_ns=target_stat.st_mtime_ns,
        mtime_ms=target_stat.st_mtime_ns // 1_000_000,
        etag=photo_etag(target_stat),
        removable=True,
    )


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
        if _is_linked(info) or not stat.S_ISREG(info.st_mode):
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
    if not _checked_directory(folder, allowed):
        return None
    keys: list[str] = []
    for raw_name in (person_name, folder.name):
        if raw_name:
            key = _name_key(raw_name)
            if key and key not in keys:
                keys.append(key)
    person_keys = tuple(keys)

    candidates: list[tuple[tuple[int, int], str, str, Path]] = []
    try:
        with os.scandir(folder) as listing:
            for entry in listing:
                name = entry.name
                if name.startswith("."):
                    continue
                stem, ext = os.path.splitext(name)
                if ext.casefold() not in ALLOWED_EXTENSIONS:
                    continue
                rank = _candidate_rank(stem, person_keys)
                if rank is None:
                    continue
                try:
                    if entry.is_symlink():
                        continue
                    info = (
                        (folder / name).lstat()
                        if os.name == "nt"
                        else entry.stat(follow_symlinks=False)
                    )
                except OSError:
                    continue
                if (
                    _is_linked(info)
                    or not stat.S_ISREG(info.st_mode)
                    or not 0 < info.st_size <= MAX_PHOTO_BYTES
                ):
                    continue
                candidate = folder / name
                if allowed is not None and not allowed(candidate):
                    continue
                candidates.append((rank, name.casefold(), name, candidate))
    except OSError:
        return None

    candidates.sort()
    for rank, _, name, candidate in candidates:
        sniffed = _sniff_regular_file(candidate)
        if sniffed is None:
            continue
        media_type, info = sniffed
        return DetectedPhoto(
            path=candidate,
            rel_path=name,
            media_type=media_type,
            size_bytes=info.st_size,
            mtime_ns=info.st_mtime_ns,
            mtime_ms=info.st_mtime_ns // 1_000_000,
            etag=photo_etag(info),
            removable=rank[0] == 0,
        )
    return None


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
