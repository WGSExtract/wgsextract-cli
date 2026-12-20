"""Conservative extraction of file origin metadata (lab, sequencer, platform,
aligner/caller, flowcell, run date, sample ID, and read metrics) from alignment,
FASTQ, and VCF/gVCF headers and read names.

Every inferred field carries an explicit provenance source ("header",
"read_name", "sequence", or "filename") so callers and UIs never conflate
verified header tags with read-name, sequence-profile, or filename hints.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Literal

from wgsextract_cli.core._header_parsing import read_group_samples, read_groups
from wgsextract_cli.core.alignment.metrics import determine_sequencer_with_source
from wgsextract_cli.core.alignment.sequencing import platform_from_metadata
from wgsextract_cli.core.vcf_header import attributes as vcf_attributes

OriginSource = Literal["header", "read_name", "sequence", "filename"]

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

# Unambiguous provider tags in filenames. Boundaries prevent loose substring
# matches inside unrelated sample names (e.g. resequencing.com.bam).
_BOUNDARY_L = r"(?<![A-Za-z0-9])"
_BOUNDARY_R = r"(?![A-Za-z0-9])"
_FILENAME_LAB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(_BOUNDARY_L + r"sequencing[._-]com" + _BOUNDARY_R, re.I),
        "Sequencing.com",
    ),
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
    (
        re.compile(_BOUNDARY_L + r"ancestry[ _-]?dna" + _BOUNDARY_R, re.I),
        "AncestryDNA",
    ),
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

# Ordered aligner matchers against @PG PN/ID/CL executable basename.
_ALIGNER_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^bwa[-_]?mem3(?:\.[A-Za-z0-9_]+)?$", re.I), "bwa-mem3"),
    (re.compile(r"^bwa[-_]?mem2(?:\.[A-Za-z0-9_]+)?$", re.I), "bwa-mem2"),
    (re.compile(r"^dragen(?:[-_].*)?$", re.I), "DRAGEN"),
    (re.compile(r"^dragmap(?:[-_].*)?$", re.I), "DRAGMAP"),
    (re.compile(r"^sentieon(?:[-_].*)?$", re.I), "Sentieon"),
    (re.compile(r"^(?:pbrun|parabricks|fq2bam)(?:[-_].*)?$", re.I), "Parabricks"),
    (re.compile(r"^minimap2(?:[-_].*)?$", re.I), "minimap2"),
    (re.compile(r"^pbmm2(?:[-_].*)?$", re.I), "pbmm2"),
    (re.compile(r"^dorado(?:[-_].*)?$", re.I), "Dorado"),
    (re.compile(r"^bowtie2(?:[-_].*)?$", re.I), "Bowtie2"),
    (re.compile(r"^bowtie(?:[-_].*)?$", re.I), "Bowtie"),
    (re.compile(r"^strobealign(?:[-_].*)?$", re.I), "strobealign"),
    (re.compile(r"^snap(?:[-_]?aligner)?$", re.I), "SNAP"),
    (re.compile(r"^isaac(?:[-_].*)?$", re.I), "Isaac"),
    (re.compile(r"^novoalign(?:[-_].*)?$", re.I), "Novoalign"),
    (re.compile(r"^star$", re.I), "STAR"),
    (re.compile(r"^hisat2(?:[-_].*)?$", re.I), "HISAT2"),
    (re.compile(r"^pbalign(?:[-_].*)?$", re.I), "pbalign"),
    (re.compile(r"^blasr(?:[-_].*)?$", re.I), "BLASR"),
    (re.compile(r"^bwa$", re.I), "bwa"),
)

_BWA_ALIGN_SUBCOMMANDS = frozenset({"mem", "aln", "sampe", "samse", "bwasw", "fastmap"})
_SENTIEON_ALIGN_TOKENS = frozenset({"bwa", "minimap2", "align"})

_ISO_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:[T\s].*)?$")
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
_VCF_CLAIR3_VER_RE = re.compile(
    r"^##clair3(?:[_-]?version)?=(?:clair3[\s_=:v-]*)?v?([0-9]+(?:\.[0-9A-Za-z_-]+)*)?$",
    re.I,
)
_VCF_CLAIR3_SRC_RE = re.compile(
    r"^##source=clair3(?:[\s_=:v-]*([0-9]+(?:\.[0-9A-Za-z_-]+)*))?$",
    re.I,
)
_VCF_CLAIR3_CMD_PREFIX_RE = re.compile(r"^##(?:cl|commandline)=(.+)$", re.I)
_CLAIR3_EXE_BASENAMES = frozenset({"clair3", "run_clair3.sh", "clair3.py"})
_SHELL_OR_PYTHON_WRAPPERS = frozenset({"env", "sh", "bash", "python", "python3"})


def _tokenize_command_line(raw: str) -> list[str]:
    text = raw.strip()
    if not text:
        return []
    try:
        tokens = shlex.split(text)
    except ValueError:
        return []
    # Some VCF writers wrap the entire command string in outer quotes, e.g.
    # `##commandline="bash /opt/run_clair3.sh --bam_fn=a.bam"` or
    # `##commandline="/opt/run_clair3.sh --bam_fn=a.bam"`. Only unwrap when the
    # inner tokenization is unambiguously a command + arguments (a shell/python
    # wrapper or an executable followed by a CLI flag), NEVER splitting a lone
    # quoted path containing spaces like `"/opt/Clair3 tools/bcftools"`.
    if (
        len(tokens) == 1
        and " " in tokens[0]
        and len(text) >= 2
        and text[0] == text[-1]
        and text[0] in ('"', "'")
        and _exe_basename(tokens[0]) not in _CLAIR3_EXE_BASENAMES
    ):
        try:
            inner = shlex.split(tokens[0])
        except ValueError:
            return tokens
        if len(inner) > 1 and (
            _exe_basename(inner[0]) in _SHELL_OR_PYTHON_WRAPPERS
            or (
                _exe_basename(inner[0]) in _CLAIR3_EXE_BASENAMES
                and inner[1].startswith("-")
            )
        ):
            return inner
    return tokens


def is_clair3_header_line(line: str) -> bool:
    """Return True only for explicit Clair3 metadata or a Clair3 command invocation."""
    if _VCF_CLAIR3_VER_RE.match(line) or _VCF_CLAIR3_SRC_RE.match(line):
        return True
    m = _VCF_CLAIR3_CMD_PREFIX_RE.match(line)
    if not m:
        return False
    tokens = _tokenize_command_line(m.group(1))
    if not tokens:
        return False
    idx = 0
    # Skip leading env/shell/python wrappers (e.g. `bash /opt/run_clair3.sh ...`,
    # `python3 /opt/clair3.py ...`, `env VAR=1 run_clair3.sh ...`).
    while idx < len(tokens):
        tok = tokens[idx]
        if "=" in tok and idx > 0 and _exe_basename(tokens[0]) == "env":
            idx += 1
            continue
        base = _exe_basename(tok)
        if base in _CLAIR3_EXE_BASENAMES:
            return True
        if base in _SHELL_OR_PYTHON_WRAPPERS:
            idx += 1
            continue
        return False
    return False


def _exe_basename(token: str) -> str:
    cleaned = token.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    slash = max(cleaned.rfind("/"), cleaned.rfind("\\"))
    return (cleaned[slash + 1 :] if slash >= 0 else cleaned).lower()


_VCF_BCFTOOLS_CALL_RE = re.compile(r"^##bcftools_callVersion=([^\s;+]+)")
_VCF_SOURCE_RE = re.compile(r"^##source=(.+)$", re.I)

_GATK_CALLING_IDS = frozenset(
    {"HaplotypeCaller", "GenotypeGVCFs", "Mutect2", "UnifiedGenotyper"}
)

# Strictly recognized variant callers when reported via ##source= lines.
_RECOGNIZED_CALLER_SOURCE_RE = re.compile(
    r"^(?:"
    r"dragen|"
    r"(?:google\s+)?deepvariant|"
    r"clair3|"
    r"freebayes|"
    r"strelka\d*|"
    r"octopus|"
    r"gatk\s+(?:haplotypecaller|genotypegvcfs|mutect2|unifiedgenotyper)|"
    r"sentieon\s+(?:haplotyper|dnascope|tnhaplotyper|tnscope)|"
    r"parabricks\s+(?:haplotypecaller|deepvariant|mutectcaller)|"
    r"bcftools\s+call|"
    r"platypus|"
    r"varscan\d*|"
    r"lofreq|"
    r"sniffles\d*|"
    r"delly|"
    r"cnvpytor|"
    r"spectre|"
    r"manta|"
    r"pbsv|"
    r"cutesv|"
    r"longshot|"
    r"nanocaller|"
    r"pepper"
    r")(?:\b|$)",
    re.I,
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


def lab_from_filename(filename: str | Path | None) -> str | None:
    """Detect an unambiguous sequencing provider tag from a file's basename."""
    if not filename:
        return None
    name = Path(filename).name
    for pattern, lab in _FILENAME_LAB_PATTERNS:
        if pattern.search(name):
            return lab
    return None


