"""Size-bounded person photo thumbnails and state-directory etag cache."""

from __future__ import annotations

import functools
import io
import os
import re
import secrets
import stat
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core.paths import is_reparse_link, retry_windows_file_in_use
from wgsextract_cli.core.pinned_folder import PinnedFolder, pin_folder

from ._person_photo_common import (
    MAX_PHOTO_BYTES,
    SNIFF_BYTES,
    AvatarMediaType,
    sniff_image_type,
    write_fd_all,
)

THUMBNAIL_SIZES: frozenset[int] = frozenset({64, 256})
MAX_THUMBNAIL_BYTES = 1 << 20
MAX_DECODE_PIXELS = 40_000_000

_HEX_ID = re.compile(r"^[a-f0-9]{32}(?:[a-f0-9]{32})?$")
_HEX_ETAG = re.compile(r"^[a-f0-9]{32}$")
_THUMB_CACHE_NAME = re.compile(r"^[a-f0-9]{32}-(?:64|256)\.(?:jpg|png)$")
_THUMB_TMP_NAME = re.compile(r"^\.thumb\.[a-f0-9]{16}\.tmp$")
# Older temp files come from interrupted writes; younger ones may still be in use.
_STALE_TMP_SECONDS = 300
_THUMB_FORMATS: tuple[tuple[str, AvatarMediaType], ...] = (
    (".jpg", "image/jpeg"),
    (".png", "image/png"),
)
_THUMB_EXTENSIONS: dict[AvatarMediaType, str] = {
    media_type: ext for ext, media_type in _THUMB_FORMATS
}
_PILLOW_FORMATS: dict[AvatarMediaType, tuple[str, ...]] = {
    "image/jpeg": ("JPEG",),
    "image/png": ("PNG",),
    "image/webp": ("WEBP",),
    "image/gif": ("GIF",),
    "image/avif": ("AVIF",),
    "image/heic": ("HEIF",),
    "image/heif": ("HEIF",),
}
# Bounds peak decode memory: each slot may hold one full-size 40 MP bitmap.
_DECODE_SLOTS = threading.BoundedSemaphore(2)
_MAX_DECODE_FAILURES = 256
_DECODE_FAILURES: OrderedDict[str, None] = OrderedDict()
_DECODE_FAILURES_LOCK = threading.Lock()


class ThumbnailResult(NamedTuple):
    data: bytes
    media_type: AvatarMediaType


def thumbnail_cache_dir(state_dir: Path) -> Path:
    """Return the thumbnail cache root inside the server state directory."""
    return state_dir / "photo_thumbs"


def _valid_key(person_id: str, etag: str, size: int) -> bool:
    return (
        size in THUMBNAIL_SIZES
        and bool(_HEX_ID.fullmatch(person_id))
        and bool(_HEX_ETAG.fullmatch(etag))
    )


def _open_cache_dir(cache_root: Path, *, create: bool) -> PinnedFolder | None:
    """The cache folder, opened relative to the pinned state directory.

    None if it is missing or a link; see :mod:`pinned_folder` for what holds
    on Windows.
    """
    try:
        with pin_folder(cache_root.parent) as state:
            return state.child(cache_root.name, create=create)
    except OSError:
        return None


def _open_person_dir(
    cache_root: Path, person_id: str, *, create: bool
) -> PinnedFolder | None:
    cache = _open_cache_dir(cache_root, create=create)
    if cache is None:
        return None
    try:
        with cache:
            return cache.child(person_id, create=create)
    except OSError:
        return None


