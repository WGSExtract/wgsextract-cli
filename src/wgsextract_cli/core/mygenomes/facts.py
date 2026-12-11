"""The quick facts kept with a catalogued file: what its header says (build,
sample names) or, for microarray raw data, its vendor. Only headers (and a
small mtDNA FASTA's sequence) are read; nothing runs a tool."""

from __future__ import annotations

import gzip
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any, BinaryIO

from wgsextract_cli.core.artifact_facts import (
    assembly_of,
    header_lengths,
    header_samples,
    read_header,
    read_header_stream,
)
from wgsextract_cli.core.builds import build_from_reference_header
from wgsextract_cli.core.mygenomes.files import (
    Role,
    microarray_vendor,
    microarray_vendor_stream,
)
from wgsextract_cli.core.paths import (
    dataless_read_refused,
    is_cloud_offline,
    is_cloud_offline_path,
)

# A Y-only or mtDNA-only file has no chr1 to tell its build by; its one
# chromosome's length does. chrY differs in each assembly. The mitochondrion
# is the rCRS (16,569 bp) in GRCh38, T2T and most GRCh37 releases, so it reads
# as hg38; only UCSC hg19 kept the Yoruba sequence (16,571 bp).
_CHRY_LENGTH_BUILDS = {59373566: "hg19", 57227415: "hg38", 62460029: "t2t"}
_MT_LENGTH_BUILDS = {16569: "hg38", 16571: "hg19"}
_CHRY_NAMES = ("chrY", "Y")
_MT_NAMES = ("chrM", "chrMT", "MT", "M")
# An mtDNA FASTA is about 17 KB; a bigger one is a genome, not worth reading here.
_MT_FASTA_LIMIT = 64 << 10
_REFERENCE_LINE = re.compile(r"^##reference=(.+)$", re.MULTILINE)


def _partial_build(lengths: Mapping[str, int]) -> str | None:
    """The build of a file that holds only chrY or only the mitochondrion."""
    for names, builds in (
        (_CHRY_NAMES, _CHRY_LENGTH_BUILDS),
        (_MT_NAMES, _MT_LENGTH_BUILDS),
    ):
        for name in names:
            if name in lengths and (build := builds.get(lengths[name])):
                return build
    return None


def _header_build(header: str) -> str | None:
    lengths = header_lengths(header)
    if build := assembly_of(lengths) or _partial_build(lengths):
        return build
    # A VCF may name its contigs without lengths; its reference line may say.
    reference = _REFERENCE_LINE.search(header)
    return build_from_reference_header(reference.group(1)) if reference else None


def _mtdna_fasta_build_bytes(data: bytes) -> str | None:
    try:
        if data[:2] == b"\x1f\x8b":
            data = gzip.decompress(data)
    except (OSError, EOFError, gzip.BadGzipFile):
        return None
    lines = data.decode("ascii", "replace").splitlines()
    if sum(line.startswith(">") for line in lines) != 1:
        return None
    length = sum(len(line.strip()) for line in lines if not line.startswith((">", ";")))
    return _MT_LENGTH_BUILDS.get(length)


def mtdna_fasta_build(path: Path) -> str | None:
    """The build of a one-sequence mtDNA FASTA by its sequence's length: rCRS
    (hg38) or Yoruba (hg19). None for anything bigger or not one sequence."""
    try:
        info = path.stat()
        if is_cloud_offline(info) or info.st_size > _MT_FASTA_LIMIT:
            return None
        data = path.read_bytes()
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return None
    return _mtdna_fasta_build_bytes(data)


def mtdna_fasta_build_stream(stream: BinaryIO) -> str | None:
    """Same as ``mtdna_fasta_build``, reading from an already-open stream."""
    try:
        stream.seek(0)
        data = stream.read(_MT_FASTA_LIMIT + 1)
    except OSError as error:
        if dataless_read_refused(error):
            raise
        return None
    if len(data) > _MT_FASTA_LIMIT:
        return None
    return _mtdna_fasta_build_bytes(data)


