"""What kind of sample file a path holds: an alignment (BAM/CRAM/SAM), reads
(FASTQ), variants (VCF/BCF), a sequence (FASTA), a consensus or haploid consensus
FASTA (.cfa / .hfna), or a consumer microarray raw-data file."""

from __future__ import annotations

import gzip
import zlib
from os import fspath
from pathlib import Path
from typing import Literal

from wgsextract_cli.core.paths import PathInput

InputKind = Literal[
    "alignment", "fastq", "vcf", "fasta", "cfasta", "hfasta", "microarray"
]

_ALIGNMENT_SUFFIXES = (".bam", ".cram", ".sam")
_FASTQ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz", ".fastq", ".fq")
_VCF_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz", ".bcf", ".gvcf", ".gvcf.gz")
_CFASTA_SUFFIXES = (".cfa", ".cfa.gz", ".cfa.bgz", ".bfa", ".bfa.gz", ".bfa.bgz")
_HFASTA_SUFFIXES = (".hfna", ".hfna.gz", ".hfna.bgz")
_FASTA_SUFFIXES = (
    ".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz", ".fa.bgz",
    ".fasta.bgz",
)  # fmt: skip


def input_kind_by_suffix(path: PathInput) -> InputKind | None:
    """The kind ``path`` names by suffix alone (no filesystem I/O), or None."""
    name = fspath(path).lower()
    for kind, suffixes in (
        ("alignment", _ALIGNMENT_SUFFIXES),
        ("fastq", _FASTQ_SUFFIXES),
        ("vcf", _VCF_SUFFIXES),
        ("cfasta", _CFASTA_SUFFIXES),
        ("hfasta", _HFASTA_SUFFIXES),
        ("fasta", _FASTA_SUFFIXES),
    ):
        if name.endswith(suffixes):
            return kind  # type: ignore[return-value]
    return None


def detect_input_kind(path: PathInput) -> InputKind | None:
    """Suffix-first input kind, falling back to content sniffing only when
    ``path`` exists as a local, non-online-only file inside ``read_scope``;
    returns None for a missing or online-only file with an unrecognised
    extension.

    A local ``.fa``/``.fa.gz`` file carrying a cFASTA or hFASTA header tag is
    classified as ``cfasta`` or ``hfasta`` rather than plain ``fasta``.
    """
    from wgsextract_cli.core import read_scope
    from wgsextract_cli.core.paths import is_cloud_offline_path

    by_suffix = input_kind_by_suffix(path)
    expanded = Path(path).expanduser()
    online_only = read_scope.may_follow(expanded) and is_cloud_offline_path(expanded)
    can_read = (
        read_scope.may_follow(expanded) and not online_only and expanded.is_file()
    )
    if by_suffix == "fasta":
        if online_only:
            return None
        if can_read and (sniffed := _sniff(expanded)) in ("cfasta", "hfasta"):
            return sniffed
        return "fasta"
    if by_suffix is not None:
        return by_suffix
    if can_read:
        return _sniff(expanded)
    return None


def input_kind(path: PathInput) -> InputKind:
    """The kind ``path`` names, by its suffix, else by its first bytes; a file
    that is none of the others is taken as microarray raw data (text, CSV or
    a vendor's zip)."""
    by_suffix = input_kind_by_suffix(path)
    if by_suffix == "fasta":
        if (sniffed := _sniff(path)) in ("cfasta", "hfasta"):
            return sniffed
        return "fasta"
    if by_suffix is not None:
        return by_suffix
    return _sniff(path)


def _sniff(path: PathInput) -> InputKind:
    try:
        with open(path, "rb") as stream:
            head = stream.read(8192)
        if head[:4] == b"CRAM":
            return "alignment"
        if head[:2] == b"\x1f\x8b":
            with gzip.open(path, "rb") as stream:
                head = stream.read(8192)
    except (OSError, EOFError, zlib.error):
        return "microarray"
    if head.startswith((b"BAM\x01", b"BCF\x02", b"BCF\x04")):
        return "alignment" if head.startswith(b"BAM") else "vcf"
    if head.startswith(b"##fileformat=VCF"):
        return "vcf"
    if head.startswith(b"@HD") or head.startswith(b"@SQ"):
        return "alignment"
    if head.startswith(b"@"):
        return "fastq"
    if head.startswith(b">"):
        from wgsextract_cli.core.raw.reader import is_cfasta_header, is_hfasta_header

        first_line = head.split(b"\n", 1)[0].decode("utf-8", errors="replace")
        if is_hfasta_header(first_line):
            return "hfasta"
        if is_cfasta_header(first_line):
            return "cfasta"
        return "fasta"
    return "microarray"
