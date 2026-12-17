"""Local integrity records for downloads without a publisher checksum."""

import hashlib
import json
import os
import re
import stat
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import (
    atomic_write,
    output_publication_scope,
    publication_lock,
    publish_output_set,
)
from wgsextract_cli.core.download_progress import CancelEvent, DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import is_cloud_offline
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError

_METHOD = "trust-on-first-use"

_DigestCacheKey = tuple[str, int, int, int, int, int]
_DIGEST_CACHE_MAX = 256
_DIGEST_CACHE: OrderedDict[_DigestCacheKey, str] = OrderedDict()
_DIGEST_CACHE_LOCK = threading.Lock()


def _digest_cache_key(path: Path) -> _DigestCacheKey | None:
    """Stat-validated cache key for a local regular file, or None when uncacheable."""
    try:
        resolved = str(path.resolve())
        info = os.stat(resolved)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or is_cloud_offline(info):
        return None
    return (
        resolved,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def clear_digest_cache() -> None:
    """Drop all memoized trust-on-first-use file digests."""
    with _DIGEST_CACHE_LOCK:
        _DIGEST_CACHE.clear()


def _cached_file_sha256(dest: Path, cancel: CancelEvent | None) -> str:
    """Return ``dest``'s SHA-256, reusing a stat-validated in-memory entry."""
    if cancel is not None and cancel.is_set():
        raise DownloadCancelled(f"Checksum cancelled for {dest.name}.")
    key = _digest_cache_key(dest)
    if key is not None:
        with reference_read(dest), _DIGEST_CACHE_LOCK:
            cached = _DIGEST_CACHE.get(key)
            if cached is not None:
                _DIGEST_CACHE.move_to_end(key)
                return cached
    actual, _ = file_digest(dest, cancel)
    after_key = _digest_cache_key(dest)
    if key is not None and after_key == key:
        with _DIGEST_CACHE_LOCK:
            _DIGEST_CACHE[key] = actual
            _DIGEST_CACHE.move_to_end(key)
            while len(_DIGEST_CACHE) > _DIGEST_CACHE_MAX:
                _DIGEST_CACHE.popitem(last=False)
    return actual


class ManifestMismatch(WGSExtractError):
    """The downloaded bytes conflict with the prior recorded digest."""


def manifest_path(dest: Path) -> Path:
    return dest.with_name(f"{dest.name}.download.json")


def genome_source_manifest_folder(library: Path, genome_name: str) -> Path:
    return library / "manifests" / "downloads" / genome_name


def genome_source_manifest_key(library: Path, genome_name: str, url: str) -> Path:
    return (
        genome_source_manifest_folder(library, genome_name)
        / hashlib.sha256(url.encode()).hexdigest()
        / genome_name
    )


def recorded_sha256(dest: Path, *, url: str | None = None) -> str | None:
    path = manifest_path(dest)
    if not read_scope.may_follow(path):
        raise WGSExtractError(
            f"Download manifest {path} is outside the allowed folders."
        )
    try:
        with reference_read(path):
            record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise WGSExtractError(f"Cannot read download manifest {path}: {exc}") from exc
    if not isinstance(record, dict) or record.get("verification") != _METHOD:
        raise WGSExtractError(f"Invalid download manifest: {path}")
    sha256, source = record.get("sha256"), record.get("url_sha256")
    size, etag = record.get("size"), record.get("etag")
    if not (
        isinstance(sha256, str)
        and re.fullmatch(r"[a-f0-9]{64}", sha256)
        and isinstance(source, str)
        and re.fullmatch(r"[a-f0-9]{64}", source)
        and type(size) is int
        and size >= 0
        and (etag is None or isinstance(etag, str))
    ):
        raise WGSExtractError(f"Invalid download manifest: {path}")
    if url is not None and hashlib.sha256(url.encode()).hexdigest() != source:
        raise WGSExtractError(
            f"{path} records a different download URL. Use a new destination "
            "for a different source."
        )
    return sha256


def file_digest(path: Path, cancel: CancelEvent | None = None) -> tuple[str, int]:
    with reference_read(path), path.open("rb") as stream:
        return stream_digest(stream, cancel, name=path.name)


def stream_digest(
    stream: BinaryIO, cancel: CancelEvent | None = None, *, name: str
) -> tuple[str, int]:
    """SHA-256 and size of an open file, read from its start."""
    stream.seek(0)
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(4 << 20):
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(f"Checksum cancelled for {name}.")
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def warn_unpinned(dest: Path, sha256: str) -> None:
    warn(
        "download_trust_on_first_use",
        f"{dest.name}: no independent checksum verified; using SHA-256 "
        f"{sha256} from trust-on-first-use manifest {manifest_path(dest)}.",
        sha256=sha256,
        manifest=str(manifest_path(dest)),
    )


def publish_first_use(
    key: Path,
    dest: Path,
    staged: Path,
    url: str,
    etag: str,
    cancel: CancelEvent | None,
    *,
    digest: tuple[str, int],
    require_published: Callable[[], None],
    refresh: bool = False,
    warn_on_record: bool = True,
) -> None:
    """Publish ``staged``, whose SHA-256 and size are ``digest``, to ``dest``.

    ``require_published`` runs right after the rename, inside the publication
    lock. If it raises, the previous ``dest`` and manifest are restored and no
    new manifest is left.
    """
    sha256, size = digest
    record = {
        "verification": _METHOD,
        "url_sha256": hashlib.sha256(url.encode()).hexdigest(),
        "sha256": sha256,
        "size": size,
        "etag": etag or None,
    }
    path = manifest_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)

    def checkpoint() -> None:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(f"Checksum cancelled for {dest.name}.")

    with publication_lock(path, checkpoint=checkpoint):
        previous = recorded_sha256(key, url=url)
        if previous is None or (refresh and previous != sha256):
            data = (json.dumps(record, indent=2) + "\n").encode()
            with output_publication_scope():
                if path.parent == dest.parent:
                    with tempfile.TemporaryDirectory(
                        dir=dest.parent, prefix=".download-manifest-"
                    ) as work:
                        sidecar = Path(work, path.name)
                        atomic_write(sidecar, data, new_mode=0o644)

                        def finalize() -> None:
                            require_published()
                            checkpoint()

                        publish_output_set(
                            {sidecar: path, staged: dest},
                            checkpoint=checkpoint,
                            finalize=finalize,
                            allow_empty=True,
                            retain_staged_on_error=True,
                        )
                else:

                    def commit_manifest() -> None:
                        require_published()
                        checkpoint()
                        atomic_write(path, data, new_mode=0o644)

                    publish_output_set(
                        {staged: dest},
                        checkpoint=checkpoint,
                        finalize=commit_manifest,
                        allow_empty=True,
                        retain_staged_on_error=True,
                    )
        elif previous != sha256:
            raise ManifestMismatch(
                f"{dest.name} differs from the first-use SHA-256 in {path}."
            )
        else:
            publish_output_set(
                {staged: dest},
                checkpoint=checkpoint,
                finalize=require_published,
                preserve_permissions=False,
                allow_empty=True,
                retain_staged_on_error=True,
            )
    if warn_on_record:
        warn_unpinned(key, sha256)