def _read_regular_thumbnail(
    folder: PinnedFolder, name: str, expected_media_type: AvatarMediaType
) -> ThumbnailResult | None:
    try:
        linfo = folder.lstat(name)
        if is_reparse_link(linfo) or not stat.S_ISREG(linfo.st_mode):
            return None
        if not 0 < linfo.st_size <= MAX_THUMBNAIL_BYTES:
            return None
        fd = folder.open(name, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (
            is_reparse_link(info)
            or not stat.S_ISREG(info.st_mode)
            or not 0 < info.st_size <= MAX_THUMBNAIL_BYTES
        ):
            return None
        chunks: list[bytes] = []
        remaining = info.st_size + 1
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)
    if not 0 < len(data) <= MAX_THUMBNAIL_BYTES:
        return None
    if sniff_image_type(data[:SNIFF_BYTES]) != expected_media_type:
        return None
    return ThumbnailResult(data=data, media_type=expected_media_type)


def read_cached_thumbnail(
    cache_root: Path, person_id: str, etag: str, size: int
) -> ThumbnailResult | None:
    """Read a validated cached thumbnail for ``(person_id, etag, size)``."""
    if not _valid_key(person_id, etag, size):
        return None
    person_dir = _open_person_dir(cache_root, person_id, create=False)
    if person_dir is None:
        return None
    with person_dir:
        for ext, media_type in _THUMB_FORMATS:
            name = f"{etag}-{size}{ext}"
            result = _read_regular_thumbnail(person_dir, name, media_type)
            if result is not None:
                return result
    return None


def _prune_person_thumbnails(
    person_dir: PinnedFolder, keep_etag: str | None, stale_tmp_before: float | None
) -> None:
    """Delete cached thumbnails not for ``keep_etag`` and temp files from failed writes.

    Temp files are kept unless older than ``stale_tmp_before`` (``None`` removes all).
    """
    keep_prefix = None if keep_etag is None else f"{keep_etag}-"
    try:
        names = person_dir.names()
    except OSError:
        return
    for name in names:
        is_tmp = bool(_THUMB_TMP_NAME.fullmatch(name))
        if not is_tmp and (
            not _THUMB_CACHE_NAME.fullmatch(name)
            or (keep_prefix is not None and name.startswith(keep_prefix))
        ):
            continue
        try:
            info = person_dir.lstat(name)
            if is_reparse_link(info) or not stat.S_ISREG(info.st_mode):
                continue
            if (
                is_tmp
                and stale_tmp_before is not None
                and info.st_mtime >= stale_tmp_before
            ):
                continue
            person_dir.unlink(name)
        except OSError:
            continue


def write_cached_thumbnail(
    cache_root: Path,
    person_id: str,
    etag: str,
    size: int,
    thumb: ThumbnailResult,
) -> None:
    """Atomically cache a generated thumbnail and prune stale etags for this person."""
    if not _valid_key(person_id, etag, size):
        return
    ext = _THUMB_EXTENSIONS.get(thumb.media_type)
    if ext is None or not 0 < len(thumb.data) <= MAX_THUMBNAIL_BYTES:
        return
    person_dir = _open_person_dir(cache_root, person_id, create=True)
    if person_dir is None:
        return
    with person_dir:
        if _write_thumbnail_in(person_dir, f"{etag}-{size}{ext}", thumb.data):
            _prune_person_thumbnails(
                person_dir, etag, stale_tmp_before=time.time() - _STALE_TMP_SECONDS
            )


def _write_thumbnail_in(person_dir: PinnedFolder, target: str, data: bytes) -> bool:
    tmp = f".thumb.{secrets.token_hex(8)}.tmp"
    try:
        fd = person_dir.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except OSError:
        return False
    try:
        write_fd_all(fd, data)
        retry_windows_file_in_use(lambda: person_dir.replace(tmp, target))
    except OSError:
        try:
            person_dir.unlink(tmp)
        except OSError:
            pass
        return False
    return True


def invalidate_person_thumbnails(cache_root: Path, person_id: str) -> None:
    """Remove all cached thumbnails and temp files for ``person_id``."""
    if not _HEX_ID.fullmatch(person_id):
        return
    cache = _open_cache_dir(cache_root, create=False)
    if cache is None:
        return
    with cache:
        try:
            person_dir = cache.child(person_id)
        except OSError:
            return
        with person_dir:
            _prune_person_thumbnails(person_dir, None, stale_tmp_before=None)
        try:
            cache.rmdir(person_id)
        except OSError:
            pass


