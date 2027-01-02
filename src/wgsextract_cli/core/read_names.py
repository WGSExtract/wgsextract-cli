"""Filename observations shared by library read selection and its adapters."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Literal

ReadRole = Literal["r1", "r2", "unlabelled", "alignment", "pacbio_reads"]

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
_TRIM_GALORE_REPEAT = re.compile(r"([._-][0-9]{3})?_val_", re.IGNORECASE)
_NUMERIC_REPEAT = re.compile(r"(.+)[._-]([12])(?:[._-][0-9]{3})?_val_#")
_EXPLICIT_END = re.compile(r"(?:^|[._-])(?:r|read)[12]$")


def numeric_repeat(family: str) -> tuple[str, ReadRole] | None:
    """Return the possible original mate, even when the final digit disagrees."""
    match = _NUMERIC_REPEAT.fullmatch(family)
    if not match or _EXPLICIT_END.search(match[1]):
        return None  # A number immediately after R1/R2 is a chunk.
    start, end = match.span(2)
    return family[:start] + "#" + family[end:], "r1" if match[2] == "1" else "r2"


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
    positions = read_mate_positions(stem)
    if not positions:
        return "unlabelled", stem, extension
    family = "".join("#" if i in positions else char for i, char in enumerate(stem))
    return "r1" if stem[positions[0]] == "1" else "r2", family, extension


def read_mate_positions(stem: str) -> tuple[int, ...]:
    """Mate digits in an extension-free stem; two positions for Trim Galore."""
    markers = [
        m
        for m in _TOKENS.finditer(stem)
        if m.group().lower() in {"r1", "r2", "read1", "read2"}
    ]
    marker = markers[-1] if markers else None
    trailing = _TRAILING.search(stem)
    # A number directly after R1/R2 is a chunk, not a second mate token.
    if trailing and not (
        marker and stem[marker.end() : trailing.start(2)] in {".", "_", "-"}
    ):
        # Trim Galore repeats the mate after an optional three-digit chunk.
        # Earlier run tokens are not mate markers and must remain distinct.
        if (
            marker
            and _TRIM_GALORE_REPEAT.fullmatch(stem[marker.end() : trailing.start(2)])
            and marker.group()[-1] == trailing[2]
        ):
            return marker.end() - 1, trailing.start(2)
        return (trailing.start(2),)
    if marker:
        return (marker.end() - 1,)
    return ()
