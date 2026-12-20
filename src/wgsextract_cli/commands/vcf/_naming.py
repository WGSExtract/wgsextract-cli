"""Source-derived filenames for generated VCF and gVCF files."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from wgsextract_cli.core.ref_library.assets import input_stem

_COMPOUND_SUFFIXES = (
    ".g.vcf.gz",
    ".g.vcf.bgz",
    ".gvcf.gz",
    ".gvcf.bgz",
    ".g.vcf",
    ".gvcf",
    ".cfa.gz",
    ".cfa.bgz",
    ".cfa",
    ".bfa.gz",
    ".bfa.bgz",
    ".bfa",
    ".hfna.gz",
    ".hfna.bgz",
    ".hfna",
)


def vcf_source_base(input_path: str | Path) -> str:
    """Base name derived from the source alignment, cFASTA, or VCF path."""
    name = Path(input_path).name
    lower = name.lower()
    for suffix in _COMPOUND_SUFFIXES:
        if lower.endswith(suffix):
            return name[: -len(suffix)]
    return input_stem(input_path)


def vcf_output_name(
    input_path: str | Path,
    types: str | Iterable[str],
    *,
    gvcf: bool = False,
    caller: str | None = None,
) -> str:
    """Build ``<base>_<types>[.<caller>][.g].vcf.gz`` from the source path.

    Examples:
        ``sample.bam``, ``"snp"`` -> ``sample_snp.vcf.gz``
        ``sample.bam``, ``("snp", "indel", "cnv")``, ``gvcf=True``
            -> ``sample_snp.indel.cnv.g.vcf.gz``
        ``sample.bam``, ``("snp", "indel")``, ``caller="gatk"``
            -> ``sample_snp.indel.gatk.vcf.gz``
    """
    base = vcf_source_base(input_path)
    parts = [types] if isinstance(types, str) else list(types)
    if caller:
        parts.append(caller)
    suffix = ".".join(p for p in parts if p)
    ext = ".g.vcf.gz" if gvcf else ".vcf.gz"
    return f"{base}_{suffix}{ext}" if suffix else f"{base}{ext}"
