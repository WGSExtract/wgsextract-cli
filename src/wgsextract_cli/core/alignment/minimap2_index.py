"""One verified, single-part minimap2 index per long-read preset."""

import hashlib
import json
import logging
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from glob import escape
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core import execution_context, online_only, read_scope
from wgsextract_cli.core.alignment import memory
from wgsextract_cli.core.atomic_output import (
    _pin_file,
    atomic_write,
    move_new_file,
    publish_output_set,
)
from wgsextract_cli.core.dev_download_cache import wgsextract_cache_root
from wgsextract_cli.core.download_progress import DownloadCancelled
from wgsextract_cli.core.errors import WGSExtractError
from wgsextract_cli.core.native_aligners import NativeAligner
from wgsextract_cli.core.operation_signals import cancel_event, checkpoint
from wgsextract_cli.core.ref_library.download_manifest import (
    DigestCacheKey,
    cached_file_sha256,
    digest_cache_key,
    file_digest,
)
from wgsextract_cli.core.ref_library.index_retirement import (
    Pair,
    VerifiedFile,
    report_interrupted_removal,
)
from wgsextract_cli.core.ref_library.metadata_io import read_fai_lengths
from wgsextract_cli.core.result_context import warn
from wgsextract_cli.core.storage_placement import reliable_change_times
from wgsextract_cli.core.utils import run_command

# Only the upstream engine and its native build qualified on identical records.
_ENGINE = "2.31-r1302"
# k, w, flags (bit zero is homopolymer compression). No --idx-no-seq.
_PARAMETERS = {"map-ont": (15, 10, 0), "map-pb": (19, 10, 1), "map-hifi": (19, 19, 0)}
_HEADER = struct.Struct("<4s5I")
_LIMIT = 8192


def _parameters(preset: str) -> dict[str, object]:
    k, w, flags = _PARAMETERS[preset]
    return {
        "schema": 1,
        "engine": _ENGINE,
        "preset": preset,
        "k": k,
        "w": w,
        "flags": flags,
        "H": bool(flags),
        "bucket_bits": 14,
        "I": 8_000_000_000,
        "parts": 1,
    }


def _engine(native: NativeAligner | None) -> str:
    version = (
        native.engine_version
        if native
        else run_command(["minimap2", "--version"], capture_output=True).stdout.strip()
    )
    if version != _ENGINE:
        raise ValueError(f"unverified minimap2 engine {version}; expected {_ENGINE}")
    return f"{native.binary} {native.version}; {version}" if native else version


