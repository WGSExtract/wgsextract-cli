"""Bind conversion jobs to the files they actually read and published."""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, Protocol, TypedDict

from wgsextract_cli.core import read_scope
from wgsextract_cli.core.errors import CodedError
from wgsextract_cli.core.operation_signals import checkpoint, report
from wgsextract_cli.core.paths import stat_identity_time_ns

if TYPE_CHECKING:
    from wgsextract_cli.core.results import CommandResult


CONVERSION_OPS = frozenset(
    {"bam/to-bam", "bam/to-cram", "bam/unalign", "bam/to-ubam", "extract/bam-subset"}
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


class FileIdentity(FileStat):
    path: str
    sha256: str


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


def identity(path: Path) -> FileIdentity:
    before = checked_stat(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    digest = hashlib.sha256()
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
            after = os.fstat(stream.fileno())
            if stat_values(after) != before or after.st_ctime_ns != opened.st_ctime_ns:
                raise _changed(path)
    except OSError as exc:
        raise CodedError("conversion_changed", f"Cannot read {path}: {exc}") from exc
    if checked_stat(path) != before:
        raise _changed(path)
    return {"path": str(path), "sha256": digest.hexdigest(), **before}


def _changed(path: Path) -> CodedError:
    return CodedError(
        "conversion_changed", f"File changed since conversion or verification: {path}"
    )


def require_current(files: list[FileIdentity], *, full: bool = False) -> None:
    for item in files:
        path = Path(item["path"])
        if full:
            if identity(path) != item:
                raise _changed(path)
        else:
            if any(item.get(key) != value for key, value in checked_stat(path).items()):
                raise _changed(path)


def _ineligible(params: _ConversionCommand, sources: list[FileIdentity]) -> str | None:
    suffixes = {"bam to-bam": ".cram", "bam to-cram": ".bam"}
    expected = suffixes.get(params.COMMAND)
    if not expected or getattr(params, "region", None) or getattr(params, "gene", None):
        return "lossy_conversion"
    if len(sources) != 1 or Path(sources[0]["path"]).suffix.lower() != expected:
        return "unsupported_format"
    return None


@contextmanager
def capture_conversion(
    params: _ConversionCommand, result: CommandResult
) -> Iterator[None]:
    """An unavailable receipt must not break the conversion itself."""
    from wgsextract_cli.core.alignment.samtools_commands import written_index

    try:
        report("conversion_source", "Recording the source file identity.")
        sources = [
            identity(path)
            for name in ("input", "r1", "r2")
            if isinstance(path := getattr(params, name, None), Path)
        ]
    except CodedError as exc:
        result.warn("conversion_evidence_unavailable", str(exc))
        sources = []
    yield
    if not sources:
        return
    try:
        report("conversion_output", "Recording the converted file identity.")
        outputs = [
            identity(Path(record.path))
            for record in result.outputs
            if record.role in _ARTIFACT_ROLES
        ]
        if not outputs:
            return
        reason = _ineligible(params, sources)
        ref = result.provenance.reference
        evidence: ConversionEvidence = {
            "source": sources,
            "outputs": outputs,
            "index": identity(Path(written_index(outputs[0]["path"])))
            if reason is None
            else None,
            "reference": ref.path if ref else None,
            "ineligible": reason,
        }
        result.set_details({**(result.details or {}), "conversion": evidence})
    except CodedError as exc:
        result.warn("conversion_evidence_unavailable", str(exc))
