"""Conservative extraction of file origin metadata (lab, sequencer, platform,
aligner/caller, flowcell, run date, sample ID, and read metrics) from alignment,
FASTQ, and VCF/gVCF headers and read names.

Every inferred field carries an explicit provenance source ("header",
"read_name", or "filename") so callers and UIs never conflate verified header
tags with filename hints.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core._header_parsing import read_group_samples, read_groups
from wgsextract_cli.core.alignment.sequencing import platform_from_metadata
from wgsextract_cli.core.vcf_header import attributes as vcf_attributes

OriginSource = Literal["header", "read_name", "filename"]

_PLACEHOLDERS = frozenset(
    {
        "",
        ".",
        "-",
        "none",
        "null",
        "na",
        "n/a",
        "unknown",
        "unspecified",
        "undef",
        "undefined",
        "default",
    }
)

_PLATFORM_LABELS: dict[str, str] = {
    "illumina": "Illumina",
    "dnbseq": "DNBSEQ",
    "bgiseq": "DNBSEQ",
    "mgi": "DNBSEQ",
    "pacbio": "PacBio",
    "ont": "ONT",
    "oxford nanopore": "ONT",
    "nanopore": "ONT",
    "ultima": "Ultima",
    "element": "Element",
    "iontorrent": "Ion Torrent",
    "complete": "Complete Genomics",
    "capillary": "Capillary",
    "ls454": "454",
    "solid": "SOLiD",
    "helics": "Helicos",
}

# Sequencer labels from SEQUENCERS (core/constants.py) whose instrument ID
# uniquely identifies a sequencing center or provider.
_SEQUENCER_LAB_HINTS: tuple[tuple[str, str], ...] = (
    ("(Dante", "Dante Labs"),
    ("(FTDNA)", "FTDNA"),
    ("(GeneDX)", "GeneDX"),
    ("(ProPhase", "ProPhase"),
    ("(YSEQ)", "YSEQ"),
)

# Unambiguous provider tags in filenames. Boundaries prevent loose substring
# matches inside unrelated sample names.
_BOUNDARY_L = r"(?<![A-Za-z0-9])"
_BOUNDARY_R = r"(?![A-Za-z0-9])"
_FILENAME_LAB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sequencing[._-]com(?![A-Za-z0-9])", re.I), "Sequencing.com"),
    (re.compile(_BOUNDARY_L + r"dante[ _-]?labs?" + _BOUNDARY_R, re.I), "Dante Labs"),
    (
        re.compile(_BOUNDARY_L + r"nebula(?:[ _-]?genomics)?" + _BOUNDARY_R, re.I),
        "Nebula Genomics",
    ),
    (re.compile(_BOUNDARY_L + r"yseq" + _BOUNDARY_R, re.I), "YSEQ"),
    (
        re.compile(
            _BOUNDARY_L
            + r"(?:ftdna|family[ _-]?tree[ _-]?dna|big[ _-]?y)"
            + _BOUNDARY_R,
            re.I,
        ),
        "FTDNA",
    ),
    (re.compile(_BOUNDARY_L + r"23andme" + _BOUNDARY_R, re.I), "23andMe"),
    (re.compile(_BOUNDARY_L + r"ancestry[ _-]?dna" + _BOUNDARY_R, re.I), "AncestryDNA"),
    (re.compile(_BOUNDARY_L + r"my[ _-]?heritage" + _BOUNDARY_R, re.I), "MyHeritage"),
    (re.compile(_BOUNDARY_L + r"novogene" + _BOUNDARY_R, re.I), "Novogene"),
    (
        re.compile(_BOUNDARY_L + r"full[ _-]?genomes" + _BOUNDARY_R, re.I),
        "Full Genomes",
    ),
    (
        re.compile(_BOUNDARY_L + r"veritas(?:[ _-]?genetics)?" + _BOUNDARY_R, re.I),
        "Veritas Genetics",
    ),
    (re.compile(_BOUNDARY_L + r"tellmegen" + _BOUNDARY_R, re.I), "tellmeGen"),
    (re.compile(_BOUNDARY_L + r"living[ _-]?dna" + _BOUNDARY_R, re.I), "Living DNA"),
    (re.compile(_BOUNDARY_L + r"bgi" + _BOUNDARY_R, re.I), "BGI"),
    (re.compile(_BOUNDARY_L + r"macrogen" + _BOUNDARY_R, re.I), "Macrogen"),
)

# Ordered aligner matchers against @PG PN/ID/CL executable names.
_ALIGNER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bbwa[-_]?mem3\b", re.I), "bwa-mem3"),
    (re.compile(r"\bbwa[-_]?mem2\b", re.I), "bwa-mem2"),
    (re.compile(r"\bdragen\b", re.I), "DRAGEN"),
    (re.compile(r"\bdragmap\b", re.I), "DRAGMAP"),
    (re.compile(r"\bsentieon\b", re.I), "Sentieon"),
    (re.compile(r"\b(?:parabricks|fq2bam)\b", re.I), "Parabricks"),
    (re.compile(r"\bminimap2\b", re.I), "minimap2"),
    (re.compile(r"\bpbmm2\b", re.I), "pbmm2"),
    (re.compile(r"\bdorado\b", re.I), "Dorado"),
    (re.compile(r"\bbowtie2\b", re.I), "Bowtie2"),
    (re.compile(r"\bbowtie\b", re.I), "Bowtie"),
    (re.compile(r"\bstrobealign\b", re.I), "strobealign"),
    (re.compile(r"\bsnap(?:[-_]?aligner)?\b", re.I), "SNAP"),
    (re.compile(r"\bisaac\b", re.I), "Isaac"),
    (re.compile(r"\bnovoalign\b", re.I), "Novoalign"),
    (re.compile(r"\bstar\b", re.I), "STAR"),
    (re.compile(r"\bhisat2\b", re.I), "HISAT2"),
    (re.compile(r"\bpbalign\b", re.I), "pbalign"),
    (re.compile(r"\bblasr\b", re.I), "BLASR"),
    (re.compile(r"\bbwa\b", re.I), "bwa"),
)

_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T\s].*)?$")
_ILLUMINA_FLOWCELL_RE = re.compile(
    r"^(?:M_|HWI-[A-Z]+|ST[-_])?[A-Za-z0-9_-]+:\d+:([A-Za-z0-9]{7,12}):\d:\d+:\d+:\d+"
)
_MGI_FLOWCELL_RE = re.compile(
    r"^(?:(?:PRO\d{7}|<NEBULA_ID>|N[A-Z0-9]{9}_[0-9_]{17}_ProPhase_BP_)_?)?"
    r"((?:E[12]\d{8}|FP2\d{8}|V3[05]0\d{6}|ML\d{9}|[CV]L?100\d{6}))L\d"
)
_PACBIO_MOVIE_RE = re.compile(r"^(m\d{5}e?_\d{6}_\d{6})(?:_s\d+)?/\d+/")

_VCF_CENTER_RE = re.compile(
    r"^##(?:center|sequencing[_-]?center|lab|provider|cn)=(.+)$", re.I
)
_VCF_DRAGEN_CMD_RE = re.compile(r"^##DRAGENCommandLine=<(.+)>$")
_VCF_DRAGEN_VER_RE = re.compile(r"^##DRAGEN(?:_version|Version)=(.+)$", re.I)
_VCF_GATK_CMD_RE = re.compile(r"^##GATKCommandLine=<(.+)>$")
_VCF_DEEPVARIANT_RE = re.compile(r"^##DeepVariant_version=(.+)$", re.I)
_VCF_CLAIR3_RE = re.compile(
    r"^##.*Clair3(?:[\s_=:v-]*([0-9]+(?:\.[0-9A-Za-z_-]+)*))?", re.I
)
_VCF_BCFTOOLS_RE = re.compile(r"^##bcftools_([a-zA-Z0-9_]+)Version=([^\s;+]+)")
_VCF_SOURCE_RE = re.compile(r"^##source=(.+)$", re.I)

_GATK_CALLING_IDS = frozenset(
    {"HaplotypeCaller", "GenotypeGVCFs", "Mutect2", "UnifiedGenotyper"}
)


def _clean_text(value: str | None) -> str | None:
    if not value:
        return None
    cleaned = value.strip().strip('"').strip("'").strip()
    if cleaned.lower() in _PLACEHOLDERS:
        return None
    return cleaned


def format_platform_label(raw: str | None) -> str | None:
    """Normalize a platform identifier to its user-facing display name."""
    cleaned = _clean_text(raw)
    if not cleaned:
        return None
    return _PLATFORM_LABELS.get(cleaned.lower(), cleaned)


def _distinct_values(values: Iterable[str | None]) -> list[str]:
    seen: dict[str, None] = {}
    for raw in values:
        cleaned = _clean_text(raw)
        if cleaned:
            seen[cleaned] = None
    return list(seen)


def _format_joined(values: Sequence[str], *, limit: int = 3) -> str | None:
    if not values:
        return None
    if len(values) <= limit:
        return ", ".join(values)
    return f"{', '.join(values[:limit])} (+{len(values) - limit} more)"


def _lab_from_sequencer(sequencer: str | None) -> str | None:
    if not sequencer:
        return None
    for marker, lab in _SEQUENCER_LAB_HINTS:
        if marker in sequencer:
            return lab
    return None


def lab_from_filename(filename: str | Path | None) -> str | None:
    """Detect an unambiguous sequencing provider tag from a file's basename."""
    if not filename:
        return None
    name = Path(filename).name
    for pattern, lab in _FILENAME_LAB_PATTERNS:
        if pattern.search(name):
            return lab
    return None


