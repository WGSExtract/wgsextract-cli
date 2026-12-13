"""Person avatar photo detection, content sniffing, and safe local storage."""

from __future__ import annotations

import os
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
    has_reparse_ancestor as _has_reparse_ancestor,  # noqa: F401
)
from ._person_photo_common import (
    is_linked as is_linked,
)
from ._person_photo_common import (
    is_upload_photo_name as is_upload_photo_name,
)
from ._person_photo_common import (
    person_name_keys as _person_name_keys,
)
from ._person_photo_common import (
    photo_etag as photo_etag,
)
from ._person_photo_common import (
    sniff_image_type as sniff_image_type,
)
from ._person_photo_posix import SUPPORTS_POSIX_DIR_FD as _SUPPORTS_POSIX_DIR_FD
from ._person_photo_windows import (
    detect_person_photo_windows as _detect_person_photo_windows,
)
from ._person_photo_windows import (
    open_person_photo_windows as _open_person_photo_windows,
)
from ._person_photo_windows import (
    remove_person_photo_windows as _remove_person_photo_windows,
)
from ._person_photo_windows import (
    write_person_photo_windows as _write_person_photo_windows,
)

if sys.platform != "win32":
    from ._person_photo_posix import (
        detect_person_photo_posix as _detect_person_photo_posix,
    )
    from ._person_photo_posix import (
        open_person_photo_posix as _open_person_photo_posix,
    )
    from ._person_photo_posix import (
        remove_person_photo_posix as _remove_person_photo_posix,
    )
    from ._person_photo_posix import (
        write_person_photo_posix as _write_person_photo_posix,
    )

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


def detect_person_photo(
    folder: Path,
    *,
    person_name: str | None = None,
    allowed: Callable[[Path], bool] | None = None,
    on_candidate: Callable[[Path], None] | None = None,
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
        return _detect_person_photo_posix(
            folder, person_keys, allowed, on_candidate=on_candidate
        )
    return _detect_person_photo_windows(
        folder, person_keys, allowed, on_candidate=on_candidate
    )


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
