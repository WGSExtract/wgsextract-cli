"""Size-bounded person photo thumbnails and state-directory etag cache."""

from __future__ import annotations

import io
import os
import re
import secrets
import stat
from pathlib import Path
from typing import NamedTuple

from wgsextract_cli.core.paths import is_reparse_link, retry_windows_file_in_use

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
_THUMB_FORMATS: tuple[tuple[str, AvatarMediaType], ...] = (
    (".jpg", "image/jpeg"),
    (".png", "image/png"),
)
_THUMB_EXTENSIONS: dict[AvatarMediaType, str] = {
    media_type: ext for ext, media_type in _THUMB_FORMATS
}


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


def _is_safe_dir(path: Path) -> bool:
    try:
        info = path.lstat()
    except OSError:
        return False
    return not is_reparse_link(info) and stat.S_ISDIR(info.st_mode)


def _ensure_safe_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=False, exist_ok=True)
    except OSError:
        return False
    return _is_safe_dir(path)


def _read_regular_thumbnail(
    path: Path, expected_media_type: AvatarMediaType
) -> ThumbnailResult | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        linfo = path.lstat()
        if is_reparse_link(linfo) or not stat.S_ISREG(linfo.st_mode):
            return None
        if not 0 < linfo.st_size <= MAX_THUMBNAIL_BYTES:
            return None
        fd = os.open(path, flags)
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
    if not _is_safe_dir(cache_root):
        return None
    person_dir = cache_root / person_id
    if not _is_safe_dir(person_dir):
        return None
    for ext, media_type in _THUMB_FORMATS:
        result = _read_regular_thumbnail(person_dir / f"{etag}-{size}{ext}", media_type)
        if result is not None:
            return result
    return None


def _prune_stale_person_thumbnails(person_dir: Path, keep_etag: str) -> None:
    keep_prefix = f"{keep_etag}-"
    try:
        with os.scandir(person_dir) as listing:
            names = [entry.name for entry in listing]
    except OSError:
        return
    for name in names:
        if name.startswith(keep_prefix) or not _THUMB_CACHE_NAME.fullmatch(name):
            continue
        candidate = person_dir / name
        try:
            info = candidate.lstat()
            if not is_reparse_link(info) and stat.S_ISREG(info.st_mode):
                candidate.unlink(missing_ok=True)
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
    if not _ensure_safe_dir(cache_root):
        return
    person_dir = cache_root / person_id
    if not _ensure_safe_dir(person_dir):
        return
    target = person_dir / f"{etag}-{size}{ext}"
    tmp = person_dir / f".thumb.{secrets.token_hex(8)}.tmp"
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
    )
    try:
        fd = os.open(tmp, flags, 0o600)
    except OSError:
        return
    try:
        write_fd_all(fd, thumb.data)
        retry_windows_file_in_use(lambda: os.replace(tmp, target))
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return
    _prune_stale_person_thumbnails(person_dir, etag)


def invalidate_person_thumbnails(cache_root: Path, person_id: str) -> None:
    """Remove all cached thumbnails for ``person_id`` from ``cache_root``."""
    if not _HEX_ID.fullmatch(person_id):
        return
    if not _is_safe_dir(cache_root):
        return
    person_dir = cache_root / person_id
    if not _is_safe_dir(person_dir):
        return
    try:
        with os.scandir(person_dir) as listing:
            names = [entry.name for entry in listing]
    except OSError:
        return
    for name in names:
        if not _THUMB_CACHE_NAME.fullmatch(name):
            continue
        candidate = person_dir / name
        try:
            info = candidate.lstat()
            if not is_reparse_link(info) and stat.S_ISREG(info.st_mode):
                candidate.unlink(missing_ok=True)
        except OSError:
            continue
    try:
        person_dir.rmdir()
    except OSError:
        pass


def _has_alpha(image: object) -> bool:
    mode = getattr(image, "mode", "")
    if mode in ("RGBA", "LA", "PA"):
        return True
    info = getattr(image, "info", {})
    return mode == "P" and isinstance(info, dict) and "transparency" in info


def has_thumbnail_encoder() -> bool:
    """Return True when Pillow is importable in the current runtime environment."""
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError  # noqa: F401
    except ImportError:
        return False
    return True


def generate_thumbnail(raw: bytes, size: int) -> ThumbnailResult | None:
    """Downscale ``raw`` to fit within ``size x size`` pixels when Pillow is available.

    Returns ``None`` if Pillow is not installed in the runtime environment or the
    image format cannot be decoded safely, allowing callers to serve the original.
    """
    if size not in THUMBNAIL_SIZES or not 0 < len(raw) <= MAX_PHOTO_BYTES:
        return None
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        return None

    try:
        with Image.open(io.BytesIO(raw)) as opened:
            width, height = opened.size
            if width <= 0 or height <= 0 or width * height > MAX_DECODE_PIXELS:
                return None
            if opened.format == "JPEG":
                opened.draft("RGB", (size * 2, size * 2))
            if getattr(opened, "is_animated", False):
                opened.seek(0)
            transposed = ImageOps.exif_transpose(opened)
            try:
                transposed.thumbnail((size, size), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                if _has_alpha(transposed):
                    converted = (
                        transposed
                        if transposed.mode == "RGBA"
                        else transposed.convert("RGBA")
                    )
                    try:
                        converted.save(buf, format="PNG", optimize=True)
                    finally:
                        if converted is not transposed:
                            converted.close()
                    media_type: AvatarMediaType = "image/png"
                else:
                    converted = (
                        transposed
                        if transposed.mode == "RGB"
                        else transposed.convert("RGB")
                    )
                    try:
                        converted.save(buf, format="JPEG", quality=82, optimize=True)
                    finally:
                        if converted is not transposed:
                            converted.close()
                    media_type = "image/jpeg"
            finally:
                if transposed is not opened:
                    transposed.close()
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