def _has_alpha(image: object) -> bool:
    mode = getattr(image, "mode", "")
    if mode in ("RGBA", "LA", "PA"):
        return True
    info = getattr(image, "info", {})
    return mode == "P" and isinstance(info, dict) and "transparency" in info


@functools.cache
def has_thumbnail_encoder() -> bool:
    """Return True when Pillow is importable in the current runtime environment."""
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError  # noqa: F401
    except ImportError:
        return False
    return True


def thumbnail_decode_failed(etag: str) -> bool:
    """Return True when decoding the photo version ``etag`` already failed."""
    with _DECODE_FAILURES_LOCK:
        return etag in _DECODE_FAILURES


def remember_thumbnail_decode_failure(etag: str) -> None:
    """Record that the photo version ``etag`` cannot be thumbnailed."""
    with _DECODE_FAILURES_LOCK:
        _DECODE_FAILURES[etag] = None
        _DECODE_FAILURES.move_to_end(etag)
        while len(_DECODE_FAILURES) > _MAX_DECODE_FAILURES:
            _DECODE_FAILURES.popitem(last=False)


def generate_thumbnail(raw: bytes, size: int) -> ThumbnailResult | None:
    """Downscale ``raw`` to fit within ``size x size`` pixels when Pillow is available.

    Returns ``None`` if Pillow is not installed in the runtime environment or the
    image format cannot be decoded safely, allowing callers to serve the original.
    """
    if size not in THUMBNAIL_SIZES or not 0 < len(raw) <= MAX_PHOTO_BYTES:
        return None
    source_type = sniff_image_type(raw[:SNIFF_BYTES])
    if source_type is None:
        return None
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        return None
    Image.init()
    # Only the plugin for the sniffed type may parse the bytes; Pillow would
    # otherwise try every registered plugin, including ones with no magic check.
    formats = [name for name in _PILLOW_FORMATS[source_type] if name in Image.OPEN]
    if not formats:
        return None

    try:
        with _DECODE_SLOTS, Image.open(io.BytesIO(raw), formats=formats) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > MAX_DECODE_PIXELS:
                return None
            if getattr(opened, "is_animated", False):
                opened.seek(0)
            # JPEG DCT scaling; a no-op for other formats.
            opened.draft("RGB", (size * 2, size * 2))
            image: Image.Image = opened
            if opened.mode in ("L", "RGB") and "transparency" in opened.info:
                # Resampling would blend away an exact color key, so make it alpha first.
                image = opened.convert("RGBA")
            try:
                image.thumbnail((size, size), Image.Resampling.LANCZOS)
                # Orientation is applied to the small image so the full-size bitmap
                # is never copied; thumbnail() keeps the EXIF data.
                ImageOps.exif_transpose(image, in_place=True)
                buf = io.BytesIO()
                if _has_alpha(image):
                    converted = image if image.mode == "RGBA" else image.convert("RGBA")
                    try:
                        converted.save(buf, format="PNG", optimize=True)
                    finally:
                        if converted is not image:
                            converted.close()
                    media_type: AvatarMediaType = "image/png"
                else:
                    converted = image if image.mode == "RGB" else image.convert("RGB")
                    try:
                        converted.save(buf, format="JPEG", quality=82, optimize=True)
                    finally:
                        if converted is not image:
                            converted.close()
                    media_type = "image/jpeg"
            finally:
                if image is not opened:
                    image.close()
    except (
        UnidentifiedImageError,
        Image.DecompressionBombError,
        OSError,
        ValueError,
        MemoryError,
    ):
        return None

    data = buf.getvalue()
    if (
        not 0 < len(data) <= MAX_THUMBNAIL_BYTES
        or sniff_image_type(data[:SNIFF_BYTES]) != media_type
    ):
        return None
    return ThumbnailResult(data=data, media_type=media_type)