# Strip parenthetical sequencing-provider attributions from legacy SEQUENCERS
# labels before storing them as machine facts (e.g. generic SN serials must
# never expose "FTDNA" as a machine/provider fact).
_PROVIDER_LABEL_RE = re.compile(
    r"\s*\((?:Dante[^)]*|FTDNA|GeneDX|Illum|ProPhase[^)]*|YSEQ|ML)\)\s*$",
    re.I,
)


def _sanitize_machine_label(sequencer: str) -> str:
    cleaned = sequencer.strip()
    if cleaned.lower().startswith("solexa gaxx?"):
        return "Illumina / Solexa"
    stripped = _PROVIDER_LABEL_RE.sub("", cleaned).strip()
    if stripped == "Illumina NS 6000":
        return "Illumina NovaSeq 6000"
    return stripped or cleaned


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


def _split_cl_tokens(cl: str | None) -> list[str]:
    if not cl:
        return []
    try:
        return shlex.split(cl)
    except ValueError:
        return cl.split()


def _executable_basename(token: str) -> str:
    name = Path(token).name
    for suffix in (".exe", ".py", ".sh"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
            break
    return name


def _aligner_role_matches(
    label: str, pn: str | None, pg_id: str | None, tokens: Sequence[str]
) -> bool:
    """Verify multi-purpose tool suites actually ran an alignment step.

    Inspects ONLY the executable and immediate subcommand token so arbitrary
    argument values (e.g. ``sentieon driver -i bwa --algo Dedup``) never match.
    """
    lower_tokens = [tok.lower() for tok in tokens]
    subcmd = lower_tokens[1] if len(lower_tokens) > 1 else ""
    if label == "bwa":
        # When CL is provided, verify an alignment subcommand rather than `bwa index`.
        if subcmd and subcmd not in _BWA_ALIGN_SUBCOMMANDS:
            return False
        return True
    if label == "Sentieon":
        if lower_tokens:
            return subcmd in _SENTIEON_ALIGN_TOKENS
        probe = f"{pn or ''} {pg_id or ''}".lower()
        return any(tok in probe for tok in _SENTIEON_ALIGN_TOKENS)
    if label == "Parabricks":
        if lower_tokens:
            exe = _executable_basename(lower_tokens[0]).lower()
            return exe == "fq2bam" or subcmd == "fq2bam"
        probe = f"{pn or ''} {pg_id or ''}".lower()
        return "fq2bam" in probe
    if label == "Dorado":
        if lower_tokens:
            return subcmd == "aligner"
        probe = f"{pn or ''} {pg_id or ''}".lower()
        return "align" in probe
    if label == "DRAGEN":
        if any(
            tok in ("--enable-map-align=false", "--enable-map-align=0")
            for tok in lower_tokens
        ):
            return False
        return True
    return True


def _extract_aligner(header: str) -> str | None:
    """Extract the primary aligner name (and version when recorded) from @PG."""
    records = _program_records(header)
    for rec in records:
        pn = _clean_text(rec.get("PN"))
        pg_id = _clean_text(rec.get("ID"))
        cl = _clean_text(rec.get("CL"))
        vn = _clean_text(rec.get("VN"))
        tokens = _split_cl_tokens(cl)
        cl_exe = _executable_basename(tokens[0]) if tokens else None
        probe_targets = [t for t in (pn, pg_id, cl_exe) if t]
        for pattern, label in _ALIGNER_PATTERNS:
            if any(pattern.match(target) for target in probe_targets):
                if not _aligner_role_matches(label, pn, pg_id, tokens):
                    continue
                if vn and vn.lower() not in label.lower():
                    return f"{label} {vn}"
                return label
    return None


def _illumina_flowcell_from_qname(qname: str) -> str | None:
    """Parse Illumina flowcell ID via O(N) colon splitting without regex backtracking."""
    parts = qname.split(":")
    if len(parts) < 7:
        return None
    if not (
        parts[0]
        and parts[1].isdigit()
        and parts[3].isdigit()
        and parts[4].isdigit()
        and parts[5].isdigit()
    ):
        return None
    y_coord = parts[6].split("/", 1)[0]
    if not y_coord.isdigit():
        return None
    flowcell = parts[2]
    if 7 <= len(flowcell) <= 12 and flowcell.isalnum():
        return _clean_text(flowcell)
    return None


def _flowcell_from_qname(qname: str | None) -> str | None:
    if not qname:
        return None
    if fc := _illumina_flowcell_from_qname(qname):
        return fc
    for pattern in (_MGI_FLOWCELL_RE, _PACBIO_MOVIE_RE):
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

    # Lab / sequencing center: only from @RG CN: or unambiguous filename token.
    centers = _distinct_values(group.get("CN") for group in groups)
    if centers:
        origin["lab"] = _format_joined(centers)
        origin["lab_source"] = "header"
    elif file_lab := lab_from_filename(filename):
        origin["lab"] = file_lab
        origin["lab_source"] = "filename"

    # Machine / sequencer — determine actual evidence source directly so a header
    # @RG PL:ONT/ULTIMA selection is always tagged "header" even when QNAME also
    # resembles another pattern.
    detected_seq, detected_source = determine_sequencer_with_source(first_qname, header)
    models = _distinct_values(group.get("PM") for group in groups)
    if models:
        origin["machine"] = _format_joined(models)
        origin["machine_source"] = "header"
    elif sequencer and sequencer != "Unknown":
        origin["machine"] = _sanitize_machine_label(sequencer)
        if detected_seq == sequencer and detected_source is not None:
            origin["machine_source"] = detected_source
        else:
            origin["machine_source"] = detected_source or (
                "read_name" if first_qname else "header"
            )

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
            origin["platform_source"] = detected_source or (
                "read_name" if first_qname else "header"
            )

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
    platform_evidence: str | None = None,
    read_length: float | None = None,
    paired: bool | None = None,
    runs: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Extract structured ``file_origin`` facts for FASTQ input."""
    origin: dict[str, Any] = {}

    if file_lab := lab_from_filename(filename):
        origin["lab"] = file_lab
        origin["lab_source"] = "filename"

    if sequencer and sequencer != "Unknown":
        origin["machine"] = _sanitize_machine_label(sequencer)
        origin["machine_source"] = "read_name"

    if direct_platform := format_platform_label(platform):
        origin["platform"] = direct_platform
        evidence = (platform_evidence or "").lower()
        origin["platform_source"] = (
            "read_name" if "header tags" in evidence else "sequence"
        )
    elif seq_platform := _platform_from_sequencer_name(sequencer):
        origin["platform"] = seq_platform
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


def _is_recognized_caller_source(value: str) -> bool:
    return bool(_RECOGNIZED_CALLER_SOURCE_RE.match(value.strip()))


def _extract_vcf_caller(
    header: str, sources: Sequence[str] | None = None
) -> str | None:
    dragen: str | None = None
    deepvariant: str | None = None
    gatk_calling: str | None = None
    clair3: str | None = None
    bcftools_call: str | None = None
    source_callers: list[str] = []

    for line in header.splitlines():
        if not line.startswith("##"):
            continue
        if m := _VCF_DRAGEN_CMD_RE.match(line):
            attrs = vcf_attributes(m.group(1))
            cmd_opts = (attrs.get("CommandLineOptions") or "").lower()
            if "--enable-variant-caller=false" in cmd_opts:
                continue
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
            if cmd_id in _GATK_CALLING_IDS and gatk_calling is None:
                ver = _clean_text(attrs.get("Version"))
                gatk_calling = " ".join(part for part in ("GATK", cmd_id, ver) if part)
        elif m := _VCF_CLAIR3_VER_RE.match(line):
            if clair3 is None:
                ver = _clean_text(m.group(1))
                clair3 = f"Clair3 {ver}" if ver else "Clair3"
        elif m := _VCF_CLAIR3_SRC_RE.match(line):
            if clair3 is None:
                ver = _clean_text(m.group(1))
                clair3 = f"Clair3 {ver}" if ver else "Clair3"
        elif is_clair3_header_line(line):
            if clair3 is None:
                clair3 = "Clair3"
        elif m := _VCF_BCFTOOLS_CALL_RE.match(line):
            if bcftools_call is None:
                bcftools_call = f"bcftools call {m.group(1)}"
        elif m := _VCF_SOURCE_RE.match(line):
            if (val := _clean_text(m.group(1))) and _is_recognized_caller_source(val):
                source_callers.append(val)

    for preferred in (
        dragen,
        deepvariant,
        clair3,
        gatk_calling,
        bcftools_call,
    ):
        if preferred:
            return preferred
    if source_callers:
        return source_callers[0]
    if not header:
        for src in sources or ():
            if (val := _clean_text(src)) and _is_recognized_caller_source(val):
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
