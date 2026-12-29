"""Read-group construction and retained sequencer metadata for alignment."""

from __future__ import annotations

# PEP 810 (Python 3.15+): defer backend imports at their actual use sites.
__lazy_modules__ = [
    "wgsextract_cli.core.ultima",
]

from typing import TYPE_CHECKING

import wgsextract_cli.core.ultima as ultima
from wgsextract_cli.core.alignment.metadata import get_bam_header, read_groups
from wgsextract_cli.core.alignment.read_group_values import validate_read_group_value
from wgsextract_cli.core.alignment.sequencing import description_read_types
from wgsextract_cli.core.genome_library import _legacy_pair_stem

if TYPE_CHECKING:
    from wgsextract_cli.commands.reads.align import AlignJob

# SAM-spec @RG PL values for --platform.
_RG_PLATFORMS = {
    "illumina": "ILLUMINA",
    "dnbseq": "DNBSEQ",
    "pacbio": "PACBIO",
    "hifi": "PACBIO",
    "clr": "PACBIO",
    "ont": "ONT",
    "nanopore": "ONT",
    "ultima": ultima.PLATFORM,
}
# PacBio's DS READTYPE for a --platform that says which kind of reads these are.
_PACBIO_READ_TYPES = {"hifi": "CCS", "clr": "SUBREAD"}


def read_group_platform(job: AlignJob) -> str | None:
    """The run's platform for its read group: PacBio reads aligned with a
    subread preset are CLR."""
    if job.platform == "pacbio" and job.preset in {"map-pb", "subread"}:
        return "clr"
    platform: str | None = job.platform
    return platform


def read_type_description(platform: str | None, description: str = "") -> str:
    """``description`` with the READTYPE ``platform`` declares, unless the
    reads' own read groups already name it."""
    read_type = _PACBIO_READ_TYPES.get(platform or "")
    if read_type is None:
        return description
    declared = f"READTYPE={read_type}"
    if not description_read_types(description):
        return f"{declared};{description}" if description else declared
    return description.replace("READTYPE=UNKNOWN", declared)


def read_group(
    stem: str,
    sample: str | None = None,
    platform: str | None = None,
    description: str = "",
) -> str:
    """The @RG line for -R (bwa, minimap2 expand the \\t). Variant callers and
    multi-sample tools need each sample's own SM, and GATK requires a read group
    with a platform. The default sample is the reads' name without its mate
    marker (family.mother_R1 -> family.mother), so different people stay apart."""
    validate_read_group_value("Read group file stem", stem)
    validate_read_group_value("--sample", sample)
    validate_read_group_value("Read group description", description)
    sample = sample or _legacy_pair_stem(stem)
    description = read_type_description(platform, description)
    platform = _RG_PLATFORMS.get(platform or "", "ILLUMINA")
    line = f"@RG\\tID:{stem}\\tSM:{sample}\\tLB:{sample}\\tPL:{platform}"
    return line + (f"\\tDS:{description}" if description else "")


def read_group_descriptions(reads: str, input_ref: str | None) -> str:
    """The DS of a BAM/CRAM's read groups, which name the basecaller models
    (Dorado's basecall_model=..., that Clair3's model choice reads) or PacBio's
    READTYPE; several distinct ones are all kept. If only some groups name a
    READTYPE, READTYPE=UNKNOWN stands for the others."""
    described = [
        group.get("DS", "") for group in read_groups(get_bam_header(reads, input_ref))
    ]
    descriptions = dict.fromkeys(filter(None, described))
    named = [bool(description_read_types(description)) for description in described]
    if any(named) and not all(named):
        descriptions["READTYPE=UNKNOWN"] = None
    return " ".join(descriptions)


def ultima_read_groups(header: str, sample: str | None, stem: str) -> list[str]:
    """The @RG lines of an Ultima BAM/CRAM for the realigned output, which keeps
    each read's RG: the flow order (FO) and max homopolymer class (mc) GATK
    needs live there. Output flow tags are in reference orientation (tp:)."""
    validate_read_group_value("Read group file stem", stem)
    validate_read_group_value("--sample", sample)
    lines = []
    for rg in read_groups(header):
        rg.setdefault("SM", sample or _legacy_pair_stem(stem))
        if sample:
            rg["SM"] = sample
        rg.setdefault("PL", ultima.PLATFORM)
        rg["tp"] = "reference"
        lines.append("\t".join(["@RG", *(f"{k}:{v}" for k, v in rg.items())]))
    return lines


def _ultima_read_group(job: AlignJob, stem: str, tagged: bool) -> str:
    """read_group's line, plus the flow order GATK needs for tagged reads."""
    rg = read_group(stem, job.sample, job.platform)
    return rg + f"\\tFO:{ultima.DEFAULT_FLOW_ORDER}\\ttp:reference" if tagged else rg
