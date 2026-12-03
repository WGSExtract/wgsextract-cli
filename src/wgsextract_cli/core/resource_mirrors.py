"""Audited, byte-identical release mirrors for explicit resource downloads."""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
from collections.abc import Callable, Iterator
from functools import cache
from pathlib import Path
from typing import Any

from wgsextract_cli.core.download_progress import CancelEvent, ProgressCallback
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
    directory.mkdir(parents=True, exist_ok=True)
    if assembled is not None:
        with assembled.open("r+b") as saved:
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
        if part.stat().st_size != pinned["size"]:
            part.unlink()
            raise MirrorError(f"size mismatch for {pinned['url']}")
        with part.open("rb") as source:
            while chunk := source.read(1 << 20):
                if cancel_event and cancel_event.is_set():
                    raise MirrorError("download cancelled")
                digest.update(chunk)
                size += len(chunk)
                yield chunk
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
    try:
        work.mkdir(parents=True, exist_ok=True)
        with staged.open("ab") as output:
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
