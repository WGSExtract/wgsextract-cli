"""Bind conversion jobs to the files they actually read and published."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO, TYPE_CHECKING, ClassVar, Protocol, TypedDict

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.operation_signals import checkpoint, report
from wgsextract_cli.core.paths import stat_identity_time_ns
from wgsextract_cli.core.result_files import FINGERPRINT_PREFIX, FULL_FINGERPRINT_LIMIT

if TYPE_CHECKING:
    from wgsextract_cli.core.results import CommandResult

_FINGERPRINT_BLOCK = FULL_FINGERPRINT_LIMIT // 3


CONVERSION_OPS = frozenset(
    {"bam/to-bam", "bam/to-cram", "bam/unalign", "bam/to-ubam", "reads/subset"}
)
_ARTIFACT_ROLES = {
    "alignment",
    "fastq_r1",
    "fastq_r2",
    "fastq_single",
    "unaligned_bam",
    "subset_bam",
}


class FileStat(TypedDict):
    size: int
    mtime_ns: int
    ctime_ns: int
    device: int
    inode: int


class _FileIdentityRequired(FileStat):
    path: str


class FileIdentity(_FileIdentityRequired, total=False):
    sha256: str
    fingerprint: str


class ConversionEvidence(TypedDict):
    source: list[FileIdentity]
    outputs: list[FileIdentity]
    index: FileIdentity | None
    reference: str | None
    ineligible: str | None


class _ConversionCommand(Protocol):
    COMMAND: ClassVar[str]


def stat_values(info: os.stat_result) -> FileStat:
    return {
        "size": info.st_size,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": stat_identity_time_ns(info),
        "device": info.st_dev,
        "inode": info.st_ino,
    }


def checked_stat(path: Path) -> FileStat:
    if "##idx##" in str(path) or not read_scope.may_follow(path):
        raise CodedError("conversion_changed", f"Path is not allowed: {path}")
    try:
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or not info.st_ino
            or path.resolve(strict=True) != path
        ):
            raise CodedError(
                "conversion_changed", f"Not a regular file at its direct path: {path}"
            )
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot access {path}: {exc}") from exc
    return stat_values(info)


def _build_identity(
    path: Path,
    info: FileStat,
    *,
    sha256: str | None = None,
    fingerprint: str | None = None,
) -> FileIdentity:
    record: FileIdentity = {
        "path": str(path),
        "size": info["size"],
        "mtime_ns": info["mtime_ns"],
        "ctime_ns": info["ctime_ns"],
        "device": info["device"],
        "inode": info["inode"],
    }
    if sha256 is not None:
        record["sha256"] = sha256
    if fingerprint is not None:
        record["fingerprint"] = fingerprint
    return record


def stat_identity(path: Path) -> FileIdentity:
    return _build_identity(path, checked_stat(path))


def fingerprint_windows(size: int) -> tuple[tuple[int, int], ...]:
    """Byte ranges covered by ``wgse-fp1`` (monotonic, non-overlapping)."""
    if size <= FULL_FINGERPRINT_LIMIT:
        return ((0, size),)
    mid = (size - _FINGERPRINT_BLOCK) // 2
    return (
        (0, _FINGERPRINT_BLOCK),
        (mid, mid + _FINGERPRINT_BLOCK),
        (size - _FINGERPRINT_BLOCK, size),
    )


def update_windowed_fingerprint(
    digest: hashlib._Hash,
    windows: tuple[tuple[int, int], ...],
    offset: int,
    chunk: bytes,
) -> None:
    """Feed the bytes of ``chunk`` at ``offset`` that overlap ``windows``."""
    end = offset + len(chunk)
    view = memoryview(chunk)
    for win_start, win_end in windows:
        if win_end <= offset:
            continue
        if win_start >= end:
            break
        lo = max(offset, win_start) - offset
        hi = min(end, win_end) - offset
        digest.update(view[lo:hi])


def _read_exact_fd(stream: IO[bytes], size: int) -> bytes:
    """Read up to ``size`` bytes from a binary file stream."""
    chunks: list[bytes] = []
    remaining = size
    while remaining > 0:
        data = stream.read(remaining)
        if not data:
            break
        checkpoint()
        chunks.append(data)
        remaining -= len(data)
    return chunks[0] if len(chunks) == 1 else b"".join(chunks)


def fast_identity(path: Path) -> FileIdentity:
    """TOCTOU-safe stat + sampled ``wgse-fp1`` fingerprint (at most 3 MiB read)."""
    before = checked_stat(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    size = before["size"]
    fp = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    try:
        with os.fdopen(
            os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb"
        ) as stream:
            opened = os.fstat(stream.fileno())
            if stat_values(opened) != before:
                raise _changed(path)
            for win_start, win_end in fingerprint_windows(size):
                if win_start:
                    stream.seek(win_start)
                want = win_end - win_start
                data = _read_exact_fd(stream, want)
                if len(data) != want:
                    raise _changed(path)
                fp.update(data)
            after = os.fstat(stream.fileno())
            if stat_values(after) != before or after.st_ctime_ns != opened.st_ctime_ns:
                raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise _changed(path)
    return _build_identity(
        path, before, fingerprint=FINGERPRINT_PREFIX + fp.hexdigest()
    )


def identity(path: Path) -> FileIdentity:
    """TOCTOU-safe full-file SHA-256 + ``wgse-fp1`` fingerprint in one pass."""
    before = checked_stat(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    size = before["size"]
    digest = hashlib.sha256()
    fp = hashlib.sha256(b"wgse-fp1\0" + str(size).encode() + b"\0")
    windows = fingerprint_windows(size)
    offset = 0
    try:
        with os.fdopen(
            os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb"
        ) as stream:
            opened = os.fstat(stream.fileno())
            if stat_values(opened) != before:
                raise _changed(path)
            while chunk := stream.read(4 << 20):
                checkpoint()
                digest.update(chunk)
                update_windowed_fingerprint(fp, windows, offset, chunk)
                offset += len(chunk)
            if offset != size:
                raise _changed(path)
            after = os.fstat(stream.fileno())
            if stat_values(after) != before or after.st_ctime_ns != opened.st_ctime_ns:
                raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise _changed(path)
    return _build_identity(
        path,
        before,
        sha256=digest.hexdigest(),
        fingerprint=FINGERPRINT_PREFIX + fp.hexdigest(),
    )


def _changed(path: Path) -> CodedError:
    return CodedError(
        "conversion_changed", f"File changed since conversion or verification: {path}"
    )


def identity_matches(measured: FileIdentity, expected: FileIdentity) -> bool:
    """Whether every recorded identity field shared by both records agrees."""
    for key in ("path", "size", "mtime_ns", "ctime_ns", "device", "inode"):
        if measured.get(key) != expected.get(key):
            return False
    if (
        "fingerprint" in expected
        and "fingerprint" in measured
        and measured["fingerprint"] != expected["fingerprint"]
    ):
        return False
    if (
        "sha256" in expected
        and "sha256" in measured
        and measured["sha256"] != expected["sha256"]
    ):
        return False
    return True


def require_current(
    files: list[FileIdentity],
    *,
    full: bool = False,
    verify_fingerprint: bool = False,
) -> None:
    for item in files:
        path = Path(item["path"])
        if full and "sha256" in item:
            if not identity_matches(identity(path), item):
                raise _changed(path)
        elif (full or verify_fingerprint) and "fingerprint" in item:
            if not identity_matches(fast_identity(path), item):
                raise _changed(path)
        elif verify_fingerprint and "sha256" in item:
            if not identity_matches(identity(path), item):
                raise _changed(path)
        else:
            if any(item.get(key) != value for key, value in checked_stat(path).items()):
                raise _changed(path)


def _ineligible(params: _ConversionCommand, sources: Sequence[Path]) -> str | None:
    suffixes = {"bam to-bam": ".cram", "bam to-cram": ".bam"}
    expected = suffixes.get(params.COMMAND)
    if not expected or getattr(params, "region", None) or getattr(params, "gene", None):
        return "lossy_conversion"
    if len(sources) != 1 or sources[0].suffix.lower() != expected:
        return "unsupported_format"
    return None


@contextmanager
def capture_conversion(
    params: _ConversionCommand, result: CommandResult
) -> Iterator[None]:
    """An unavailable receipt must not break the conversion itself."""
    from wgsextract_cli.core.alignment.samtools_commands import written_index

    source_paths = [
        path
        for name in ("input", "r1", "r2")
        if isinstance(path := getattr(params, name, None), Path)
    ]
    reason = _ineligible(params, source_paths)
    record_file = fast_identity if reason is None else stat_identity
    try:
        report("conversion_source", "Recording the source file identity.")
        sources = [record_file(path) for path in source_paths]
    except CodedError as exc:
        result.warn("conversion_evidence_unavailable", str(exc))
        sources = []
    yield
    if not sources:
        return
    try:
        report("conversion_output", "Recording the converted file identity.")
        outputs = [
            record_file(Path(record.path))
            for record in result.outputs
            if record.role in _ARTIFACT_ROLES
        ]
        if not outputs:
            return
        ref = result.provenance.reference
        evidence: ConversionEvidence = {
            "source": sources,
            "outputs": outputs,
            "index": fast_identity(Path(written_index(outputs[0]["path"])))
            if reason is None
            else None,
            "reference": ref.path if ref else None,
            "ineligible": reason,
        }
        result.set_details({**(result.details or {}), "conversion": evidence})
    except CodedError as exc:
        result.warn("conversion_evidence_unavailable", str(exc))
