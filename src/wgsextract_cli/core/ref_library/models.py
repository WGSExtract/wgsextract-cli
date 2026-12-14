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
_CHM13_V2_SIGNATURE = "ed9f80c8e04c461cba35dd1b85a2e2e8"
CHM13_CHRY_MASKED_MD5 = "dd7264df17e7e4a4dac5b0f1f19dcfe0"
CHM13_CHRY_UNMASKED_MD5 = "775564f397e3690ae4e4f0372537ff49"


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
        tag = f" [{self.tag}]" if self.tag and self.tag != self.name else ""
        naming = f" ({self.naming})" if self.naming else ""
        return f"{self.name}{tag}{naming}, {self.mito}, {self.contigs} SNs"


def declared_contig_names(header: str) -> tuple[str, ...]:
    """All contig names declared in BAM/CRAM @SQ lines, else in VCF ##contig
    lines (preserving contigs that omit ``length=``)."""
    names: dict[str, None] = {}
    for line in header.splitlines():
        if not line.startswith("@SQ"):
            continue
        for part in line.split("\t")[1:]:
            if part.startswith("SN:"):
                name = part[3:]
                if name:
                    names[name] = None
                break
    if names:
        return tuple(names)
    for line in header.splitlines():
        if line.startswith(_VCF_CONTIG_PREFIX) and line.endswith(">"):
            metadata = attributes(line[len(_VCF_CONTIG_PREFIX) : -1])
            contig_name = metadata.get("ID")
            if contig_name:
                names[contig_name] = None
    return tuple(names)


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


def _header_reference_names(header: str) -> set[str]:
    """Basenames of explicit reference files named in @SQ UR: or ##reference=."""
    from wgsextract_cli.core.builds import reference_header_name

    names: set[str] = set()
    for line in header.splitlines():
        if line.startswith("@SQ"):
            for part in line.split("\t")[1:]:
                if part.startswith("UR:"):
                    name = reference_header_name(part[3:])
                    if name:
                        names.add(name)
        elif line.startswith("##reference="):
            name = reference_header_name(line[len("##reference=") :])
            if name:
                names.add(name)
    return names


def _chm13_v2_variant_for_name(filename: str) -> tuple[str, str] | None:
    """Map a CHM13 v2.0 FASTA filename (compressed or uncompressed) to its
    catalog (code, final) pair, or None if it does not name one."""
    stem = Path(filename).name.lower()
    for suffix in (".gz", ".bgz"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    for suffix in (".fa", ".fna", ".fasta"):
        if stem.endswith(suffix):
            stem = stem[: -len(suffix)]
            break
    if stem == "chm13v2.0_maskedy":
        return "T2Tv20", "chm13v2.0_maskedY.fa.gz"
    if stem == "chm13v2.0":
        return "T2Tv20u", "chm13v2.0.fa.gz"
    return None


def _disambiguate_chm13_v2(header: str, reference_fasta: str | None) -> tuple[str, str]:
    """Distinguish masked (T2Tv20) from unmasked (T2Tv20u) CHM13 v2.0 when
    chrY sequence MD5 or an explicit FASTA name identifies one; otherwise
    preserve ambiguity."""
    chry_md5 = header_md5(header, "chrY")
    if chry_md5 == CHM13_CHRY_MASKED_MD5:
        return "T2Tv20", "chm13v2.0_maskedY.fa.gz"
    if chry_md5 == CHM13_CHRY_UNMASKED_MD5:
        return "T2Tv20u", "chm13v2.0.fa.gz"
    if reference_fasta:
        variant = _chm13_v2_variant_for_name(reference_fasta)
        if variant is not None:
            return variant
    header_variants = {
        variant
        for name in _header_reference_names(header)
        if (variant := _chm13_v2_variant_for_name(name)) is not None
    }
    if len(header_variants) == 1:
        return next(iter(header_variants))
    return "T2T CHM13", ""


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
        if signature == _CHM13_V2_SIGNATURE:
            name, fasta = _disambiguate_chm13_v2(header, reference_fasta)
        mito = _mito(header, lengths, reference_fasta)
        return ReferenceModel(
            name,
            mito,
            fasta,
            naming,
            contigs,
            "signature",
            tag=MODEL_TAGS_BY_CODE.get(name, name if name == "T2T CHM13" else ""),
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
