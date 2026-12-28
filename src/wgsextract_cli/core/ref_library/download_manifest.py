"""Local integrity records for downloads without a publisher checksum."""

import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.atomic_output import (
    atomic_write,
    output_publication_scope,
    publication_lock,
    publish_output_set,
)
from wgsextract_cli.core.conversion_evidence import fd_change_time
from wgsextract_cli.core.download_progress import CancelEvent, DownloadCancelled
from wgsextract_cli.core.execution_context import current
from wgsextract_cli.core.online_only import reference_read
from wgsextract_cli.core.paths import (
    is_cloud_offline,
    stat_file_identity,
    stat_identity_time_ns,
)
from wgsextract_cli.core.ref_library.download_watch import (
    can_reuse_watched,
    flush_mapped_writes,
    watch_writes,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.storage_placement import reliable_change_times
from wgsextract_cli.core.utils import WGSExtractError

_METHOD = "trust-on-first-use"

# (resolved_path, dev, ino, size, mtime_ns, identity_time_ns, change_time)
DigestCacheKey = tuple[str, int, int, int, int, int, int]
_DIGEST_CACHE_MAX = 256
# Leave descriptor room for the rest of the command.
_WATCH_MAX = 32
_MAX_UNSTABLE_HASH_RETRIES = 2


@dataclass
class _Digest:
    key: DigestCacheKey
    sha256: str
    dirty: Callable[[], bool] | None
    resources: ExitStack

    def unchanged(self, key: DigestCacheKey, reliable: bool, *, reuse: bool) -> bool:
        """Raises OSError if the watch failed, so cannot tell."""
        if self.key != key:
            return False
        if self.dirty is None:
            return reliable
        if reuse and not can_reuse_watched(key[0], key[1], key[2]):
            return False
        return not self.dirty()


_DIGEST_CACHE: OrderedDict[str, _Digest] = OrderedDict()
_DIGEST_CACHE_LOCK = threading.Lock()
_HASH_LOCKS = [threading.Lock() for _ in range(64)]
# File times advance in steps: 15.6 ms on Windows, up to 10 ms on Linux.
_FILE_TIME_STEP_NS = 20_000_000
_WINDOWS_EPOCH_NS = 11_644_473_600 * 10**9


def _same_file_snapshot(first: os.stat_result, second: os.stat_result) -> bool:
    """Whether two stat results describe the same regular file generation."""
    return stat.S_ISREG(first.st_mode) == stat.S_ISREG(
        second.st_mode
    ) and stat_file_identity(first) == stat_file_identity(second)


def _try_stat(path: Path) -> os.stat_result | None:
    try:
        return os.stat(path)
    except OSError:
        return None


def _path_change_time(resolved: str, expected: os.stat_result) -> int | None:
    """Return kernel change time for ``resolved``, or None when unavailable.

    POSIX ``st_ctime_ns`` is kernel change time. Windows ``st_ctime_ns`` on
    pathname stat is creation time, so query NTFS ``FileBasicInfo.ChangeTime``
    on an opened handle and return None (bypassing caching) if unavailable.
    """
    if sys.platform != "win32":
        return expected.st_ctime_ns
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(resolved, flags)
    except OSError:
        return None
    try:
        opened = os.fstat(fd)
        if (
            not stat.S_ISREG(opened.st_mode)
            or is_cloud_offline(opened)
            or not _same_file_snapshot(opened, expected)
        ):
            return None
        change_time = fd_change_time(fd)
        if change_time is None:
            return None
        after = os.fstat(fd)
        if (
            not _same_file_snapshot(after, expected)
            or after.st_ctime_ns != opened.st_ctime_ns
        ):
            return None
        return change_time
    except OSError:
        return None
    finally:
        os.close(fd)


def _change_time_ns(change_time: int) -> int:
    """A digest key's change time as nanoseconds since 1970."""
    if sys.platform == "win32":
        return change_time * 100 - _WINDOWS_EPOCH_NS
    return change_time


def _outlast_file_time_step(change_time: int) -> None:
    """Wait until a later write to a file changed at ``change_time`` must get a
    later time. A same-size rewrite within one step would look unchanged."""
    remaining = _change_time_ns(change_time) + _FILE_TIME_STEP_NS - time.time_ns()
    if remaining > 0:
        time.sleep(min(remaining, _FILE_TIME_STEP_NS) / 1e9)


def digest_cache_key(path: Path) -> DigestCacheKey | None:
    """Snapshot identity, not a guarantee that timestamps reveal every write."""
    try:
        resolved = str(path.resolve())
        info = os.stat(resolved)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or is_cloud_offline(info) or not info.st_ino:
        return None
    change_time = _path_change_time(resolved, info)
    if change_time is None:
        return None
    _outlast_file_time_step(change_time)
    return (
        resolved,
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        stat_identity_time_ns(info),
        change_time,
    )


def _verification_snapshot(path: Path) -> tuple[DigestCacheKey | None, bool]:
    """Return the key and whether its times can be used without a watch."""
    # Linux timestamps can miss a second write to an already dirty page, even
    # after unmapping. Require both the writer lease probe and the close watch.
    # Windows ChangeTime alone cannot rule out mapped writes either.
    if sys.platform != "darwin" or not reliable_change_times([path]):
        return digest_cache_key(path), False
    try:
        resolved = str(path.resolve())
        before = os.stat(resolved)
        if not stat.S_ISREG(before.st_mode) or is_cloud_offline(before):
            return None, False
        flushed = flush_mapped_writes(resolved, before.st_dev, before.st_ino)
    except OSError:
        return None, False
    key = digest_cache_key(path)
    return key, (
        key is not None
        and key[:3] == (resolved, flushed.st_dev, flushed.st_ino)
        and key[6] % 10**9 != 0
    )


def clear_digest_cache() -> None:
    """Drop all memoized trust-on-first-use file digests."""
    with _DIGEST_CACHE_LOCK:
        while _DIGEST_CACHE:
            _DIGEST_CACHE.popitem()[1].resources.close()


def _reset_after_fork() -> None:
    global _DIGEST_CACHE_LOCK, _HASH_LOCKS
    _DIGEST_CACHE_LOCK = threading.Lock()
    _HASH_LOCKS = [threading.Lock() for _ in _HASH_LOCKS]
    clear_digest_cache()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_after_fork)


