"""`health repeats`: repeat expansions with ExpansionHunter, LongTR or STRkit.

ExpansionHunter (Illumina; Apache-2.0) sizes the 31 disease-causing short
tandem repeats of its shipped catalog (HTT, FMR1, C9ORF72, ...) from short
reads, including expansions longer than a read. Nanopore and PacBio reads go
to LongTR (or STRkit), which size the same repeats from reads that span them
(long_read_repeats.py). Each allele is then put in STRchive's normal,
intermediate or pathogenic range for its disease.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
from contextlib import ExitStack
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from wgsextract_cli.api._cli import cli_handler
from wgsextract_cli.api._specs.health import HealthRepeatsParams
from wgsextract_cli.commands.inspect.metrics import sample_sex_evidence
from wgsextract_cli.core.alignment.publication import refuse_output_aliases
from wgsextract_cli.core.alignment.sequencing import (
    input_platform,
    refuse_mixed_platforms,
)
from wgsextract_cli.core.chromosomes import accession_builds, strip_chr_prefix
from wgsextract_cli.core.paths import expand_path
from wgsextract_cli.core.pixi_tools import pixi_env_prefix
from wgsextract_cli.core.results import current_result, warn
from wgsextract_cli.core.table_writer import (
    Column,
    Value,
    check_format,
    provenance,
    table_path,
    write_table,
)
from wgsextract_cli.core.temp_directory import scratch_directory
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_files import get_bam_header

from . import long_read_repeats
from .common import Alignment, RepeatCall, env_tool, open_alignment
from .portable_catalog import (
    CustomCatalog,
    EHRow,
    bed_locus,
    bed_motif,
    check_loci,
    eh_has_y,
    eh_variant_ids,
    read_eh_catalog,
)

LONG_READ_PLATFORMS = ("ont", "pacbio")
LONG_READ_CALLERS = ("longtr", "strkit")
TOOL_NAMES = {
    "expansionhunter": "ExpansionHunter",
    "longtr": "LongTR",
    "strkit": "STRkit",
}
CALLER_OUTPUTS = {
    "expansionhunter": (".vcf", ".json", "_realigned.bam"),
    "longtr": (".vcf.gz", ".vcf.gz.tbi"),
    "strkit": (".vcf", ".strkit.json"),
}


@dataclass(frozen=True)
class Threshold:
    disease: str
    inheritance: str  # AD, AR, XD, XR, or AD/AR
    benign_max: int | None  # None: no intermediate range
    pathogenic_min: int
    premutation_min: int | None = None
    motif_unchecked: bool = False


# Repeat counts from STRchive (https://strchive.org, MIT license), keyed by the
# catalog's VariantId for each pathogenic repeat. PABPN1 is in the catalog's
# units, the (GCG) tract before (GCA)3GCG: STRchive's GCN counts minus 4.
# DIP2B and NIPA1 are left out: their disease association is disputed.
THRESHOLDS = {
    "AFF2": Threshold("FRAXE", "XR", 39, 201),
    "AR": Threshold("SBMA", "XR", 34, 38),
    "ATN1": Threshold("DRPLA", "AD", 35, 48),
    "ATXN1": Threshold("SCA1", "AD", 35, 39),
    "ATXN10": Threshold("SCA10", "AD", 32, 800),
    "ATXN2": Threshold("SCA2", "AD/AR", 28, 35),
    "ATXN3": Threshold("SCA3", "AD", 44, 60),
    "ATXN7": Threshold("SCA7", "AD", 27, 37),
    "ATXN8OS": Threshold("SCA8", "AD", 50, 71),
    "C9ORF72": Threshold("FTD/ALS", "AD", 23, 31),
    "CACNA1A": Threshold("SCA6", "AD", 18, 21),
    "CBL": Threshold("Jacobsen syndrome", "AD", 79, 101),
    "CNBP": Threshold("DM2", "AD", 26, 75),
    "CSTB": Threshold("EPM1", "AR", 3, 30),
    "DMPK": Threshold("DM1", "AD", 34, 50),
    "FMR1": Threshold("Fragile X", "XD", 44, 201, premutation_min=55),
    "FXN": Threshold("Friedreich ataxia", "AR", 33, 56),
    "GIPC1": Threshold("OPDM2", "AD", 32, 73),
    "GLS": Threshold("GDPAG", "AR", 38, 680),
    "HTT": Threshold("Huntington disease", "AD", 26, 36),
    "JPH3": Threshold("HDL2", "AD", 28, 40),
    "NOP56": Threshold("SCA36", "AD", 14, 650),
    "NOTCH2NL": Threshold("NIID", "AD", 37, 66),
    "PABPN1": Threshold("OPMD", "AD/AR", 6, 8),
    "PHOX2B": Threshold("CCHS", "AD", 20, 26),
    "PPP2R2B": Threshold("SCA12", "AD", 32, 51),
    # Pathogenic RFC1 expansions are AAGGG; the benign AAAAG and AAAGG ones
    # reach the same lengths, and ExpansionHunter's count doesn't tell them
    # apart, so only the length is reported, without an intermediate range.
    "RFC1": Threshold("CANVAS", "AR", None, 400, motif_unchecked=True),
    "TBP": Threshold("SCA17", "AD", 40, 49),
    "TCF4": Threshold("FECD3", "AD", 39, 51),
}

# The bundled LongTR catalog carries the individual motifs. These are the
# corresponding literal IUPAC units in ExpansionHunter 5 and STRkit (RFC1's
# MMRRG). Never expand ambiguity codes to accept arbitrary concrete motifs.
_IUPAC_UNITS = {"PHOX2B": ("GCN",), "RFC1": ("AARRG", "MMRRG")}
_COMPLEMENT = str.maketrans("ACGTRYSWKMBDHVN", "TGCAYRSWMKVHDBN")


@dataclass(frozen=True)
class _VerifiedRepeat:
    name: str
    motifs: dict[str, str]  # Alias to reference-strand unit at the tract start.


@cache
def _verified_repeats(build: str) -> dict[str, _VerifiedRepeat]:
    """Index the exact tracts counted by THRESHOLDS, independent of caller IDs."""
    catalog = long_read_repeats.CATALOG.joinpath(f"{build}.longtr.bed")
    verified = {}
    for line in catalog.read_text(encoding="utf-8").splitlines():
        if line.startswith("#"):
            continue
        chrom, start, end, motifs, name = line.split("\t")
        if name not in THRESHOLDS:
            continue
        units: dict[str, str] = {}
        for motif in (*motifs.split(","), *_IUPAC_UNITS.get(name, ())):
            for strand in (motif, motif[::-1].translate(_COMPLEMENT)):
                for i in range(len(strand)):
                    units[strand[i:] + strand[:i]] = motif
        # LongTR starts are one-based. A partial overlap can change the count.
        region = f"{strip_chr_prefix(chrom)}:{int(start) - 1}-{end}"
        verified[region] = _VerifiedRepeat(name, units)
    return verified


def _verified_locus(region: str, build: str) -> _VerifiedRepeat | None:
    chrom, _, span = region.partition(":")
    if accession_builds([chrom]) - {build}:
        return None
    return _verified_repeats(build).get(f"{strip_chr_prefix(chrom)}:{span}")


def _canonical_motif(region: str, motif: str, build: str, caller: str) -> str:
    # The callers can count a different number of repeats if the motif does
    # not tile the reference tract from its first base, even for a rotation.
    match = _verified_locus(region, build)
    if not match or motif.upper() not in match.motifs:
        return motif
    # PHOX2B contains several alanine codons. ExpansionHunter undercounts
    # them with literal GCG (HG002: 15/20 instead of 20/20 with GCN).
    if caller == "expansionhunter" and match.name == "PHOX2B":
        return "GCN"
    return match.motifs[motif.upper()]


def _canonical_eh_row(row: EHRow, build: str) -> EHRow:
    structure = row.get("LocusStructure")
    if not isinstance(structure, str):
        return row
    regions = row.get("ReferenceRegion")
    regions = regions if isinstance(regions, list) else [regions]
    groups = list(re.finditer(r"\(([^)]+)\)([*+]?)", structure))
    if len(groups) != len(regions):
        return row
    # Replace only repeat units, preserving compound graphs and their linkers.
    for group, region in zip(reversed(groups), reversed(regions), strict=True):
        if not group[2]:
            continue
        motif = _canonical_motif(str(region), group[1], build, "expansionhunter")
        structure = structure[: group.start(1)] + motif + structure[group.end(1) :]
    return {**row, "LocusStructure": structure}


def _canonical_bed_row(row: str, caller: str, build: str) -> str:
    fields = row.split("\t")
    chrom, start, end = fields[:3]
    region = f"{chrom}:{int(start) - (caller == 'longtr')}-{end}"
    if caller == "longtr":
        motifs = fields[3].split(",")
        match = _verified_locus(region, build)
        if match and all(m.upper() in match.motifs for m in motifs):
            units = dict.fromkeys(match.motifs[m.upper()] for m in motifs)
            fields[3] = ",".join(units)
    else:
        motif = bed_motif(row, caller)
        canonical = _canonical_motif(region, motif, build, caller)
        if canonical != motif:
            fields[-1] = (
                canonical
                if fields[-1] == motif
                else re.sub(
                    r"(?i)(^|;)(\s*MOTIF\s*=\s*)[^;]+", rf"\1\2{canonical}", fields[-1]
                )
            )
    return "\t".join(fields)


def _custom_threshold(call: RepeatCall, build: str) -> Threshold | None:
    match = _verified_locus(call.region, build)
    if not match:
        return None
    if any(
        m.upper() not in match.motifs for m in (call.repeat_unit, *call.catalog_motifs)
    ):
        return None
    return THRESHOLDS[match.name]


def parse_expansionhunter(json_path: str) -> list[RepeatCall]:
    with open(json_path, encoding="utf-8") as f:
        loci = json.load(f).get("LocusResults", {})
    calls = []
    for locus in loci.values():
        for variant_id, variant in (locus.get("Variants") or {}).items():
            genotype = variant.get("Genotype")
            raw_ci = variant.get("GenotypeConfidenceInterval")
            intervals = (
                [
                    tuple(int(bound) for bound in ci.split("-"))
                    for ci in raw_ci.split("/")
                ]
                if genotype and raw_ci
                else []
            )
            calls.append(
                RepeatCall(
                    variant_id=variant_id,
                    repeat_unit=variant.get("RepeatUnit", ""),
                    region=variant.get("ReferenceRegion", ""),
                    alleles=tuple(int(a) for a in genotype.split("/"))
                    if genotype
                    else (),
                    intervals=tuple((low, high) for low, high in intervals) or None,
                    coverage=float(locus.get("Coverage") or 0),
                )
            )
    return calls


# An allele read in fewer reads than this, and in under ALLELE_FRACTION_MIN of
# the locus's reads, is "low support": LongTR makes alleles of single reads
# (HG002's DMPK 11/19, truth 11/11). True expansions can be thinly read, so
# both limits are low: of the PacBio PureTarget expansions of #615, STRkit read
# NA03697B2's DMPK expansion in 2 of 247 reads and LongTR NA15850L1's FXN in 1
# of 1 (out/615/support.md).
ALLELE_READS_MIN = 2
ALLELE_FRACTION_MIN = 0.10


def low_support(call: RepeatCall) -> tuple[bool, ...]:
    """Per allele, whether too few reads support it (all False when the
    caller doesn't count them)."""
    if not call.allele_reads:
        return tuple(False for _ in call.alleles)
    return tuple(
        reads < ALLELE_READS_MIN and reads < ALLELE_FRACTION_MIN * call.coverage
        for reads in call.allele_reads
    )


def _grade(alleles: list[int], copies: int, threshold: Threshold) -> str:
    expanded = sum(a >= threshold.pathogenic_min for a in alleles)
    recessive = threshold.inheritance == "AR" or (
        threshold.inheritance == "XR" and copies > 1
    )
    if expanded and recessive and expanded < copies:
        return "carrier"
    if expanded:
        return "pathogenic"
    if threshold.premutation_min is not None and any(
        a >= threshold.premutation_min for a in alleles
    ):
        return "premutation"
    if threshold.benign_max is not None and any(
        a > threshold.benign_max for a in alleles
    ):
        return "intermediate"
    return "normal"


def _expected_copies(threshold: Threshold, x_copies: int) -> int:
    return x_copies if threshold.inheritance in ("XR", "XD") else 2


def unconfirmed(
    call: RepeatCall, threshold: Threshold | None, *, x_copies: int = 2
) -> str:
    """A note when low-support alleles alone would change the grade, else ""."""
    weak = low_support(call)
    if threshold is None or not any(weak):
        return ""
    if all(weak):
        return " (unconfirmed: all called alleles have low read support)"
    copies = _expected_copies(threshold, x_copies)
    confirmed = [a for a, w in zip(call.alleles, weak, strict=True) if not w]
    status = _grade(list(call.alleles), copies, threshold)
    if status == _grade(confirmed, copies, threshold):
        return ""
    allele, reads = next(
        (a, n)
        for a, n, w in zip(call.alleles, call.allele_reads or (), weak, strict=True)
        if w
    )
    return (
        f" (unconfirmed: {'one read suggests' if reads == 1 else 'no read supports'}"
        f" an allele of {allele}, {status})"
    )


def classify(
    call: RepeatCall,
    threshold: Threshold | None,
    *,
    x_copies: int = 2,
    custom: bool = False,
) -> str:
    """normal, intermediate, premutation, carrier, pathogenic or unresolved
    (without thresholds: "unclassified" for custom catalogs, otherwise "-").
    A note says when an allele's confidence interval reaches the pathogenic
    range but its call doesn't. Low-support alleles (``low_support``) don't
    count towards the grade; a note says what they suggest."""
    clipped = (
        f" ({call.clipped_reads} reads clipped at the repeat: an expansion may "
        "be longer than called)"
        if call.clipped_reads
        else ""
    )
    if not call.alleles:
        return "no call" + clipped
    if threshold is None:
        return ("unclassified" if custom else "-") + clipped
    note = unconfirmed(call, threshold, x_copies=x_copies)
    alleles = [a for a, w in zip(call.alleles, low_support(call), strict=True) if not w]
    copies = _expected_copies(threshold, x_copies)
    status = _grade(alleles, copies, threshold) if alleles else "unresolved"
    if len(call.alleles) < copies:
        note += f" (incomplete call: {len(call.alleles)} of {copies} expected alleles)"
        if status != "pathogenic":
            status = "unresolved"
    expanded = status in ("carrier", "pathogenic")
    if status != "pathogenic" and any(
        allele < threshold.pathogenic_min <= high
        for allele, (_low, high) in zip(
            call.alleles, call.intervals or (), strict=False
        )
    ):
        status += " (CI reaches pathogenic)"
    if expanded and threshold.motif_unchecked:
        status = f"{status}-length expansion, motif unchecked"
    return status + clipped + note


def _catalog(aln: Alignment) -> str:
    aln.require_standard_names("ExpansionHunter's variant catalog")
    prefix = pixi_env_prefix("expansionhunter")
    name = {
        ("hg38", True): "hg38",
        ("hg38", False): "grch38",
        ("hg19", True): "hg19",
        ("hg19", False): "grch37",
    }[(aln.build, aln.chr_prefix)]
    path = (
        prefix / "share/ExpansionHunter/variant_catalog" / name / "variant_catalog.json"
        if prefix
        else None
    )
    if not (path and path.is_file()):
        raise WGSExtractError(
            "ExpansionHunter's variant catalog wasn't found (pixi install -e "
            "expansionhunter), or pass --catalog."
        )
    return str(path)


def _sample_ploidy(aln: Alignment, params: HealthRepeatsParams) -> tuple[str, int]:
    effective, observed, declared = sample_sex_evidence(
        aln.path,
        aln.outdir,
        reference=aln.reference,
        allow_scan=params.x_copies is None,
    )
    inferred = params.sex or effective.lower()
    current_result().add_metrics(
        effective_sex=inferred,
        declared_sex=params.sex or declared,
        observed_sex=observed.sex,
        sex_method=observed.method,
        sex_confidence=observed.confidence,
    )
    if params.x_copies is not None:
        return inferred, params.x_copies
    if inferred in ("male", "female"):
        return inferred, 1 if inferred == "male" else 2
    raise UsageError(
        "Unknown sample sex: refusing sex-dependent repeat ploidy. "
        "Declare --sex male|female, set the sample's sex override, or use --x-copies."
    )


def _format_alleles(call: RepeatCall) -> tuple[str, str]:
    return (
        "/".join(map(str, call.alleles)) or "-",
        "/".join(f"{low}-{high}" for low, high in call.intervals)
        if call.intervals
        else "-",
    )


def _format_reads(call: RepeatCall) -> str:
    if not call.allele_reads:
        return "-"
    weak = any(low_support(call))
    return "/".join(map(str, call.allele_reads)) + (" (low support)" if weak else "")


REPEAT_COLUMNS = (
    Column("locus", "TEXT"),
    Column("disease", "TEXT"),
    Column("inheritance", "TEXT"),
    Column("repeat_unit", "TEXT"),
    Column("genotype", "TEXT"),
    Column("ci", "TEXT"),
    Column("normal_max", "INTEGER", null_text="-"),
    Column("pathogenic_min", "INTEGER", null_text="-"),
    Column("status", "TEXT", "Repeat range and caller caveats."),
    Column("coverage", "REAL", "Caller-reported locus coverage.", spec=".1f"),
    Column("allele_reads", "TEXT"),
    Column("allele_1", "INTEGER", "First allele, in repeat units."),
    Column("allele_2", "INTEGER", "Second allele, in repeat units, when called."),
    Column("ci_1_low", "INTEGER"),
    Column("ci_1_high", "INTEGER"),
    Column("ci_2_low", "INTEGER"),
    Column("ci_2_high", "INTEGER"),
    Column("allele_1_reads", "INTEGER"),
    Column("allele_2_reads", "INTEGER"),
    Column(
        "clipped_reads", "INTEGER", "Clipped reads suggesting an unsized expansion."
    ),
    Column("confidence", "TEXT", "Low when a caveat applies; otherwise not_assessed."),
    Column("region", "TEXT", "Repeat interval, 0-based start and exclusive end."),
)


def _call_values(
    call: RepeatCall, threshold: Threshold | None, status: str, x_copies: int
) -> dict[str, Value]:
    genotype, ci = _format_alleles(call)
    first, second = (call.alleles + (None, None))[:2]
    (lo1, hi1), (lo2, hi2) = ((call.intervals or ()) + ((None, None),) * 2)[:2]
    reads1, reads2 = ((call.allele_reads or ()) + (None, None))[:2]
    low = (
        not call.alleles
        or any(low_support(call))
        or (
            threshold is not None
            and len(call.alleles) < _expected_copies(threshold, x_copies)
        )
        or bool(call.clipped_reads)
        or "CI reaches pathogenic" in status
        or "motif unchecked" in status
    )
    return {
        "locus": call.variant_id,
        "disease": threshold.disease if threshold else "-",
        "inheritance": threshold.inheritance if threshold else "-",
        "repeat_unit": call.repeat_unit,
        "genotype": genotype,
        "ci": ci,
        "normal_max": threshold.benign_max if threshold else None,
        "pathogenic_min": threshold.pathogenic_min if threshold else None,
        "status": status,
        "coverage": round(call.coverage, 1),
        "allele_reads": _format_reads(call),
        "allele_1": first,
        "allele_2": second,
        "ci_1_low": lo1,
        "ci_1_high": hi1,
        "ci_2_low": lo2,
        "ci_2_high": hi2,
        "allele_1_reads": reads1,
        "allele_2_reads": reads2,
        "clipped_reads": call.clipped_reads,
        "confidence": "low" if low else "not_assessed",
        "region": call.region,
    }


def _summary_rows(
    calls: list[RepeatCall],
    unavailable: dict[str, str] | None = None,
    *,
    x_copies: int = 2,
    include_flanks: bool = False,
    custom_build: str | None = None,
) -> tuple[list[dict[str, Value]], list[tuple[str, str, str]]]:
    records = []
    flagged = []
    unavailable = unavailable or {}
    rows = {call.variant_id: call for call in calls}
    for locus in unavailable:
        rows.setdefault(locus, RepeatCall(locus, "-", "", (), None, 0.0))
    for variant_id in sorted(rows):
        call = rows[variant_id]
        threshold = (
            _custom_threshold(call, custom_build)
            if custom_build is not None
            else THRESHOLDS.get(variant_id)
        )
        if (
            custom_build is None
            and not include_flanks
            and threshold is None
            and variant_id.split("_")[0] in THRESHOLDS
        ):
            continue  # Flanking repeat from the default catalog.
        why = unavailable.get(variant_id, "")
        status = why or classify(
            call, threshold, x_copies=x_copies, custom=custom_build is not None
        )
        values = _call_values(call, threshold, status, x_copies)
        records.append(values)
        label = f"{variant_id} ({values['disease']}, {values['inheritance']})"
        line = (
            f"{label}: {call.repeat_unit} {values['genotype']}"
            + (f" [CI {values['ci']}]" if call.intervals else "")
            + f" {status}"
        )
        note = unconfirmed(call, threshold, x_copies=x_copies)
        if why:
            flagged.append(("repeat_unavailable", variant_id, f"{label}: {why}"))
            continue
        if threshold is None:
            if call.clipped_reads:
                flagged.append(("repeat_clipped_reads", variant_id, line))
            continue
        unresolved = status.startswith("unresolved")
        if unresolved or note:
            flagged.append(("repeat_unconfirmed", variant_id, line))
        if call.clipped_reads or (
            not unresolved
            and status.removesuffix(note) not in ("normal", "-", "no call")
        ):
            flagged.append(("repeat_outside_normal_range", variant_id, line))
    return records, flagged


def _write_table(
    path: str,
    rows: list[dict[str, Value]],
    table_format: str = "tsv",
    metadata: dict[str, str] | None = None,
) -> None:
    write_table(
        path,
        REPEAT_COLUMNS,
        ([row[column.name] for column in REPEAT_COLUMNS] for row in rows),
        table_format,
        metadata=metadata,
    )


def write_summary(
    path: str,
    calls: list[RepeatCall],
    unavailable: dict[str, str] | None = None,
    *,
    x_copies: int = 2,
) -> list[tuple[str, str, str]]:
    """Write a repeat summary and return its warnings."""
    rows, warnings = _summary_rows(calls, unavailable, x_copies=x_copies)
    _write_table(path, rows)
    return warnings


def _eh_variants(catalog: list[EHRow]) -> list[RepeatCall]:
    """Rows for selected catalog variants the caller could not size."""
    calls = []
    for row in catalog:
        variant_ids = eh_variant_ids(row)
        regions = row.get("ReferenceRegion")
        regions = regions if isinstance(regions, list) else [regions]
        motifs = re.findall(r"\(([^)]+)\)", str(row.get("LocusStructure", "")))
        for i, variant_id in enumerate(variant_ids):
            calls.append(
                RepeatCall(
                    str(variant_id),
                    motifs[i] if len(motifs) == len(variant_ids) else "",
                    str(regions[i] or "") if i < len(regions) else "",
                    (),
                    None,
                    0.0,
                )
            )
    return calls


def _requested_loci(value: str | None) -> set[str]:
    if value is None:
        return set()
    ids = {item.strip() for item in value.split(",")}
    if "" in ids:
        raise UsageError(
            "--loci must be a comma-separated list of nonempty catalog IDs."
        )
    return ids


def catalog_loci(aln: Alignment, caller: str) -> set[str]:
    """The repeats of the bundled (or ExpansionHunter's shipped) catalog for
    the input's build."""
    if caller != "expansionhunter":
        return {
            name
            for row in long_read_repeats.catalog_rows(aln, caller)
            if (name := bed_locus(row, caller))
        }
    return {call.variant_id for call in _eh_variants(read_eh_catalog(_catalog(aln)))}


def choose_caller(choice: str | None, platform: str | None) -> str:
    """``choice``, else LongTR for Nanopore and PacBio reads and
    ExpansionHunter for others."""
    long_reads = platform in LONG_READ_PLATFORMS
    if choice == "expansionhunter" and long_reads:
        raise UsageError(
            f"ExpansionHunter sizes repeats from short reads, and these are "
            f"{platform} reads. Use --caller longtr or --caller strkit."
        )
    if choice in LONG_READ_CALLERS and platform and not long_reads:
        raise UsageError(
            f"{TOOL_NAMES[choice]} sizes repeats from Nanopore or PacBio reads, "
            f"and these are {platform} reads. Use --caller expansionhunter."
        )
    return choice or ("longtr" if long_reads else "expansionhunter")


def _run_expansionhunter(
    aln: Alignment, reference: str, catalog_path: str, sex: str, prefix: str,
    debug: bool,
) -> list[RepeatCall]:  # fmt: skip
    expansion_hunter = env_tool("ExpansionHunter", "expansionhunter")
    logging.info("Sizing repeat expansions with ExpansionHunter...")
    try:
        run_command(
            [*expansion_hunter, "--reads", aln.path, "--reference", reference,
             "--variant-catalog", catalog_path, "--output-prefix", prefix,
             "--sex", sex, "--threads", aln.threads],
            capture_output=not debug,
        )  # fmt: skip
    except subprocess.CalledProcessError as e:
        detail = (e.stderr or "").strip().splitlines()[-1:] if e.stderr else []
        raise WGSExtractError(
            f"ExpansionHunter failed (exit {e.returncode})"
            + (f": {detail[0]}" if detail else ".")
        ) from e
    result = current_result()
    result.add_output(f"{prefix}.vcf", "repeat_calls")
    result.add_output(f"{prefix}.json", "expansionhunter_report")
    return parse_expansionhunter(f"{prefix}.json")


def _run_long_reads(
    aln: Alignment, reference: str, caller: str, rows: list[str], sex: str,
    prefix: str, platform: str | None, x_copies: int, declared_x_copies: int | None,
) -> list[RepeatCall]:  # fmt: skip
    result = current_result()
    if caller == "longtr":
        vcf = long_read_repeats.run_longtr(aln, reference, rows, x_copies, prefix)
        result.add_output(vcf, "repeat_calls")
        calls = long_read_repeats.parse_longtr(vcf)
    else:
        vcf, report = long_read_repeats.run_strkit(
            aln, reference, rows, sex, prefix, platform, x_copies=declared_x_copies
        )
        result.add_output(vcf, "repeat_calls")
        result.add_output(report, "strkit_report")
        calls = long_read_repeats.parse_strkit(report)
    return long_read_repeats.with_clipped_reads(aln, rows, calls, caller)


def _eh_call_sex(
    sex: str, x_copies: int, declared_x_copies: int | None, catalog: list[EHRow]
) -> str:
    if declared_x_copies is None:
        return sex
    caller_sex = "male" if x_copies == 1 else "female"
    if caller_sex != sex and eh_has_y(catalog):
        raise UsageError(
            "ExpansionHunter cannot set X and Y ploidy independently. Use a catalog "
            "without Y loci or --loci to select only the other loci."
        )
    return caller_sex


def run_str(params: HealthRepeatsParams, *, debug: bool = False) -> None:
    check_format(params.table_format)
    if params.catalog_format and not params.catalog:
        raise UsageError("--catalog-format needs --catalog.")
    requested = _requested_loci(params.loci)
    aln = open_alignment(params, purpose="health repeats")
    reference = aln.require_reference()
    platform = input_platform(aln.path, reference)
    if not params.caller and platform is None:
        refuse_mixed_platforms(aln.path, reference, "--caller")
    caller = choose_caller(params.caller, platform)
    if caller == "longtr" and long_read_repeats.is_r9(get_bam_header(aln.path) or ""):
        warn(
            "r9_reads",
            "These look like Nanopore R9.4.1 reads, and LongTR drops reads "
            "below mean quality 30, which leaves most R9 loci uncalled. "
            "--caller strkit handles R9 reads better.",
        )
    suffix = ""
    if requested:
        digest = hashlib.sha256(",".join(sorted(requested)).encode()).hexdigest()[:12]
        suffix = f"-{digest}"
    prefix = str(Path(aln.outdir, f"{aln.stem}.str{suffix}"))
    result = current_result()
    result.set_reference(reference)
    catalog_input = expand_path(params.catalog) if params.catalog else None
    summary = table_path(prefix, params.table_format)
    if catalog_input:
        outputs = [f"{prefix}{suffix}" for suffix in CALLER_OUTPUTS[caller]]
        refuse_output_aliases(
            [*outputs, summary, result.manifest_path_for_output(outputs[0])],
            [catalog_input],
            input_indexes=False,
        )
    result.add_input(catalog_input, "repeat_catalog")
    custom = (
        CustomCatalog.read(catalog_input, caller, params.catalog_format)
        if catalog_input
        else None
    )
    prepared = custom.prepare(aln.lengths, caller, requested) if custom else None
    if caller == "expansionhunter":
        catalog_path = catalog_input or _catalog(aln)
        selected = (
            [_canonical_eh_row(row, aln.build) for row in prepared.eh]
            if prepared
            else []
        )
        write_catalog = custom is not None and selected != custom.json_rows
        if not custom and requested:
            catalog = read_eh_catalog(catalog_path)
            check_loci(requested, {str(row["LocusId"]) for row in catalog})
            selected = [row for row in catalog if row["LocusId"] in requested]
            write_catalog = True
        env_tool("ExpansionHunter", "expansionhunter")
        sex, x_copies = _sample_ploidy(aln, params)
        ploidy_rows = selected
        if params.x_copies is not None and not custom and not requested:
            ploidy_rows = read_eh_catalog(catalog_path)
        caller_sex = _eh_call_sex(sex, x_copies, params.x_copies, ploidy_rows)
        with ExitStack() as stack:
            if write_catalog:
                work = stack.enter_context(scratch_directory(aln.outdir, ".eh_"))
                subset = Path(work, "catalog.json")
                subset.write_text(json.dumps(selected), encoding="utf-8", newline="\n")
                catalog_path = str(subset)
            calls = _run_expansionhunter(
                aln,
                reference,
                catalog_path,
                caller_sex,
                prefix,
                debug,
            )
        if selected:
            by_id = {call.variant_id: call for call in calls}
            for row in _eh_variants(selected):
                by_id.setdefault(row.variant_id, row)
            calls = list(by_id.values())
    else:
        rows = (
            [_canonical_bed_row(row, caller, aln.build) for row in prepared.bed]
            if prepared
            else long_read_repeats.catalog_rows(aln, caller)
        )
        if not custom and requested:
            ids = [bed_locus(row, caller) for row in rows]
            check_loci(requested, set(ids))
            rows = [
                row for row, name in zip(rows, ids, strict=True) if name in requested
            ]
        env_tool({"longtr": "LongTR", "strkit": "strkit"}[caller], caller)
        sex, x_copies = _sample_ploidy(aln, params)
        if (
            caller == "strkit"
            and sex not in ("male", "female")
            and any(strip_chr_prefix(row.split("\t", 1)[0]) == "Y" for row in rows)
        ):
            raise UsageError("For Y loci with --x-copies, STRkit also needs --sex.")
        calls = _run_long_reads(
            aln,
            reference,
            caller,
            rows,
            sex,
            prefix,
            platform,
            x_copies,
            params.x_copies,
        )

    unavailable = {}
    if params.catalog is None and not requested:
        catalog_ids = {c.variant_id for c in calls} | catalog_loci(aln, caller)
        unavailable = dict.fromkeys(
            sorted(set(THRESHOLDS) - catalog_ids),
            f"not available on {aln.build}: the bundled catalog lacks it",
        )
    records, warnings = _summary_rows(
        calls,
        unavailable,
        x_copies=x_copies,
        include_flanks=bool(requested),
        custom_build=aln.build if custom else None,
    )
    metadata = None
    if params.table_format == "parquet":
        inputs = [aln.path]
        if catalog_input:
            inputs.append(catalog_input)
        metadata = provenance(inputs, reference_build=aln.build, sorted_by="locus")
    _write_table(summary, records, params.table_format, metadata)
    flagged = [w for w in warnings if w[0] == "repeat_outside_normal_range"]
    classified = {
        row["locus"]
        for row in records
        if row["pathogenic_min"] is not None and row["allele_1"] is not None
    }
    uncertain = sum(w[0] == "repeat_unconfirmed" for w in warnings)
    non_normal = {locus for code, locus, _ in warnings if code != "repeat_unavailable"}
    normal = len(classified - non_normal)
    summary_line = (
        f"{normal} of {len(classified)} disease repeats are in the normal range."
    )
    if custom:
        unclassified = sum(
            row["pathogenic_min"] is None and row["allele_1"] is not None
            for row in records
        )
        result.add_metrics(unclassified_repeats=unclassified)
        summary_line += f" Unclassified repeats: {unclassified}."
    logging.info(summary_line)
    result.add_output(summary, "repeat_summary")
    result.set_details({"repeat_calls": records, "requested_loci": sorted(requested)})
    result.add_metrics(
        sex=sex,
        x_copies=x_copies,
        declared_x_copies=params.x_copies,
        repeat_caller=caller,
        disease_repeats=len(classified),
        flagged_repeats=len(flagged),
        unconfirmed_repeats=uncertain,
        normal_repeats=normal,
    )
    for code, locus, line in warnings:
        logging.warning(f"  {line}")
        result.warn(code, line, locus=locus)
    if flagged:
        logging.warning(
            "Repeat sizing from sequencing reads isn't a diagnosis; confirm "
            "anything outside the normal range with a clinical test."
        )
    logging.info(f"Repeat calls: {summary} ({TOOL_NAMES[caller]}: {prefix}.*)")


cmd_str = cli_handler(HealthRepeatsParams, run_str, debug="debug")
