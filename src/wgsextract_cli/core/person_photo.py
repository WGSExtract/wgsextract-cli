"""Person avatar photo detection, content sniffing, and safe local storage."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat
from collections.abc import Callable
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
    if not _checked_directory(folder, allowed):
        raise PermissionError("Person folder is not writable or not allowed.")

    target_name = f"{UPLOAD_STEM}{MEDIA_TYPE_EXTENSION[media_type]}"
    target = folder / target_name
    if target.parent != folder or (allowed is not None and not allowed(target)):
        raise PermissionError("Photo destination is outside allowed folders.")
    try:
        existing = target.lstat()
    except FileNotFoundError:
        existing = None
    if existing is not None and (
        _is_linked(existing) or not stat.S_ISREG(existing.st_mode)
    ):
        raise PermissionError("Refusing to replace a non-regular file or symlink.")

    tmp = folder / f".{UPLOAD_STEM}.{secrets.token_hex(8)}.tmp"
    if allowed is not None and not allowed(tmp):
        raise PermissionError("Temporary photo path is outside allowed folders.")
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, target)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    # Remove any older person_photo.* files with other extensions (or case).
    try:
        with os.scandir(folder) as listing:
            for entry in listing:
                name = entry.name
                if name == target_name or not is_upload_photo_name(name):
                    continue
                candidate = folder / name
                try:
                    if entry.is_symlink():
                        continue
                    info = candidate.lstat()
                    if _is_linked(info) or not stat.S_ISREG(info.st_mode):
                        continue
                    if os.path.samefile(candidate, target):
                        continue
                    if allowed is not None and not allowed(candidate):
                        continue
                    candidate.unlink(missing_ok=True)
                except OSError:
                    continue
    except OSError:
        pass

    info = target.lstat()
    return DetectedPhoto(
        path=target,
        rel_path=target_name,
        media_type=media_type,
        size_bytes=info.st_size,
        mtime_ns=info.st_mtime_ns,
        mtime_ms=info.st_mtime_ns // 1_000_000,
        etag=photo_etag(info),
        removable=True,
    )


def remove_person_photo(
    folder: Path,
    *,
    allowed: Callable[[Path], bool] | None = None,
) -> bool:
    """Delete only ``person_photo.*`` regular files from the root of ``folder``."""
    if not _checked_directory(folder, allowed):
        raise PermissionError("Person folder is not writable or not allowed.")
    removed = False
    with os.scandir(folder) as listing:
        for entry in listing:
            name = entry.name
            if not is_upload_photo_name(name):
                continue
            candidate = folder / name
            try:
                if entry.is_symlink():
                    continue
                info = candidate.lstat()
                if _is_linked(info) or not stat.S_ISREG(info.st_mode):
                    continue
                if allowed is not None and not allowed(candidate):
                    continue
                candidate.unlink(missing_ok=True)
                removed = True
            except OSError:
                continue
    return removed
