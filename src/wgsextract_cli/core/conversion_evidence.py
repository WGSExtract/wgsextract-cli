"""Bind conversion jobs to the files they actually read and published."""

from __future__ import annotations

import hashlib
import os
import stat
import sys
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


CONVERSION_OPS = frozenset({"reads/convert", "reads/subset"})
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
    change_time: int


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


def fd_change_time(fd: int) -> int | None:
    """Return the Windows NTFS FileBasicInfo.ChangeTime for ``fd`` when available."""
    if sys.platform == "win32":
        from wgsextract_cli.core.windows_no_reparse import windows_change_time_fd

        return windows_change_time_fd(fd)
    return None


def _path_change_time(path: Path, expected: FileStat) -> int | None:
    """Query the Windows change time without reading file data."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_BINARY", 0)
    )
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot access {path}: {exc}") from exc
    try:
        opened = os.fstat(fd)
        if stat_values(opened) != expected:
            raise _changed(path)
        change_time = fd_change_time(fd)
        after = os.fstat(fd)
        if stat_values(after) != expected or after.st_ctime_ns != opened.st_ctime_ns:
            raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot access {path}: {exc}") from exc
    finally:
        os.close(fd)
    return change_time


def build_identity(
    path: Path,
    info: FileStat,
    *,
    sha256: str | None = None,
    fingerprint: str | None = None,
    change_time: int | None = None,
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
    if change_time is not None:
        record["change_time"] = change_time
    return record


def stat_identity(path: Path) -> FileIdentity:
    info = checked_stat(path)
    change_time = _path_change_time(path, info) if sys.platform == "win32" else None
    return build_identity(path, info, change_time=change_time)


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
    change_time: int | None = None
    try:
        with os.fdopen(
            os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb"
        ) as stream:
            opened = os.fstat(stream.fileno())
            if stat_values(opened) != before:
                raise _changed(path)
            change_time = fd_change_time(stream.fileno())
            for win_start, win_end in fingerprint_windows(size):
                if win_start:
                    stream.seek(win_start)
                want = win_end - win_start
                data = _read_exact_fd(stream, want)
                if len(data) != want:
                    raise _changed(path)
                fp.update(data)
            after = os.fstat(stream.fileno())
            change_after = fd_change_time(stream.fileno())
            if (
                stat_values(after) != before
                or after.st_ctime_ns != opened.st_ctime_ns
                or change_after != change_time
            ):
                raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise _changed(path)
    return build_identity(
        path,
        before,
        fingerprint=FINGERPRINT_PREFIX + fp.hexdigest(),
        change_time=change_time,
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
    change_time: int | None = None
    try:
        with os.fdopen(
            os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb"
        ) as stream:
            opened = os.fstat(stream.fileno())
            if stat_values(opened) != before:
                raise _changed(path)
            change_time = fd_change_time(stream.fileno())
            while chunk := stream.read(4 << 20):
                checkpoint()
                digest.update(chunk)
                update_windowed_fingerprint(fp, windows, offset, chunk)
                offset += len(chunk)
            if offset != size:
                raise _changed(path)
            after = os.fstat(stream.fileno())
            change_after = fd_change_time(stream.fileno())
            if (
                stat_values(after) != before
                or after.st_ctime_ns != opened.st_ctime_ns
                or change_after != change_time
            ):
                raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise _changed(path)
    return build_identity(
        path,
        before,
        sha256=digest.hexdigest(),
        fingerprint=FINGERPRINT_PREFIX + fp.hexdigest(),
        change_time=change_time,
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
    if ("change_time" in expected or "change_time" in measured) and measured.get(
        "change_time"
    ) != expected.get("change_time"):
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


def _needs_full_hash_for_verify(item: FileIdentity) -> bool:
    # POSIX st_ctime_ns is kernel change time. Windows st_ctime_ns is creation
    # time, so require NTFS FileBasicInfo.ChangeTime or a full SHA-256 recheck.
    return sys.platform == "win32" and "change_time" not in item


def require_current(
    files: list[FileIdentity],
    *,
    full: bool = False,
    verify_fingerprint: bool = False,
) -> None:
    for item in files:
        path = Path(item["path"])
        needs_full = full or (verify_fingerprint and _needs_full_hash_for_verify(item))
        if needs_full and "sha256" in item:
            if not identity_matches(identity(path), item):
                raise _changed(path)
        elif (full or verify_fingerprint) and "fingerprint" in item:
            if not identity_matches(fast_identity(path), item):
                raise _changed(path)
        elif verify_fingerprint and "sha256" in item:
            if not identity_matches(identity(path), item):
                raise _changed(path)
        else:
            current = checked_stat(path)
            if any(item.get(key) != value for key, value in current.items()):
                raise _changed(path)
            if "change_time" in item:
                if _path_change_time(path, current) != item["change_time"]:
                    raise _changed(path)


def _capture_file_identity(path: Path) -> FileIdentity:
    record = fast_identity(path)
    if sys.platform == "win32" and "change_time" not in record:
        return identity(path)
    return record


def _ineligible(params: _ConversionCommand, sources: Sequence[Path]) -> str | None:
    expected = (
        {"bam": ".cram", "cram": ".bam"}.get(str(getattr(params, "to", "")))
        if params.COMMAND == "reads convert"
        else None
    )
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
    record_file = _capture_file_identity if reason is None else stat_identity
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
            "index": _capture_file_identity(Path(written_index(outputs[0]["path"])))
            if reason is None
            else None,
            "reference": ref.path if ref else None,
            "ineligible": reason,
        }
        result.set_details({**(result.details or {}), "conversion": evidence})
    except CodedError as exc:
        result.warn("conversion_evidence_unavailable", str(exc))