def cached_file_sha256(
    dest: Path, cancel: CancelEvent | None, *, watched_only: bool = False
) -> str:
    """Return ``dest``'s SHA-256, reusing an entry only after checking for writes.

    ``watched_only`` requires a write watch even when macOS can flush mapped
    writes and check the resulting file times.
    """
    with reference_read(dest):
        lock = _HASH_LOCKS[hash(dest.resolve()) % len(_HASH_LOCKS)]
    while not lock.acquire(timeout=0.1):
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(f"Checksum cancelled for {dest.name}.")
    try:
        return _verify_snapshot(dest, cancel, watched_only)
    finally:
        lock.release()


def _remember(entry: _Digest) -> None:
    with _DIGEST_CACHE_LOCK:
        previous = _DIGEST_CACHE.pop(entry.key[0], None)
        if previous is not None:
            previous.resources.close()
        entry.resources = entry.resources.pop_all()
        _DIGEST_CACHE[entry.key[0]] = entry
        if entry.dirty is not None:
            watched = [p for p, item in _DIGEST_CACHE.items() if item.dirty is not None]
            if len(watched) > _WATCH_MAX:
                _DIGEST_CACHE.pop(watched[0]).resources.close()
        while len(_DIGEST_CACHE) > _DIGEST_CACHE_MAX:
            _DIGEST_CACHE.popitem(last=False)[1].resources.close()


def _verify_snapshot(dest: Path, cancel: CancelEvent | None, watched_only: bool) -> str:
    changes = 0
    # Cleared when a watch fails, to verify once more without one.
    watch = True
    while changes <= _MAX_UNSTABLE_HASH_RETRIES:
        if cancel is not None and cancel.is_set():
            raise DownloadCancelled(f"Checksum cancelled for {dest.name}.")
        with ExitStack() as resources:
            with reference_read(dest):
                key, reliable = _verification_snapshot(dest)
                if key is None:
                    before_stat = _try_stat(dest)
                else:
                    with _DIGEST_CACHE_LOCK:
                        cached = _DIGEST_CACHE.pop(key[0], None)
                        if cached is not None:
                            try:
                                same = cached.unchanged(key, reliable, reuse=True)
                            except OSError:
                                same = watch = False
                            if same and (cached.dirty is not None or not watched_only):
                                _DIGEST_CACHE[key[0]] = cached
                                return cached.sha256
                            cached.resources.close()
                    dirty = (
                        None
                        if reliable or not watch
                        else watch_writes(
                            Path(key[0]), resources, device=key[1], inode=key[2]
                        )
                    )
            # Windows volume IDs vary by query; see stat_file_identity.
            inode = key and (0 if os.name == "nt" else key[1], key[2])
            try:
                actual, _ = file_digest(dest, cancel, inode=inode)
            except _FileReplaced:
                changes += 1
                continue
            with reference_read(dest):
                if key is None:
                    after_stat = _try_stat(dest)
                    if before_stat is None or (
                        after_stat is not None
                        and _same_file_snapshot(before_stat, after_stat)
                        and after_stat.st_ctime_ns == before_stat.st_ctime_ns
                    ):
                        return actual
                    changes += 1
                    continue
                if _verification_snapshot(dest) != (key, reliable):
                    changes += 1
                    continue
                if dirty is None and not reliable:
                    return actual
                entry = _Digest(key, actual, dirty, resources)
                try:
                    same = entry.unchanged(key, reliable, reuse=False)
                except OSError:
                    watch = False
                    continue
                if not same:
                    changes += 1
                    continue
                _remember(entry)
                return actual
    raise OSError(f"File changed while computing SHA-256: {dest}")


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
    record = _read_record(dest)
    if record is None:
        return None
    if (
        url is not None
        and hashlib.sha256(url.encode()).hexdigest() != record["url_sha256"]
    ):
        raise WGSExtractError(
            f"{manifest_path(dest)} records a different download URL. Use a new "
            "destination for a different source."
        )
    return str(record["sha256"])