def verify_if_recorded(dest: Path, *, url: str | None = None) -> bool:
    """Verify a managed download offline; leave user-supplied files alone."""
    expected = recorded_sha256(dest, url=url)
    if expected is None:
        return False
    if not read_scope.may_follow(dest):
        raise WGSExtractError(f"{dest} is outside the allowed folders.")
    actual = _cached_file_sha256(dest, current().cancel)
    if actual != expected:
        raise WGSExtractError(
            f"{dest} does not match the SHA-256 in {manifest_path(dest)}. "
            "Restore the original file or download it again from the same source."
        )
    warn_unpinned(dest, expected)
    return True


def indexed_download_files(
    dest: Path, *, is_file: Callable[[Path], bool] = Path.is_file
) -> Iterator[Path]:
    """The payload and existing indexes whose receipts are checked together."""
    yield dest
    for suffix in (".tbi", ".csi"):
        index = Path(f"{dest}{suffix}")
        if is_file(index):
            yield index


def verify_indexed_download(dest: Path) -> None:
    for path in indexed_download_files(dest):
        verify_if_recorded(path)


def stage_installed_manifest(
    source_key: Path, installed: Path, cancel: CancelEvent | None
) -> None:
    """Derive a record for installed bytes that differ from the raw download."""
    receipt = manifest_path(source_key)
    with reference_read(receipt):
        record = json.loads(receipt.read_text(encoding="utf-8"))
    record["sha256"], record["size"] = file_digest(installed, cancel)
    record["etag"] = None
    _write_staged_record(installed, record)


def stage_derived_manifest(
    installed: Path, source_urls: Sequence[str], cancel: CancelEvent | None
) -> None:
    """Record a locally built artifact without treating it as any single source."""
    digest, size = file_digest(installed, cancel)
    _write_staged_record(
        installed,
        {
            "verification": _METHOD,
            "url_sha256": hashlib.sha256(
                json.dumps(list(source_urls)).encode()
            ).hexdigest(),
            "sha256": digest,
            "size": size,
            "etag": None,
        },
    )


def _write_staged_record(installed: Path, record: dict[str, object]) -> None:
    atomic_write(
        manifest_path(installed),
        (json.dumps(record, indent=2) + "\n").encode(),
        new_mode=0o644,
    )
