"""Filename observations shared by library read selection and its adapters."""

from __future__ import annotations

import re
from pathlib import Path

from wgsextract_cli.core.read_set import ReadRole

READ_SUFFIXES = (
    ".subreads.bam",
    ".fastq.bgzf",
    ".fastq.bz2",
    ".fastq.ora",
    ".fastq.bgz",
    ".fastq.gz",
    ".ccs.bam",
    ".fq.bgzf",
    ".fq.bz2",
    ".fq.bgz",
    ".fq.gz",
    ".fastq",
    ".cram",
    ".bam",
    ".sam",
    ".fq",
)
_TOKENS = re.compile(r"[^._-]+")
_TRAILING = re.compile(r"(^|[._-])([12])([._-][0-9]{3})?$")
_TRIM_GALORE_REPEAT = re.compile(r"([._-][0-9]{3})?_val_")


def read_file_extension(path: str) -> str:
    return next((ext for ext in READ_SUFFIXES if path.lower().endswith(ext)), "")


def read_name(path: Path) -> tuple[ReadRole, str, str]:
    """Return role, family (including run/lane/chunk tokens) and extension."""
    extension = read_file_extension(path.name)
    stem = path.name.lower()
    if extension:
        stem = stem[: -len(extension)]
    if extension in {".ccs.bam", ".subreads.bam"}:
        return "pacbio_reads", stem, extension
    if extension in {".bam", ".cram", ".sam"}:
        return "alignment", stem, extension
    markers = [
        m for m in _TOKENS.finditer(stem) if m.group() in {"r1", "r2", "read1", "read2"}
    ]
    marker = markers[-1] if markers else None
    trailing = _TRAILING.search(stem)
    # A number directly after R1/R2 is a chunk, not a second mate token.
    if trailing and not (
        marker and stem[marker.end() : trailing.start(2)] in {".", "_", "-"}
    ):
        role: ReadRole = "r1" if trailing[2] == "1" else "r2"
        family = stem[: trailing.start(2)] + "#" + stem[trailing.end(2) :]
        # Trim Galore repeats the mate after an optional three-digit chunk.
        # Earlier run tokens are not mate markers and must remain distinct.
        if (
            marker
            and _TRIM_GALORE_REPEAT.fullmatch(stem[marker.end() : trailing.start(2)])
            and marker.group()[-1] == trailing[2]
        ):
            family = family[: marker.end() - 1] + "#" + family[marker.end() :]
        return role, family, extension
    if marker:
        return (
            "r1" if marker.group()[-1] == "1" else "r2",
            stem[: marker.end() - 1] + "#" + stem[marker.end() :],
            extension,
        )
    return "unlabelled", stem, extension
