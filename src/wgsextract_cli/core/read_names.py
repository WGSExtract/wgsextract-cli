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
    if markers:
        role: ReadRole = "r1" if markers[-1].group()[-1] == "1" else "r2"
        family = _TOKENS.sub(
            lambda m: (
                m.group()[:-1] + "#"
                if m.group() in {"r1", "r2", "read1", "read2"}
                else m.group()
            ),
            stem,
        )
        family = _TRAILING.sub(lambda m: m[1] + "#" + (m[3] or ""), family)
        return role, family, extension
    match = _TRAILING.search(stem)
    if match:
        return (
            "r1" if match[2] == "1" else "r2",
            stem[: match.start(2)] + "#" + stem[match.end(2) :],
            extension,
        )
    return "unlabelled", stem, extension
