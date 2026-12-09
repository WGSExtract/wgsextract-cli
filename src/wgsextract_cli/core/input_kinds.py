"""What kind of sample file a path holds: an alignment (BAM/CRAM/SAM), reads
(FASTQ), variants (VCF/BCF), a sequence (FASTA) or a consumer microarray
raw-data file. ``info`` describes each kind with its own command."""

from __future__ import annotations

import gzip
import zlib
from os import fspath
from typing import Literal

from wgsextract_cli.core.paths import PathInput

InputKind = Literal["alignment", "fastq", "vcf", "fasta", "dfasta", "microarray"]

_ALIGNMENT_SUFFIXES = (".bam", ".cram", ".sam")
_FASTQ_SUFFIXES = (".fastq.gz", ".fq.gz", ".fastq.bgz", ".fq.bgz", ".fastq", ".fq")
_VCF_SUFFIXES = (".vcf", ".vcf.gz", ".vcf.bgz", ".bcf", ".gvcf", ".gvcf.gz")
_DFASTA_SUFFIXES = (".dfna", ".dfna.gz", ".dfna.bgz")
_FASTA_SUFFIXES = (
    ".fa", ".fasta", ".fna", ".fa.gz", ".fasta.gz", ".fna.gz", ".fa.bgz",
    ".fasta.bgz",
)  # fmt: skip


def input_kind(path: PathInput) -> InputKind:
    """The kind ``path`` names, by its suffix, else by its first bytes; a file
    that is none of the others is taken as microarray raw data (text, CSV or
    a vendor's zip)."""
    name = fspath(path).lower()
    for kind, suffixes in (
        ("alignment", _ALIGNMENT_SUFFIXES),
        ("fastq", _FASTQ_SUFFIXES),
        ("vcf", _VCF_SUFFIXES),
        ("dfasta", _DFASTA_SUFFIXES),
        ("fasta", _FASTA_SUFFIXES),
    ):
        if name.endswith(suffixes):
            return kind  # type: ignore[return-value]
    return _sniff(path)


def _sniff(path: PathInput) -> InputKind:
    try:
        with open(path, "rb") as stream:
            head = stream.read(4096)
        if head[:4] == b"CRAM":
            return "alignment"
        if head[:2] == b"\x1f\x8b":
            with gzip.open(path, "rb") as stream:
                head = stream.read(512)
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
        first_line = head.split(b"\n", 1)[0]
        if (
            b"[format=wgse-diploid-fasta/" in first_line
            or b"[assembly_type=diploid]" in first_line
        ):
            return "dfasta"
        return "fasta"
    return "microarray"