def _header(path: Path, role: Role) -> tuple[str | None, str]:
    name = path.name.lower()
    if role == "alignment":
        if name.endswith(".cram"):
            from wgsextract_cli.core.alignment.cram_header import read_cram_header

            return read_cram_header(path), "cram"
        return (
            (read_header(path, "bam"), "bam") if name.endswith(".bam") else (None, "")
        )
    if role == "vcf":
        kind = "bcf" if name.endswith(".bcf") else "vcf"
        return read_header(path, kind), kind
    return None, ""


def _header_from_stream(
    stream: BinaryIO, name: str, role: Role
) -> tuple[str | None, str]:
    lower = name.lower()
    if role == "alignment":
        if lower.endswith(".cram"):
            from wgsextract_cli.core.alignment.cram_header import (
                read_cram_header_stream,
            )

            return read_cram_header_stream(stream), "cram"
        return (
            (read_header_stream(stream, "bam"), "bam")
            if lower.endswith(".bam")
            else (None, "")
        )
    if role == "vcf":
        kind = "bcf" if lower.endswith(".bcf") else "vcf"
        return read_header_stream(stream, kind), kind
    return None, ""


def _facts_from_header(header: str | None, kind: str) -> dict[str, Any]:
    if not header:
        return {}
    facts: dict[str, Any] = {}
    build = _header_build(header)
    if build:
        facts["build"] = build
    samples = header_samples(header, kind)
    if samples:
        facts["samples"] = samples[:20]
    return facts


def _dfasta_facts_from_header(
    header_obj: Any, path_or_name: str | Path
) -> dict[str, Any] | None:
    from wgsextract_cli.core.raw.reader import (
        infer_dfasta_build,
        is_dfasta_header,
        is_dfasta_path,
    )

    if not (is_dfasta_path(path_or_name) or is_dfasta_header(header_obj)):
        return None
    dfasta_facts: dict[str, Any] = {}
    meta = header_obj.modifiers if header_obj is not None else {}
    lengths: dict[str, int] | None = None
    if header_obj is not None and (raw_ln := meta.get("LN")):
        try:
            lengths = {header_obj.name: int(raw_ln)}
        except ValueError:
            lengths = None
    if build := infer_dfasta_build(meta, lengths):
        dfasta_facts["build"] = build
    if sample := meta.get("name", "").strip():
        dfasta_facts["samples"] = [sample]
    if ref_code := meta.get("reference", "").strip():
        dfasta_facts["reference"] = ref_code
    return dfasta_facts


def _dfasta_facts(path: Path) -> dict[str, Any] | None:
    from wgsextract_cli.core.raw._io import peek_dfna_header

    return _dfasta_facts_from_header(peek_dfna_header(path), path)


def file_facts_from_stream(
    stream: BinaryIO, name: str, role: Role, archive: bool = False
) -> dict[str, Any]:
    """Like ``file_facts``, reading from an already-open verified stream."""
    if archive:
        return {}
    if role == "microarray":
        vendor = microarray_vendor_stream(stream, name)
        return {"vendor": vendor} if vendor else {}
    if role == "fasta":
        from wgsextract_cli.core.raw._io import peek_dfna_header_stream

        header_obj = peek_dfna_header_stream(stream)
        if (dfasta := _dfasta_facts_from_header(header_obj, name)) is not None:
            return dfasta
        build = mtdna_fasta_build_stream(stream)
        return {"build": build} if build else {}
    header, kind = _header_from_stream(stream, name, role)
    return _facts_from_header(header, kind)


def file_facts(path: Path, role: Role, archive: bool = False) -> dict[str, Any]:
    """Build and sample names of an alignment or VCF (a Y-only or mtDNA-only
    one too), the build of an mtDNA FASTA, the vendor of microarray raw data;
    empty when there is nothing quick to learn."""
    if archive or is_cloud_offline_path(path):
        return {}
    if role == "microarray":
        vendor = microarray_vendor(path)
        return {"vendor": vendor} if vendor else {}
    if role == "fasta":
        if (dfasta := _dfasta_facts(path)) is not None:
            return dfasta
        build = mtdna_fasta_build(path)
        return {"build": build} if build else {}
    header, kind = _header(path, role)
    return _facts_from_header(header, kind)