def _platform_from_sequencer_name(sequencer: str | None) -> str | None:
    if not sequencer or sequencer == "Unknown":
        return None
    if sequencer.startswith("Element"):
        return "Element"
    return format_platform_label(platform_from_metadata(sequencer=sequencer))


def _program_records(header: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    for line in header.splitlines():
        record, sep, rest = line.rstrip("\r\n").partition("\t")
        if record != "@PG" or not sep:
            continue
        fields: dict[str, str] = {}
        for part in rest.split("\t"):
            tag, colon, value = part.partition(":")
            if colon:
                fields[tag] = value
        if fields:
            records.append(fields)
    return records


def _extract_aligner(header: str) -> str | None:
    """Extract the primary aligner name (and version when recorded) from @PG."""
    records = _program_records(header)
    for rec in records:
        pn = _clean_text(rec.get("PN"))
        pg_id = _clean_text(rec.get("ID"))
        cl = _clean_text(rec.get("CL"))
        vn = _clean_text(rec.get("VN"))
        # Inspect PN and ID first, then the leading executable in CL so paths
        # to reference files or post-processing wrappers do not false-match.
        cl_head = ""
        if cl:
            tokens = cl.split()
            cl_head = " ".join(Path(tok).name for tok in tokens[:2])
        probe_targets = [t for t in (pn, pg_id, cl_head) if t]
        for pattern, label in _ALIGNER_PATTERNS:
            if any(pattern.search(target) for target in probe_targets):
                if (
                    label == "Sentieon"
                    and cl
                    and not re.search(r"\b(?:bwa|align|minimap2|fq2bam)\b", cl, re.I)
                ):
                    continue
                if vn and vn.lower() not in label.lower():
                    return f"{label} {vn}"
                return label
    return None


def _flowcell_from_qname(qname: str | None) -> str | None:
    if not qname:
        return None
    for pattern in (_ILLUMINA_FLOWCELL_RE, _MGI_FLOWCELL_RE, _PACBIO_MOVIE_RE):
        if m := pattern.match(qname):
            return _clean_text(m.group(1))
    return None


def _extract_run_date(groups: Sequence[dict[str, str]]) -> str | None:
    dates: list[str] = []
    for group in groups:
        raw = _clean_text(group.get("DT"))
        if not raw:
            continue
        if m := _ISO_DATE_RE.match(raw):
            year, month, day = (int(part) for part in m.group(1).split("-"))
            if 1990 <= year <= 2100 and 1 <= month <= 12 and 1 <= day <= 31:
                dates.append(m.group(1))
    return _format_joined(_distinct_values(dates), limit=2)


def _clean_reference(ref: str | None) -> str | None:
    cleaned = _clean_text(ref)
    if not cleaned:
        return None
    lower = cleaned.lower()
    if lower.startswith("unknown") or lower.startswith("none:"):
        return None
    return cleaned


def extract_alignment_origin(
    header: str,
    *,
    first_qname: str | None = None,
    sequencer: str | None = None,
    filename: str | Path | None = None,
    ref_model_str: str | None = None,
    avg_read_len: float | None = None,
    is_paired: bool | None = None,
    avg_insert_size: float | None = None,
) -> dict[str, Any]:
    """Extract structured ``file_origin`` facts for a BAM/CRAM alignment."""
    origin: dict[str, Any] = {}
    groups = read_groups(header)

    # Lab / sequencing center
    centers = _distinct_values(group.get("CN") for group in groups)
    if centers:
        origin["lab"] = _format_joined(centers)
        origin["lab_source"] = "header"
    elif seq_lab := _lab_from_sequencer(sequencer):
        origin["lab"] = seq_lab
        origin["lab_source"] = "read_name"
    elif file_lab := lab_from_filename(filename):
        origin["lab"] = file_lab
        origin["lab_source"] = "filename"

    # Machine / sequencer
    models = _distinct_values(group.get("PM") for group in groups)
    if models:
        origin["machine"] = _format_joined(models)
        origin["machine_source"] = "header"
    elif sequencer and sequencer != "Unknown":
        origin["machine"] = sequencer
        origin["machine_source"] = "read_name" if first_qname else "header"

    # Platform
    raw_platforms = _distinct_values(
        format_platform_label(group.get("PL")) for group in groups
    )
    if raw_platforms:
        origin["platform"] = _format_joined(raw_platforms)
        origin["platform_source"] = "header"
    else:
        inferred_pl = _platform_from_sequencer_name(sequencer) or format_platform_label(
            platform_from_metadata(header, first_qname, sequencer)
        )
        if inferred_pl:
            origin["platform"] = inferred_pl
            origin["platform_source"] = "read_name"

    # Aligner from @PG
    if aligner := _extract_aligner(header):
        origin["aligner"] = aligner
        origin["aligner_source"] = "header"

    # Flowcell / platform unit
    units = _distinct_values(group.get("PU") for group in groups)
    if units:
        origin["flowcell"] = _format_joined(units, limit=2)
        origin["flowcell_source"] = "header"
    elif fc := _flowcell_from_qname(first_qname):
        origin["flowcell"] = fc
        origin["flowcell_source"] = "read_name"

    # Run date
    if run_date := _extract_run_date(groups):
        origin["run_date"] = run_date
        origin["run_date_source"] = "header"

    # Sample ID
    samples = _distinct_values(read_group_samples(header))
    if samples:
        origin["sample_id"] = _format_joined(samples)
        origin["sample_id_source"] = "header"

    # Reference & read metrics
    if ref := _clean_reference(ref_model_str):
        origin["reference"] = ref
    if avg_read_len is not None and avg_read_len > 0:
        origin["read_length"] = round(float(avg_read_len), 1)
    if isinstance(is_paired, bool):
        origin["paired"] = is_paired
    if avg_insert_size is not None and avg_insert_size > 0:
        origin["insert_size"] = round(float(avg_insert_size), 1)

    return origin


def extract_fastq_origin(
    filename: str | Path | None,
    *,
    sequencer: str | None = None,
    platform: str | None = None,
    read_length: float | None = None,
    paired: bool | None = None,
    runs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract structured ``file_origin`` facts for FASTQ input."""
    origin: dict[str, Any] = {}

    if seq_lab := _lab_from_sequencer(sequencer):
        origin["lab"] = seq_lab
        origin["lab_source"] = "read_name"
    elif file_lab := lab_from_filename(filename):
        origin["lab"] = file_lab
        origin["lab_source"] = "filename"

    if sequencer and sequencer != "Unknown":
        origin["machine"] = sequencer
        origin["machine_source"] = "read_name"

    resolved_platform = format_platform_label(
        platform
    ) or _platform_from_sequencer_name(sequencer)
    if resolved_platform:
        origin["platform"] = resolved_platform
        origin["platform_source"] = "read_name"

    clean_runs = _distinct_values(runs or ())
    if clean_runs:
        origin["flowcell"] = _format_joined(clean_runs, limit=2)
        origin["flowcell_source"] = "read_name"

    if read_length is not None and read_length > 0:
        origin["read_length"] = round(float(read_length), 1)
    if isinstance(paired, bool):
        origin["paired"] = paired

    return origin


def _extract_vcf_caller(
    header: str, sources: Sequence[str] | None = None
) -> str | None:
    dragen: str | None = None
    deepvariant: str | None = None
    gatk_calling: str | None = None
    gatk_other: str | None = None
    clair3: str | None = None
    bcftools_call: str | None = None
    bcftools_other: str | None = None
    source_lines: list[str] = []

    for line in header.splitlines():
        if not line.startswith("##"):
            continue
        if m := _VCF_DRAGEN_CMD_RE.match(line):
            attrs = vcf_attributes(m.group(1))
            ver = _clean_text(attrs.get("Version"))
            dragen = f"DRAGEN {ver}" if ver else "DRAGEN"
        elif m := _VCF_DRAGEN_VER_RE.match(line):
            ver = _clean_text(m.group(1))
            dragen = f"DRAGEN {ver}" if ver else "DRAGEN"
        elif m := _VCF_DEEPVARIANT_RE.match(line):
            ver = _clean_text(m.group(1))
            deepvariant = f"DeepVariant {ver}" if ver else "DeepVariant"
        elif m := _VCF_GATK_CMD_RE.match(line):
            attrs = vcf_attributes(m.group(1))
            cmd_id = _clean_text(attrs.get("ID"))
            ver = _clean_text(attrs.get("Version"))
            label = " ".join(part for part in ("GATK", cmd_id, ver) if part)
            if cmd_id in _GATK_CALLING_IDS and gatk_calling is None:
                gatk_calling = label
            elif gatk_other is None:
                gatk_other = label
        elif "clair3" in line.lower() and clair3 is None:
            m = _VCF_CLAIR3_RE.match(line)
            ver = _clean_text(m.group(1)) if m else None
            clair3 = f"Clair3 {ver}" if ver else "Clair3"
        elif m := _VCF_BCFTOOLS_RE.match(line):
            sub, ver = m.group(1), m.group(2)
            label = f"bcftools {sub} {ver}"
            if sub.lower() == "call" and bcftools_call is None:
                bcftools_call = label
            elif bcftools_other is None:
                bcftools_other = label
        elif m := _VCF_SOURCE_RE.match(line):
            if val := _clean_text(m.group(1)):
                source_lines.append(val)

    for preferred in (
        dragen,
        deepvariant,
        clair3,
        gatk_calling,
        bcftools_call,
    ):
        if preferred:
            return preferred
    if source_lines:
        return source_lines[0]
    for fallback in (gatk_other, bcftools_other):
        if fallback:
            return fallback
    for src in sources or ():
        if val := _clean_text(src):
            return val
    return None


def _extract_vcf_center(header: str) -> str | None:
    for line in header.splitlines():
        if not line.startswith("##"):
            continue
        if m := _VCF_CENTER_RE.match(line):
            if val := _clean_text(m.group(1)):
                return val
    return None


def extract_vcf_origin(
    header: str,
    *,
    filename: str | Path | None = None,
    sources: Sequence[str] | None = None,
    reference: str | None = None,
    build: str | None = None,
    samples: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract structured ``file_origin`` facts for a VCF/gVCF/BCF file."""
    origin: dict[str, Any] = {}

    if center := _extract_vcf_center(header):
        origin["lab"] = center
        origin["lab_source"] = "header"
    elif file_lab := lab_from_filename(filename):
        origin["lab"] = file_lab
        origin["lab_source"] = "filename"

    if caller := _extract_vcf_caller(header, sources):
        origin["caller"] = caller
        origin["caller_source"] = "header"

    if ref := _clean_reference(reference):
        origin["reference"] = ref
    elif clean_build := _clean_reference(build):
        origin["reference"] = clean_build
    if clean_build := _clean_reference(build):
        origin["build"] = clean_build

    if samples is not None:
        clean_samples = _distinct_values(samples)
        origin["sample_count"] = len(samples)
        if len(clean_samples) == 1:
            origin["sample_id"] = clean_samples[0]
            origin["sample_id_source"] = "header"

    return origin
