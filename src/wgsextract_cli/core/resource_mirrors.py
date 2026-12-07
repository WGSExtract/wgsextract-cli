"""Audited, byte-identical release mirrors for explicit resource downloads."""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import shutil
import stat
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import IO, Any

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.download_progress import CancelEvent, ProgressCallback
from wgsextract_cli.core.paths import is_reparse_link
from wgsextract_cli.core.utils import WGSExtractError

MANIFEST = Path(__file__).parents[1] / "assets" / "resource_mirrors.json"
MAX_ASSET_BYTES = 1_900_000_000


@cache
def resources() -> dict[str, dict[str, Any]]:
    """Load local pins only; inspecting the catalog never reaches the network."""
    data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    return {entry["upstream_url"]: entry for entry in data["resources"]}


def mirror_for(url: str) -> dict[str, Any] | None:
    entry = resources().get(url)
    if entry and entry["redistributable"] and entry.get("parts"):
        return entry
    return None


class MirrorError(OSError):
    """A mirror was unavailable or failed its integrity check."""


def _part_staging(part: Path) -> tuple[Path, ...]:
    """A mirror part and the files its resumable download keeps beside it."""
    suffixes = (".partial", ".partial.source", ".partial.segments")
    return (part, *(Path(f"{part}{suffix}") for suffix in suffixes))


def mirror_staging_paths(entry: dict[str, Any], work: Path) -> tuple[Path, ...]:
    """The staging folder, assembled file and part downloads a mirror reuses."""
    paths = [work, work / "assembled"]
    for index in range(len(entry["parts"])):
        paths.extend(_part_staging(work / f"part{index:04d}"))
    return tuple(paths)


def is_staging_link(path: Path) -> bool:
    """Whether a staging path is a symlink, junction or other link reparse point."""
    try:
        return is_reparse_link(os.lstat(path))
    except (FileNotFoundError, NotADirectoryError):
        return False


def _staging_refusal(path: Path) -> str | None:
    if is_staging_link(path):
        return "must not be a symbolic link"
    if not read_scope.may_follow(path):
        return "is outside the allowed folders"
    return None


def require_mirror_staging(entry: dict[str, Any], work: Path) -> None:
    """Refuse linked or out-of-scope staging before a mirror writes any of it.

    Raised as a WGSExtractError, not a MirrorError, so it stops the download
    instead of falling back to upstream.
    """
    for path in mirror_staging_paths(entry, work):
        if refusal := _staging_refusal(path):
            raise WGSExtractError(f"Mirror staging path ({path}) {refusal}.")


def _check_staging(*paths: Path) -> None:
    for path in paths:
        if refusal := _staging_refusal(path):
            raise MirrorError(f"mirror staging path ({path}) {refusal}")


def _verify_folder(path: Path, folder: int) -> None:
    """Confirm the opened folder is still the allowed one at ``path.parent``.

    O_NOFOLLOW guards only the folder itself, so an ancestor swapped for a
    link after the scope check would lead the open outside the allowed
    folders. Checked before the file is opened, so O_CREAT can't create it
    outside them.
    """
    changed = MirrorError(f"mirror staging path ({path}) changed when opened")
    try:
        named = os.stat(path.parent)
    except OSError as exc:
        raise changed from exc
    if not read_scope.may_follow(path) or not os.path.samestat(named, os.fstat(folder)):
        raise changed


def _open_staged(path: Path, flags: int, mode: str) -> IO[bytes]:
    """Open a staged file without following a link at it or its folder.

    POSIX opens relative to the verified folder with O_NOFOLLOW; elsewhere the
    opened file must still be the regular, unlinked file at ``path``. A file
    opened for writing must have no other hard link, which could be a file
    outside the allowed folders.
    """
    _check_staging(path)
    nofollow = getattr(os, "O_NOFOLLOW", 0)
    flags |= nofollow | getattr(os, "O_BINARY", 0)
    relative = os.open in os.supports_dir_fd and hasattr(os, "O_DIRECTORY")
    folder = None
    try:
        if relative:
            folder = os.open(
                path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | nofollow
            )
            _verify_folder(path, folder)
            fd = os.open(path.name, flags, 0o666, dir_fd=folder)
        else:
            # Known residual risk on Windows: the open resolves the folders at
            # that moment, and the lstat below resolves through them again, so
            # a folder swapped for a junction between the scope check and the
            # open isn't caught, and O_CREAT may first create an empty file
            # outside the allowed folders. It needs a concurrent local writer
            # in the library.
            fd = os.open(path, flags, 0o666)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise MirrorError(
                f"mirror staging path ({path}) must not be a symbolic link"
            ) from exc
        raise
    finally:
        if folder is not None:
            os.close(folder)
    try:
        opened = os.fstat(fd)
        if not stat.S_ISREG(opened.st_mode):
            raise MirrorError(f"mirror staging path ({path}) is not a regular file")
        if flags & (os.O_WRONLY | os.O_RDWR) and opened.st_nlink != 1:
            raise MirrorError(f"mirror staging path ({path}) has another hard link")
        if not relative:
            named = os.lstat(path)
            if is_reparse_link(named) or not os.path.samestat(named, opened):
                raise MirrorError(f"mirror staging path ({path}) changed when opened")
        return os.fdopen(fd, mode)
    except BaseException:
        os.close(fd)
        raise