def _inspect(
    index: Path, preset: str, lengths: dict[str, int], size: int, *, full: bool
) -> None:
    """Walk MMI v2 as mm_idx_load does, without allocating vectors from file counts."""
    k, w, flags = _PARAMETERS[preset]
    with index.open("rb") as stream:
        if not lengths or size < _HEADER.size:
            raise ValueError("truncated index or missing reference dictionary")
        magic, window, mer, bits, count, options = _HEADER.unpack(
            _read(stream, _HEADER.size, size)
        )
        if (magic, window, mer, bits, options) != (b"MMI\x02", w, k, 14, flags):
            raise ValueError("wrong MMI version or preset parameters")
        if count != len(lengths):
            raise ValueError("multi-part index or different reference dictionary")
        if not full:
            return
        for name, length in lengths.items():
            n = _read(stream, 1, size)[0]
            if _read(stream, n, size) != name.encode() or _uint(stream, size) != length:
                raise ValueError("different reference dictionary")
        for bucket in range(1 << bits):
            if not bucket % 1024:
                checkpoint()
            # Occurrence vector, then pairs of 64-bit keys and values.
            for width in (8, 16):
                offset = _uint(stream, size) * width + stream.tell()
                if offset > size:
                    raise ValueError("truncated bucket")
                stream.seek(offset)
        end = stream.tell() + ((sum(lengths.values()) + 7) // 8) * 4
        if end > size:
            raise ValueError("truncated packed sequence")
        if end != size:
            raise ValueError("multi-part index or trailing bytes")


def _read(stream: BinaryIO, n: int, size: int) -> bytes:
    if n > size - stream.tell():
        raise ValueError("truncated MMI")
    data = stream.read(n)
    if len(data) != n:
        raise ValueError("truncated MMI")
    return data


def _uint(stream: BinaryIO, size: int) -> int:
    return int.from_bytes(_read(stream, 4, size), "little")


def _digest(path: Path, *, shared: bool = False) -> str:
    """``shared`` may reuse this run's digest of bytes proven unchanged since."""
    try:
        if shared:
            return cached_file_sha256(path, cancel_event(), watched_only=True)
        return file_digest(path, cancel_event())[0]
    except DownloadCancelled:
        checkpoint()
        raise


def _identity(path: Path) -> DigestCacheKey:
    # Python 3.12+ stat has the full Windows 128-bit file ID. The reference
    # digest key also checks ChangeTime on the handle, not creation time.
    if sys.platform == "win32" and sys.version_info < (3, 12):
        raise ValueError("full Windows file ID unavailable")
    key = digest_cache_key(path)
    if (
        key is None
        or not key[2]
        or key[3] < 0
        or not key[4]
        or not read_scope.may_follow(path)
        or not online_only.may_read(path)
    ):
        raise ValueError(f"cannot verify local file identity: {path}")
    return key


def _snapshot(ref: Path, index: Path) -> tuple[DigestCacheKey, ...]:
    return tuple(
        _identity(path)
        for path in (ref, index, Path(f"{index}.json"), Path(f"{ref}.fai"))
    )


class IndexChanged(WGSExtractError):
    """The mapper could have read a partially replaced index."""


@dataclass
class SavedIndex:
    path: Path
    reference_sha256: str
    index_sha256: str
    engine: str
    preset: str
    snapshot: tuple[DigestCacheKey, ...]

    def parameters(self) -> dict[str, str]:
        return {
            "path": str(self.path),
            "reference_sha256": self.reference_sha256,
            "index_sha256": self.index_sha256,
            "engine": self.engine,
        }

    def compatible(self, native: NativeAligner | None) -> bool:
        try:
            return self.engine == _engine(native)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def require_current(self, ref: str) -> None:
        if not self.current(ref):
            raise IndexChanged(
                f"Saved index or reference changed before alignment: {self.path}."
            )

    def require_reference(self, ref: str) -> None:
        if _digest(Path(ref)) != self.reference_sha256:
            raise WGSExtractError(
                "The reference changed. Restart with the intended FASTA."
            )

    @contextmanager
    def mapping(self, ref: str) -> Iterator[None]:
        """A post-run checksum cannot prove what minimap2 read at launch."""
        # Keep the inode resident through the final check. Linux exFAT may
        # assign a new number once minimap2 closes its last handle during sort.
        with ExitStack() as pins:
            try:
                with online_only.reference_read(self.path):
                    pinned = _pin_file(self.path, pins)
                self.require_current(ref)
                launch = self.snapshot
                if pinned is None or os.fstat(pinned.fileno()).st_ino != launch[1][2]:
                    raise IndexChanged(
                        f"Saved index changed before alignment: {self.path}."
                    )
            except OSError as error:
                raise IndexChanged(
                    f"Cannot hold saved index open: {self.path}: {error}"
                ) from error
            try:
                yield
            except (OSError, subprocess.SubprocessError, WGSExtractError):
                checkpoint()
                self._check_mapped(ref, launch)
                raise
            self._check_mapped(ref, launch)

    def _check_mapped(self, ref: str, launch: tuple[DigestCacheKey, ...]) -> None:
        fasta = Path(ref)
        try:
            observed = _snapshot(fasta, self.path)
            if observed == launch:
                return
            if observed[1] != launch[1]:
                raise ValueError("MMI identity changed")
            # Only ancillary files may be accepted again by content. Never
            # hash the MMI to accept a changed generation after a run.
            if observed[0] != launch[0]:
                self.require_reference(ref)
            if observed[2] != launch[2]:
                with online_only.reference_read(Path(f"{self.path}.json")):
                    reference_digest, index_digest, _ = _metadata(
                        self.path, self.preset
                    )
                if (reference_digest, index_digest) != (
                    self.reference_sha256,
                    self.index_sha256,
                ):
                    raise ValueError("metadata changed")
            if observed[3] != launch[3]:
                _inspect(
                    self.path,
                    self.preset,
                    read_fai_lengths(fasta),
                    launch[1][3],
                    full=True,
                )
            if observed != _snapshot(fasta, self.path):
                raise ValueError("changed during verification")
            self.snapshot = observed
        except (OSError, ValueError, RecursionError) as error:
            raise IndexChanged(
                f"Saved index or reference changed during alignment: {self.path} ({error})."
            ) from error

    def current(self, ref: str, *, force: bool = False) -> bool:
        try:
            # The stamp can be reused across runs only on trusted mounts.
            # Within one run, even slow volumes use the verified snapshot.
            if not force and self.snapshot == _snapshot(Path(ref), self.path):
                return True
            # faidx and a copied pair can change identity without changing
            # content. Do not accept a different valid generation mid-run.
            with (
                online_only.reference_read(self.path),
                online_only.reference_read(Path(f"{self.path}.json")),
            ):
                verified = _load(
                    Path(ref), self.path, self.preset, self.engine, force=True
                )
            if verified.parameters() != self.parameters():
                return False
            self.snapshot = verified.snapshot
            return True
        except (ValueError, RecursionError, OSError, WGSExtractError):
            return False

    def _cache(self) -> Path:
        key = hashlib.sha256(str(self.path.absolute()).encode()).hexdigest()
        return wgsextract_cache_root() / "minimap2" / f"{key}.verified"

    def _stamp(self) -> bytes:
        return hashlib.sha256(
            json.dumps(
                (
                    1,
                    self.snapshot,
                    self.engine,
                    self.reference_sha256,
                    self.index_sha256,
                )
            ).encode()
        ).digest()

    def cacheable(self) -> bool:
        # digest_cache_key starts with the resolved path, including when a
        # sidecar points to another volume.
        return reliable_change_times(Path(str(key[0])) for key in self.snapshot)

    def verified(self) -> bool:
        if not self.cacheable():
            return False
        try:
            with self._cache().open("rb") as cache:
                return cache.read(33) == self._stamp()
        except OSError:
            return False

    def remember(self) -> None:
        if execution_context.current().read_only or not self.cacheable():
            return
        try:
            cache = self._cache()
            cache.parent.mkdir(parents=True, exist_ok=True)
            atomic_write(cache, self._stamp(), new_mode=0o600)
        except OSError as error:
            logging.debug("Cannot cache minimap2 verification: %s", error)


def _metadata(
    index: Path, preset: str, *, orphan: bool = False
) -> tuple[str, str, int]:
    with Path(f"{index}.json").open("rb") as stream:
        data = stream.read(_LIMIT + 1)
    if len(data) > _LIMIT:
        raise ValueError("oversized index metadata")
    info = json.loads(data)
    if not isinstance(info, dict):
        raise ValueError("invalid index metadata")
    reference_digest = info.pop("reference_sha256", None)
    index_digest = info.pop("index_sha256", None)
    if not all(
        isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
        for v in (reference_digest, index_digest)
    ):
        raise ValueError("missing or invalid checksums")
    size = info.pop("size", None)
    if (
        type(size) is not int
        or size < _HEADER.size
        or (not orphan and index.stat().st_size != size)
    ):
        raise ValueError("wrong index size (truncated or replaced)")
    if json.dumps(info, sort_keys=True) != json.dumps(
        _parameters(preset), sort_keys=True
    ):
        raise ValueError(
            "index metadata does not match engine, preset, parameters or single-part requirement"
        )
    return reference_digest, index_digest, size


def owned_pair(index: Path, preset: str) -> Pair | None:
    """Check the file itself, even when its original FASTA is gone or stale."""
    manifest = Path(f"{index}.json")
    try:
        if any(p.is_symlink() or not p.is_file() for p in (index, manifest)):
            return None
        with online_only.reference_read(index), online_only.reference_read(manifest):
            before = (_identity(index), _identity(manifest))
            _, expected, _ = _metadata(index, preset)
            if _digest(index) == expected and before == (
                _identity(index),
                _identity(manifest),
            ):
                return VerifiedFile(index, before[0]), VerifiedFile(manifest, before[1])
            return None
    except (ValueError, RecursionError, OSError, WGSExtractError):
        return None


def _load(
    ref: Path, index: Path, preset: str, engine: str, *, force: bool = False
) -> SavedIndex:
    if not Path(f"{index}.json").is_file():
        raise ValueError(f"missing metadata file {index}.json")
    if not index.is_file():
        raise ValueError(f"missing index file {index}")
    snapshot = _snapshot(ref, index)
    reference_digest, index_digest, size = _metadata(index, preset)
    saved = SavedIndex(index, reference_digest, index_digest, engine, preset, snapshot)
    full = force or not saved.verified()
    if full:
        logging.info(
            "Verifying minimap2 index %s and reference %s (full checksums).", index, ref
        )
    _inspect(index, preset, read_fai_lengths(ref), size, full=full)
    if full:
        # Opening a reference on a watched drive usually hashed it already.
        if _digest(ref, shared=not force) != reference_digest:
            raise ValueError("reference checksum changed")
        if _digest(index) != index_digest:
            raise ValueError("index checksum changed")
    if snapshot != _snapshot(ref, index):
        raise ValueError("files changed during verification")
    if full:
        saved.remember()
    return saved


def select_index(
    ref: str, preset: str, native: NativeAligner | None = None
) -> SavedIndex | None:
    if preset not in _PARAMETERS:
        return None
    index = Path(f"{ref}.{preset}.mmi")
    manifest = Path(f"{index}.json")
    try:
        if not os.path.lexists(index) and not os.path.lexists(manifest):
            return None
        with online_only.reference_read(index), online_only.reference_read(manifest):
            return _load(Path(ref), index, preset, _engine(native))
    except (
        ValueError,
        RecursionError,
        OSError,
        WGSExtractError,
        subprocess.SubprocessError,
    ) as error:
        warn(
            "minimap2_index_invalid",
            f"Cannot use {index}: {error}. Checking whether building from the FASTA fits.",
        )
        return None


def _check_space(ref: Path, preset: str, bases: int) -> None:
    # hs38: 7.265/5.623/5.756 GB on disk, up to 12.47 GB RSS, 14.74 GB commit.
    disk = round(bases * (2.6 if preset == "map-ont" else 2.1)) + (1 << 20)
    ram = round(bases * 4.3) + (64 << 20)
    commit = bases * 5 + (64 << 20)
    free = shutil.disk_usage(ref.parent).free
    available = min(memory.available_memory(), memory.total_memory())
    logging.info(
        "Saved %s index: allow %.2f GB disk, %.2f GB RAM (%.2f GB Windows commit).",
        preset,
        disk / 1e9,
        ram / 1e9,
        commit / 1e9,
    )
    if free < disk:
        raise WGSExtractError(
            f"Need {disk:,} bytes of disk space beside {ref}; {free:,} available."
        )
    if available < ram:
        raise WGSExtractError(
            f"Need {ram:,} bytes of RAM; {available:,} available. {memory.MINIMAP2_BUILD_ADVICE}"
        )
    if sys.platform == "win32":
        limit = memory.windows_available_commit()
        if limit is not None and limit < commit:
            raise WGSExtractError(
                f"Need {commit:,} bytes of Windows commit; {limit:,} available. {memory.MINIMAP2_BUILD_ADVICE}"
            )


def build_index(ref: Path, preset: str, threads: int | None) -> None:
    """Caller holds reference_work_lock through faidx, build and publication."""
    if preset not in _PARAMETERS:
        raise WGSExtractError(f"Unsupported minimap2 index preset: {preset}")
    report_interrupted_removal(ref)
    prefix = f".{ref.name}.mmi-index-"
    for abandoned in ref.parent.glob(escape(prefix) + "*"):
        if abandoned.is_dir() and not abandoned.is_symlink():
            shutil.rmtree(abandoned)
    index = Path(f"{ref}.{preset}.mmi")
    sidecar = Path(f"{index}.json")
    previous: Pair | None = None
    orphan: VerifiedFile | None = None
    try:
        engine = _engine(None)
        if not os.path.lexists(index) and os.path.lexists(sidecar):
            # A crash after publishing the JSON but before the exclusive MMI
            # rename leaves only metadata. Never adopt an unrelated JSON.
            try:
                with online_only.reference_read(sidecar):
                    orphan = VerifiedFile(sidecar, _identity(sidecar))
                    if not orphan.unchanged():
                        raise ValueError("not a local metadata file")
                    _metadata(index, preset, orphan=True)
            except (ValueError, RecursionError, OSError, WGSExtractError) as error:
                raise WGSExtractError(
                    f"Cannot verify ownership of {sidecar}: {error}. Move it to a safe location before indexing."
                ) from error
        elif os.path.lexists(index):
            try:
                with (
                    online_only.reference_read(index),
                    online_only.reference_read(sidecar),
                ):
                    _load(ref, index, preset, engine)
                return
            except (ValueError, RecursionError, OSError, WGSExtractError) as error:
                previous = owned_pair(index, preset)
                if not previous:
                    raise WGSExtractError(
                        f"Cannot verify ownership of {index} and {sidecar}: {error}. Move the existing files to a safe location before indexing."
                    ) from error
        before = _identity(ref)
        lengths = read_fai_lengths(ref)
        _check_space(ref, preset, sum(lengths.values()))
        with tempfile.TemporaryDirectory(dir=ref.parent, prefix=prefix) as work:
            staged = Path(work) / "index.mmi"
            manifest = Path(work) / "index.json"
            run_command(
                ["minimap2", "-x", preset, "-t", str(threads or 2), "-d", staged, ref]
            )
            built = staged.stat()
            size = built.st_size
            _inspect(staged, preset, lengths, size, full=True)
            reference_digest = _digest(ref)
            index_digest = _digest(staged)
            info = dict(
                _parameters(preset),
                reference_sha256=reference_digest,
                index_sha256=index_digest,
                size=size,
            )
            manifest.write_text(
                json.dumps(info, indent=2) + "\n", encoding="utf-8", newline="\n"
            )
            if before != _identity(ref):
                raise ValueError("reference changed while indexing")
            checkpoint()
            if previous:

                def unchanged() -> None:
                    checkpoint()
                    if previous is None or not all(
                        item.unchanged() for item in previous
                    ):
                        raise ValueError(
                            f"Existing index changed during build; keeping {index}"
                        )

                publish_output_set(
                    {manifest: sidecar, staged: index}, checkpoint=unchanged
                )
            else:
                # Rename without copying even on exFAT, where hard links may fail.
                if orphan and (os.path.lexists(index) or not orphan.discard()):
                    raise ValueError(
                        f"Index or metadata changed during build; keeping {sidecar}"
                    )
                move_new_file(manifest, sidecar)
                move_new_file(staged, index)
        snapshot = _snapshot(ref, index)
        if before != snapshot[0]:
            raise ValueError("reference changed while publishing")
        published = index.stat()
        # File IDs can change on rename on FAT volumes.
        # Never stamp a different generation as already verified.
        if (
            os.path.samestat(built, published)
            and built.st_mtime_ns == published.st_mtime_ns
            and built.st_size == published.st_size
        ):
            SavedIndex(
                index, reference_digest, index_digest, engine, preset, snapshot
            ).remember()
    except ValueError as error:
        raise WGSExtractError(str(error)) from error