def _read_record(dest: Path) -> dict[str, object] | None:
    """``dest``'s validated download record, or None if it has none."""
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
    return record


class _FileReplaced(OSError):
    """The path no longer names the file whose digest was requested."""


def file_digest(
    path: Path,
    cancel: CancelEvent | None = None,
    *,
    inode: tuple[int, int] | None = None,
) -> tuple[str, int]:
    """Compute SHA-256 and size, retrying boundedly if the file changes mid-read.

    ``inode`` is the start of the ``stat_file_identity`` that ``path`` must keep.
    """
    with reference_read(path):
        for _ in range(_MAX_UNSTABLE_HASH_RETRIES + 1):
            if cancel is not None and cancel.is_set():
                raise DownloadCancelled(f"Checksum cancelled for {path.name}.")
            before_path = os.stat(path)
            if inode is not None and stat_file_identity(before_path)[:2] != inode:
                raise _FileReplaced(f"File replaced before hashing: {path}")
            with path.open("rb") as stream:
                fd = stream.fileno()
                before_fd = os.fstat(fd)
                before_change = fd_change_time(fd)
                if not _same_file_snapshot(before_path, before_fd):
                    continue
                digest, size = stream_digest(stream, cancel, name=path.name)
                after_fd = os.fstat(fd)
                after_change = fd_change_time(fd)
                after_path = os.stat(path)
            if (
                (not stat.S_ISREG(before_fd.st_mode) or size == before_fd.st_size)
                and _same_file_snapshot(before_fd, after_fd)
                and after_fd.st_ctime_ns == before_fd.st_ctime_ns
                and after_change == before_change
                and _same_file_snapshot(before_path, after_path)
                and after_path.st_ctime_ns == before_path.st_ctime_ns
                and _same_file_snapshot(after_fd, after_path)
            ):
                return digest, size
    raise OSError(f"File changed while computing SHA-256: {path}")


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


def verify_if_recorded(
    dest: Path, *, url: str | None = None, actual_sha256: str | None = None
) -> bool:
    """Verify a managed download offline; leave user-supplied files alone."""
    expected = recorded_sha256(dest, url=url)
    if expected is None:
        return False
    if not read_scope.may_follow(dest):
        raise WGSExtractError(f"{dest} is outside the allowed folders.")
    actual = (
        cached_file_sha256(dest, current().cancel)
        if actual_sha256 is None
        else actual_sha256
    )
    if actual != expected:
        raise ManifestMismatch(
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


def verify_indexed_download(dest: Path, *, actual_sha256: str | None = None) -> None:
    """Verify the payload and indexes; reuse a freshly computed payload digest."""
    for path in indexed_download_files(dest):
        verify_if_recorded(path, actual_sha256=actual_sha256 if path == dest else None)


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


def _recompression_source(url: str, source_sha256: str) -> str:
    """The source a recompression record names: ``url``'s download with SHA-256
    ``source_sha256``. A plain download record names only ``url``."""
    return hashlib.sha256(
        json.dumps(["bgzf", url, source_sha256.lower()]).encode()
    ).hexdigest()


def record_recompressed_download(
    installed: Path, url: str, source_sha256: str, digest: tuple[str, int]
) -> None:
    """Record ``installed``, whose SHA-256 and size are ``digest``, as BGZF made
    in place from ``url``'s download verified as ``source_sha256``."""
    sha256, size = digest
    _write_staged_record(
        installed,
        {
            "verification": _METHOD,
            "url_sha256": _recompression_source(url, source_sha256),
            "sha256": sha256,
            "size": size,
            "etag": None,
        },
    )


def recorded_recompression_sha256(
    installed: Path, url: str, source_sha256: str
) -> str | None:
    """The SHA-256 recorded for ``installed`` as BGZF made from ``url``'s
    download verified as ``source_sha256``; None for any other record."""
    record = _read_record(installed)
    if record is None or record["url_sha256"] != _recompression_source(
        url, source_sha256
    ):
        return None
    return str(record["sha256"])


def _write_staged_record(installed: Path, record: dict[str, object]) -> None:
    atomic_write(
        manifest_path(installed),
        (json.dumps(record, indent=2) + "\n").encode(),
        new_mode=0o644,
    )