def mirror_chunks(
    entry: dict[str, Any],
    directory: Path,
    cancel_event: CancelEvent | None = None,
    progress_callback: ProgressCallback | None = None,
    use_cache: bool = True,
    *,
    assembled: Path | None = None,
    large: bool = True,
    keep_staged: bool = False,
) -> Iterator[bytes]:
    """Verify each part before yielding; reject a corrupt concatenation too.

    Streaming consumers must discard derived output on error. File consumers
    may retain assembled bytes: only the verified complete prefix is reused.
    Directory is stable per destination so URL-bound partials survive retries.
    Download one <=1.9 GB part at a time, retaining interrupted part state.
    Streaming callers can retain parts that were already staged until their
    derived output has been published, without keeping newly fetched parts.
    """
    from wgsextract_cli.core.ref_library.downloads import (
        download_file,
        verify_download_sha256,
    )

    digest = hashlib.sha256()
    size = 0
    start = 0
    _check_staging(directory)
    directory.mkdir(parents=True, exist_ok=True)
    if assembled is not None:
        with _open_staged(assembled, os.O_RDWR, "r+b") as saved:
            for pinned in entry["parts"]:
                checksum = hashlib.sha256()
                candidate = digest.copy()
                remaining = pinned["size"]
                while remaining:
                    if cancel_event and cancel_event.is_set():
                        raise MirrorError("download cancelled")
                    chunk = saved.read(min(1 << 20, remaining))
                    if not chunk:
                        break
                    remaining -= len(chunk)
                    checksum.update(chunk)
                    candidate.update(chunk)
                if remaining or checksum.hexdigest() != pinned["sha256"]:
                    break
                digest = candidate
                size += pinned["size"]
                start += 1
            saved.truncate(size)
        if size and progress_callback:
            progress_callback(size, entry["size"], 0.0)
    for index, pinned in enumerate(entry["parts"][start:], start=start):
        part = directory / f"part{index:04d}"
        if cancel_event and cancel_event.is_set():
            raise MirrorError("download cancelled")

        def progress(
            current: int, total: int, speed: float, offset: int = size
        ) -> None:
            if progress_callback:
                progress_callback(offset + current, entry["size"], speed)

        _check_staging(*_part_staging(part))
        complete = part.is_file() and verify_download_sha256(
            str(part), pinned["sha256"]
        )
        if not complete and not download_file(
            pinned["url"],
            str(part),
            progress if progress_callback else None,
            cancel_event,
            expected_sha256=pinned["sha256"],
            use_mirrors=False,
            use_cache=use_cache,
            large=large,
        ):
            raise MirrorError(f"could not verify {pinned['url']}")
        with _open_staged(part, os.O_RDONLY, "rb") as source:
            matches = os.fstat(source.fileno()).st_size == pinned["size"]
            while matches and (chunk := source.read(1 << 20)):
                if cancel_event and cancel_event.is_set():
                    raise MirrorError("download cancelled")
                digest.update(chunk)
                size += len(chunk)
                yield chunk
        if not matches:
            # Closed first: Windows can't delete an open file.
            part.unlink()
            raise MirrorError(f"size mismatch for {pinned['url']}")
        if not (keep_staged and complete):
            part.unlink()
    if digest.hexdigest() != entry["sha256"] or size != entry["size"]:
        raise MirrorError("assembled resource checksum or size mismatch")


def download_mirror(
    entry: dict[str, Any],
    dest: str,
    progress_callback: ProgressCallback | None,
    cancel_event: CancelEvent | None,
    expected_sha256: str | None,
    use_cache: bool = True,
    *,
    large: bool = True,
    verify: Callable[[Path], None] | None = None,
    resume_for: str | None = None,
) -> bool:
    target = Path(dest)
    resume_for = resume_for or dest
    work = Path(resume_for + ".mirror")
    staged = work / "assembled"
    if expected_sha256 and expected_sha256.lower() != entry["sha256"]:
        logging.warning("MIRROR_FALLBACK: mirror differs from requested SHA-256.")
        return False
    require_mirror_staging(entry, work)
    try:
        work.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        with _open_staged(staged, flags, "ab") as output:
            for chunk in mirror_chunks(
                entry,
                work,
                cancel_event,
                progress_callback,
                use_cache,
                assembled=staged,
                large=large,
            ):
                output.write(chunk)
        if verify is not None:
            verify(staged)
        staged.replace(target)
    except (OSError, WGSExtractError) as exc:
        if not (cancel_event and cancel_event.is_set()):
            logging.warning(
                "MIRROR_FALLBACK: %s mirror failed (%s); trying upstream %s.",
                entry["id"],
                exc,
                entry["upstream_url"],
            )
        return False
    try:
        shutil.rmtree(work)
        for suffix in (".partial", ".partial.source", ".partial.segments"):
            Path(resume_for + suffix).unlink(missing_ok=True)
    except OSError as exc:
        logging.warning(
            "MIRROR_CLEANUP: %s installed, but cleanup failed: %s", entry["id"], exc
        )
    return True
