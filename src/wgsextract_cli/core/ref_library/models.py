"""Identify the reference genome an alignment was made against from its header."""

from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.builds import (
    CHR1_LENGTH_BUILDS,
    build_from_path,
    display_build,
)
from wgsextract_cli.core.chromosomes import MITOCHONDRIAL_ALIASES
from wgsextract_cli.core.constants import (
    MODEL_TAGS_BY_CODE,
    REFERENCE_MODELS,
    REFGEN_BY_SNCOUNT,
)
from wgsextract_cli.core.ref_library.mitochondrial import (
    CHM13_CHRM,
    CHM13_CHRM_MD5,
    RCRS_MD5,
    fasta_mito,
    header_md5,
    sequence_md5,
)
from wgsextract_cli.core.vcf_header import attributes

_VCF_CONTIG_PREFIX = "##contig=<"


@dataclass(frozen=True)
class ReferenceModel:
    name: str  # unique model code (e.g. "hs38", "hs37d5", "T2Tv20") or Major Build ("GRCh37", "GRCh38", "T2T CHM13")
    mito: str  # sequence identity/origin, or "" when unknown
    fasta: str  # catalog FASTA it matches, or "" when no single one does
    naming: str  # "Chr" (chr1), "Num" (1), or "" when neither
    contigs: int
    evidence: str  # "signature", "chr1 length", "contig count" or "reference"
    tag: str = ""  # model tag (e.g. "1K38h", "hg38h", "1K37g", "T2T CHM13")

    def describe(self) -> str:
        """The one-line form `info` prints, e.g. "hs38 [1K38h] (Chr), rCRS, 195 SNs"."""
        tag = f" [{self.tag}]" if self.tag else ""
        naming = f" ({self.naming})" if self.naming else ""
        return f"{self.name}{tag}{naming}, {self.mito}, {self.contigs} SNs"


def sequence_lengths(header: str) -> dict[str, int]:
    """Contig lengths from BAM/CRAM @SQ lines, else from VCF ##contig lines."""
    lengths: dict[str, int] = {}
    for line in header.splitlines():
        if not line.startswith("@SQ"):
            continue
        fields = dict(
            part.split(":", 1) for part in line.split("\t")[1:] if ":" in part
        )
        if "SN" in fields and fields.get("LN", "").isdigit():
            lengths[fields["SN"]] = int(fields["LN"])
    if lengths:
        return lengths
    for line in header.splitlines():
        if line.startswith(_VCF_CONTIG_PREFIX) and line.endswith(">"):
            metadata = attributes(line[len(_VCF_CONTIG_PREFIX) : -1])
            name, length = metadata.get("ID"), metadata.get("length", "")
            if name and length.isdecimal():
                lengths[name] = int(length)
    return lengths


def _naming(lengths: dict[str, int]) -> str:
    if "chr1" in lengths or "CHR1" in lengths:
        return "Chr"
    if "1" in lengths:
        return "Num"
    return ""


def _mito(header: str, lengths: dict[str, int], reference: str | None) -> str:
    for name in MITOCHONDRIAL_ALIASES:
        if name in lengths:
            if lengths[name] != 16569:
                return ""
            md5 = header_md5(header, name)
            if not md5 and reference and Path(reference + ".fai").is_file():
                sequence = fasta_mito(reference, name)
                md5 = sequence_md5(sequence) if sequence else None
            return {RCRS_MD5: "rCRS", CHM13_CHRM_MD5: CHM13_CHRM}.get(md5 or "", "")
    return ""


def _model_name(fasta: str) -> str | None:
    return next((m[0] for m in REFERENCE_MODELS.values() if m[2] == fasta), None)


def identify_reference(
    header: str, signature: str | None = None, reference_fasta: str | None = None
) -> ReferenceModel | None:
    """The reference a header's sequence dictionary describes, or None if unknown.

    Evidence, strongest first: the exact SN/LN signature of a known reference;
    the chr1 length, which differs between assemblies under any naming; the
    contig count, only when it identifies one reference (a 25-contig dictionary
    can be hg19 or T2T); and last, the name of a FASTA the user supplied.
    """
    lengths = sequence_lengths(header)
    naming, contigs = _naming(lengths), len(lengths)

    if signature and signature in REFERENCE_MODELS:
        name, _catalog_mito, fasta = REFERENCE_MODELS[signature]
        mito = _mito(header, lengths, reference_fasta)
        return ReferenceModel(
            name,
            mito,
            fasta,
            naming,
            contigs,
            "signature",
            tag=MODEL_TAGS_BY_CODE.get(name, ""),
        )

    count_entry = REFGEN_BY_SNCOUNT.get(contigs)
    count_fasta = str(count_entry[1]) if count_entry else ""
    count_build = str(count_entry[3]) if count_entry else ""

    chr1 = next((lengths[n] for n in ("chr1", "1", "CHR1") if n in lengths), None)
    build = CHR1_LENGTH_BUILDS.get(chr1) if chr1 is not None else None
    if build:
        # Name the matching catalog FASTA only when the count agrees on the build.
        fasta = count_fasta if count_build == build else ""
        name = display_build(build) or build
        return ReferenceModel(
            name,
            _mito(header, lengths, reference_fasta),
            fasta,
            naming,
            contigs,
            "chr1 length",
        )

    # A chr1 of no known human length rules out the human references a contig
    # count could point to, but not a dog's or cat's.
    if count_entry and not (chr1 is not None and count_build):
        name = (
            _model_name(count_fasta)
            or display_build(count_build)
            or count_fasta.split(".")[0]
        )
        return ReferenceModel(
            name,
            _mito(header, lengths, reference_fasta),
            count_fasta,
            naming,
            contigs,
            "contig count",
            tag=MODEL_TAGS_BY_CODE.get(name, ""),
        )

    if reference_fasta:
        # Only the file's own name: a folder called hg38 says nothing about it.
        build = build_from_path(Path(reference_fasta).name)
        if build:
            return ReferenceModel(
                display_build(build) or build, "", "", naming, contigs, "reference"
            )
    return None
