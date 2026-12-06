"""Shared types, magic-byte sniffing, ranking, and stat helpers for person photos."""

from __future__ import annotations

import errno
import hashlib
import os
import re
import stat
import sys
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, TypedDict

from wgsextract_cli.core.paths import is_cloud_offline, stat_identity_time_ns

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


class PhotoChangedError(OSError):
    """Raised when a detected person photo changes or becomes unsafe before open."""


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
    dev: int = 0
    ino: int = 0

    def to_wire(self) -> PersonPhotoWire:
        return {
            "path": self.rel_path,
            "mtime": self.mtime_ms,
            "media_type": self.media_type,
            "etag": self.etag,
            "removable": self.removable,
        }


_REPARSE_TAG_NAME_SURROGATE_BIT = 0x20000000


def is_linked(info: os.stat_result) -> bool:
    if stat.S_ISLNK(info.st_mode):
        return True
    if not (getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return False
    tag = getattr(info, "st_reparse_tag", 0)
    # Fail closed on tag 0 or any name-surrogate (link) tag; allow non-surrogate
    # cloud reparse tags on directories and already-hydrated files. Online-only
    # cloud photos are skipped before open/sniff via is_cloud_offline (library-wide
    # online-only genome-file handling is tracked in #2223).
    return tag == 0 or bool(tag & _REPARSE_TAG_NAME_SURROGATE_BIT)


def has_reparse_ancestor(path: Path) -> bool:
    """Return True if ``path`` or any ancestor is a symlink or link reparse point."""
    current = path
    while True:
        try:
            info = current.lstat()
        except OSError:
            return True
        if is_linked(info):
            return True
        parent = current.parent
        if parent == current:
            return False
        current = parent


def should_unlink_upload(info: os.stat_result, target_stat: os.stat_result) -> bool:
    return (
        not is_linked(info)
        and stat.S_ISREG(info.st_mode)
        and not os.path.samestat(info, target_stat)
    )


def is_openable_photo_stat(info: os.stat_result) -> bool:
    # Skip Windows online-only cloud placeholders for person photos so detection
    # and opens stay offline; library-wide online-only file handling is tracked
    # separately in #2223.
    return (
        not is_linked(info)
        and not is_cloud_offline(info)
        and stat.S_ISREG(info.st_mode)
    )


def is_regular_photo_stat(info: os.stat_result) -> bool:
    return is_openable_photo_stat(info) and 0 < info.st_size <= MAX_PHOTO_BYTES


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


def detected_photo(
    folder: Path,
    name: str,
    media_type: AvatarMediaType,
    info: os.stat_result,
    *,
    removable: bool,
) -> DetectedPhoto:
    return DetectedPhoto(
        path=folder / name,
        rel_path=name,
        media_type=media_type,
        size_bytes=info.st_size,
        mtime_ns=info.st_mtime_ns,
        mtime_ms=info.st_mtime_ns // 1_000_000,
        etag=photo_etag(info),
        removable=removable,
        dev=info.st_dev,
        ino=info.st_ino,
    )


def person_name_keys(folder: Path, person_name: str | None) -> tuple[str, ...]:
    keys: list[str] = []
    for raw_name in (person_name, folder.name):
        if raw_name:
            key = _name_key(raw_name)
            if key and key not in keys:
                keys.append(key)
    return tuple(keys)


def eligible_photo_rank(
    name: str, person_keys: tuple[str, ...]
) -> tuple[int, int] | None:
    if name.startswith("."):
        return None
    stem, ext = os.path.splitext(name)
    if ext.casefold() not in ALLOWED_EXTENSIONS:
        return None
    folded = stem.casefold()
    if folded == UPLOAD_STEM:
        return (0, 0)
    key = _name_key(stem)
    if key and key in person_keys:
        return (1, person_keys.index(key))
    if folded in GENERIC_STEMS:
        return (2, GENERIC_STEMS.index(folded))
    return None


def checked_photo_name(folder: Path, detected: DetectedPhoto) -> str:
    name = detected.rel_path
    bad_sep = any(sep and sep in name for sep in ("/", "\\", os.sep, os.altsep))
    if (
        not name
        or name in {".", ".."}
        or "\0" in name
        or bad_sep
        or (sys.platform == "win32" and ":" in name)
        or detected.path.parent != folder
        or detected.path.name != name
    ):
        raise PhotoChangedError("Invalid person photo name.")
    return name


def matches_detected_photo(info: os.stat_result, detected: DetectedPhoto) -> bool:
    return (
        stat.S_ISREG(info.st_mode)
        and 0 < info.st_size <= MAX_PHOTO_BYTES
        and info.st_dev == detected.dev
        and info.st_ino == detected.ino
        and info.st_size == detected.size_bytes
        and info.st_mtime_ns == detected.mtime_ns
        and photo_etag(info) == detected.etag
    )


CLEANUP_SHADOW_MESSAGE = (
    "An older photo file could not be removed, so the uploaded photo is not active."
)


def is_same_detected_photo(
    detected: DetectedPhoto | None, saved: DetectedPhoto
) -> bool:
    return (
        detected is not None
        and detected.rel_path.casefold() == saved.rel_path.casefold()
        and detected.media_type == saved.media_type
        and detected.dev == saved.dev
        and detected.ino == saved.ino
        and detected.size_bytes == saved.size_bytes
        and detected.mtime_ns == saved.mtime_ns
        and detected.etag == saved.etag
    )


def verify_uploaded_photo_active(
    cleanup_error: OSError | None,
    saved: DetectedPhoto,
    redetect: Callable[[], DetectedPhoto | None],
) -> None:
    if cleanup_error is None:
        return
    try:
        detected = redetect()
    except OSError:
        detected = None
    if not is_same_detected_photo(detected, saved):
        if isinstance(cleanup_error, PermissionError):
            raise PermissionError(CLEANUP_SHADOW_MESSAGE) from cleanup_error
        raise OSError(CLEANUP_SHADOW_MESSAGE) from cleanup_error


def sniff_open_fd(fd: int) -> tuple[AvatarMediaType, os.stat_result] | None:
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_PHOTO_BYTES:
            return None
        head = os.read(fd, SNIFF_BYTES)
    except OSError:
        return None
    media_type = sniff_image_type(head)
    if media_type is None:
        return None
    return media_type, info


def is_swap_errno(code: int | None) -> bool:
    return code in (
        getattr(errno, "ELOOP", -1),
        getattr(errno, "EMLINK", -1),
        errno.ENOTDIR,
        errno.EISDIR,
    )


def checked_directory(folder: Path, allowed: Callable[[Path], bool] | None) -> bool:
    if allowed is not None and not allowed(folder):
        return False
    try:
        info = folder.lstat()
    except OSError:
        return False
    return not is_linked(info) and stat.S_ISDIR(info.st_mode)


def assert_real_dir(path: Path) -> os.stat_result:
    try:
        info = path.lstat()
    except OSError:
        raise PermissionError(
            "Person folder is not accessible or not allowed."
        ) from None
    if is_linked(info) or not stat.S_ISDIR(info.st_mode):
        raise PermissionError("Person folder is not accessible or not allowed.")
    return info


def clear_readonly_for_unlink(path: Path) -> None:
    if sys.platform != "win32":
        return
    with suppress(OSError):
        info = path.lstat()
        if (
            not is_linked(info)
            and stat.S_ISREG(info.st_mode)
            and not (info.st_mode & stat.S_IWRITE)
        ):
            os.chmod(path, stat.S_IWRITE | stat.S_IREAD)


def write_fd_all(fd: int, data: bytes, *, mode: int | None = None) -> None:
    try:
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        if mode is not None and hasattr(os, "fchmod"):
            os.fchmod(fd, mode)
        os.fsync(fd)
    finally:
        os.close(fd)
