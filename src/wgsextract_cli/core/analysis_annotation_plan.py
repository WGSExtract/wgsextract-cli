"""Select comprehensive-analysis VCF annotation tracks from the input name."""

import re
from pathlib import Path

_SV_NAME_TOKENS = {"sv", "svs", "pbsv", "sniffles"}


def detect_vcf_type(vcf_path: str) -> str:
    """Guess SNV/InDel, CNV, or SV from file-name tokens (e.g. sample_sv.vcf.gz)."""
    tokens = set(re.split(r"[^a-z0-9]+", Path(vcf_path).name.lower()))
    if "cnv" in tokens:
        return "cnv"
    if tokens & _SV_NAME_TOKENS:
        return "sv"
    return "snp-indel"


def vcf_workflow_annotations(vcf_type: str) -> tuple[str, ...]:
    if vcf_type == "snp-indel":
        return (
            "clinvar", "revel", "phylop", "cadd", "gerp", "gnomad",
            "spliceai", "alphamissense", "pharmgkb", "vep",
        )  # fmt: skip
    return "clinvar", "gnomad"  # CNVs and SVs
