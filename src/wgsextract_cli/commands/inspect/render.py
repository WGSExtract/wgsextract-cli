import csv
import io
import json
import logging
import math
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from wgsextract_cli.commands.inspect.breadth import (
    breadth_map,
    exact_breadth,
    parse_legacy_bincvg,
    parse_samtools_coverage,
    whole_contig_ns,
)
from wgsextract_cli.commands.inspect.metrics import IdxStat, is_primary_contig
from wgsextract_cli.commands.inspect.unaligned import (
    file_stats_line,
    read_length_lines,
    render_unaligned,
)
from wgsextract_cli.core.alignment.coverage_sampling import (
    contig_windows,
    contigs_with_reads,
    cram_reference_opts,
    sample_windows,
    sampled_bp,
    window_depths,
)
from wgsextract_cli.core.alignment.coverage_sampling import (
    sampled_mapped_bases as sampled_mapped_bases,
)
from wgsextract_cli.core.atomic_output import atomic_output
from wgsextract_cli.core.command_messages.info import LOG_MESSAGES
from wgsextract_cli.core.paths import absolute_path
from wgsextract_cli.core.region_selection import literal_region, normalized_region
from wgsextract_cli.core.results import current_result
from wgsextract_cli.core.utils import WGSExtractError, run_command, run_pipeline

_SEX_CHROMOSOMES = frozenset({"chrX", "chrY", "X", "Y"})
_cram_reference_opts = cram_reference_opts
_sample_windows = sample_windows


def _columns(mapped: str, raw: str, unit: str = "") -> str:
    """The MAPPED and RAW cells: each number right-aligned, its unit after it."""
    suffix = f" {unit}" if unit else ""
    return f"{mapped:>9}{suffix:<2}{raw:>12}{suffix:<2}".rstrip()


def _health_lines(health: Mapping[str, Any]) -> list[str]:
    """How the alignment was made: duplicates, quality binning, ALT mapping."""
    lines = []
    if health.get("duplicates_marked") is True:
        lines.append(
            f"{'Duplicates Marked':<28}Yes ({health.get('duplicate_pct')}% of reads "
            "near chr1:20 Mb)"
        )
    elif health.get("duplicates_marked") is False:
        lines.append(f"{'Duplicates Marked':<28}No (realign marks them)")
    levels = health.get("quality_levels")
    if levels:
        kind = (
            "binned"
            if health.get("quality_binned") or levels <= 8
            else "full resolution"
        )
        lines.append(f"{'Base Quality Values':<28}{levels} ({kind})")
    elif health.get("quality_binned"):
        lines.append(f"{'Base Quality Values':<28}binned (reads bin-quality @PG)")
    if mapq := health.get("map_quality"):
        lines.append(f"{'Map Quality':<28}Q{mapq[0]:.0f} ± {mapq[1]:.0f}")
    if baseq := health.get("base_quality"):
        lines.append(
            f"{'Base Quality':<28}{baseq[0]:.0f}% >=Q30; {baseq[1]:.0f}% >=Q20"
        )
    if health.get("alt_aware") is True:
        lines.append(f"{'ALT-aware Mapping':<28}Yes")
    elif health.get("alt_aware") is False:
        lines.append(
            f"{'ALT-aware Mapping':<28}No: reads in ALT-covered regions (HLA among "
            "them) are lost; realign recovers them"
        )
    return lines


def render_info(data: Mapping[str, Any], detailed: bool = False) -> str:
    """Generate the formatted console output string."""
    if (data.get("file_stats") or {}).get("unaligned"):
        return render_unaligned(data, detailed)
    output_lines = []
    total_breadth = ""
    if detailed and data.get("chrom_table_csv"):
        reader = list(csv.DictReader(io.StringIO(data["chrom_table_csv"])))

        # Check if we actually have any coverage data to show
        has_coverage = any(
            r.get("Breadth Coverage") for r in reader if r.get("Breadth Coverage")
        )

        header_line1 = LOG_MESSAGES["info_header1"]
        header_line2 = LOG_MESSAGES["info_header2"]
        if has_coverage:
            is_estimated = any(
                (r.get("Breadth Coverage") or "").strip().startswith("~")
                for r in reader
            )
            header_line1 += LOG_MESSAGES[
                "info_header_breadth_estimated"
                if is_estimated
                else "info_header_breadth"
            ]
            header_line2 += LOG_MESSAGES["info_header_coverage"]

        output_lines.append(
            f"{LOG_MESSAGES['info_rendering_name']}\n{header_line1}\n{header_line2}"
        )

        def fmt_num(val: str | int | float) -> str:
            val = int(float(val))
            if val == 0:
                return "0 K"
            if val >= 1_000_000:
                return f"{val / 1_000_000:.0f} M"
            return f"{val / 1_000:.0f} K" if val >= 1_000 else str(val)

        for r in reader:
            # As in v5, the sex chromosomes' depth is starred: expect it lower.
            sex = "*" if r["Seq Name"] in _SEX_CHROMOSOMES else " "
            row = f"{r['Seq Name']:<7} {fmt_num(r['Model Len']):>8} {fmt_num(r['Model N Len']):>8} {fmt_num(r['# Segs Map']):>9} {float(r['Map Gbases']):>8.2f} {float(r['Map ARD']):>6.0f} x{sex}"
            if has_coverage:
                row += f"{r['Breadth Coverage']:>10}"
                if r["Seq Name"] == "Total":
                    total_breadth = r["Breadth Coverage"].strip()
            output_lines.append(row.rstrip())
        if any(r["Seq Name"] in _SEX_CHROMOSOMES for r in reader):
            output_lines.append(f"* {LOG_MESSAGES['info_sex_depth_note']}")
        output_lines.append("\n" + "-" * 60 + "\n")

    m = data.get("metrics", {})
    if detailed:
        output_lines.append(
            f"{data.get('filename', 'Unknown')}\n{'':<28}{'MAPPED':>9}{'RAW':>14}"
        )
        output_lines.append(
            f"{LOG_MESSAGES['info_avg_read_depth']:<28}"
            + _columns(
                f"{m.get('ard_mapped', 0):.0f}", f"{m.get('ard_raw', 0):.0f}", "x"
            )
        )
        if m.get("ard_wes") is not None:
            output_lines.append(f"{'ARD (WES)':<28}{m['ard_wes']:>9.0f} x")
        output_lines.append(
            f"{LOG_MESSAGES['info_gigabases']:<28}"
            + _columns(
                f"{m.get('gbases_mapped', 0):.2f}", f"{m.get('gbases_raw', 0):.2f}"
            )
        )
        output_lines.append(
            f"{LOG_MESSAGES['info_read_segs']:<28}"
            + _columns(
                f"{m.get('reads_mapped_m', 0):.0f}",
                f"{m.get('reads_raw_m', 0):.0f}",
                "M",
            )
        )
        output_lines.append(
            f"{LOG_MESSAGES['info_reads']:<28}"
            + _columns(
                f"{m.get('reads_mapped_pct', 0):.0f}",
                f"{m.get('reads_raw_pct', 100):.0f}",
                "%",
            )
        )
        if total_breadth:
            # v5's Coverage: the Total row's breadth, after Breadth of Coverage.
            label = LOG_MESSAGES[
                "info_coverage_estimated"
                if total_breadth.startswith("~")
                else "info_coverage"
            ]
            output_lines.append(f"{label:<28}{total_breadth}")
        output_lines.append("")

    output_lines.append(
        f"{LOG_MESSAGES['info_ref_genome']:<28}{data.get('ref_model_str', 'Unknown')}"
    )
    if data.get("md5_signature"):
        output_lines.append(f"{'MD5 Signature:':<28}{data['md5_signature']}")
    if data.get("refined_ns"):
        output_lines.append(
            f"{LOG_MESSAGES['info_refined_ns']:<28}{LOG_MESSAGES['info_refined_ns_active']}"
        )

    if data.get("avg_read_len", 0) > 0:
        output_lines.append(
            f"{LOG_MESSAGES['info_avg_read_len']:<28}{data['avg_read_len']:.0f} bp (SD={data.get('std_read_len', 0):.0f} bp), {'Paired-end' if data.get('is_paired') else 'Single-end'}"
        )
        output_lines.append(
            f"{LOG_MESSAGES['info_avg_insert_size']:<28}{data.get('avg_insert_size', 0):.0f} bp (SD={data.get('std_insert_size', 0):.0f} bp)"
        )
        output_lines.extend(read_length_lines(data.get("read_lengths"), detailed))
    else:
        output_lines.append(
            f"{LOG_MESSAGES['info_avg_read_len']:<28}{LOG_MESSAGES['info_could_not_compute']}"
        )

    if detailed:
        output_lines.append(
            f"{LOG_MESSAGES['info_file_content']:<28}{data.get('file_content', 'Unknown')}"
        )

    if data.get("gender"):
        output_lines.append(
            f"{LOG_MESSAGES['info_bio_gender']:<28}{data.get('gender')}"
        )
    if data.get("sequencing_type"):
        kind = data["sequencing_type"]
        shown = (
            f"{kind} (exome; {m['ard_wes']:.0f} x over the exome regions)"
            if kind == "WES" and m.get("ard_wes") is not None
            else kind
        )
        output_lines.append(f"{'Sequencing Type':<28}{shown}")
    origin = data.get("file_origin") or {}
    sequencer = (
        origin.get("machine")
        if origin.get("machine_source") == "header" and origin.get("machine")
        else data.get("sequencer")
    )
    if sequencer:
        if sequencer != "Unknown":
            output_lines.append(f"{LOG_MESSAGES['info_sequencer']:<28}{sequencer}")
        elif detailed and data.get("first_qname"):
            output_lines.append(
                f"{LOG_MESSAGES['info_sequencer']:<28}Unknown: {data['first_qname']}"
            )

    if data.get("platforms"):
        output_lines.append(
            f"{LOG_MESSAGES['info_platforms']:<28}Mixed: {', '.join(data['platforms'])}"
        )
    if origin.get("lab"):
        lab_note = " (from filename)" if origin.get("lab_source") == "filename" else ""
        output_lines.append(f"{'Lab / Center':<28}{origin['lab']}{lab_note}")
    if origin.get("aligner"):
        output_lines.append(f"{'Aligner':<28}{origin['aligner']}")
    output_lines.extend(_health_lines(data.get("alignment_health") or {}))

    fstats = data.get("file_stats", {})
    output_lines.append(file_stats_line(fstats))
    if fstats.get("version"):
        output_lines.append(f"{'File Format':<28}{fstats['version']}")

    if detailed:
        glossary = [
            "\n" + "=" * 60,
            "GLOSSARY",
            "=" * 60,
            "TABLE COLUMNS:",
            "  Seq Name        - Reference sequence or chromosome name.",
            "  Model Len       - Total length of the reference sequence.",
            "  Model 'N' Len   - Number of 'N' bases (gaps) in the reference.",
            "  # Segs Map      - Count of read segments mapped to this sequence.",
            "  Map Gbases      - Billions of bases mapped to this sequence.",
            "  Map ARD         - Average Read Depth (Gbases / Effective Length).",
            "  Breadth Coverage- % of non-N sequence covered by at least one read.",
            "",
            "METRICS SUMMARY:",
            "  MAPPED          - Statistics for reads aligned to the reference.",
            "  RAW             - Statistics for all reads (aligned + unaligned).",
            "  Avg Read Depth  - Mean depth across all positions.",
            "  ARD (WES)       - Mean depth over the library's exome regions;",
            "                    measured when the genome-wide depth is under 10x.",
            "  Gigabases       - Total data volume in billions of base pairs.",
            "  Read Segs       - Total number of reads/segments in millions.",
            "  Reads %         - Percentage of total reads successfully mapped.",
            "  Coverage        - Total breadth, shown once Breadth of Coverage has run.",
            "",
            "REFERENCE GENOME:",
            "  Build Name      - e.g., hs38DH, hg19. (Chr)=Primary only, (Full)=All.",
            "  Mito Type       - rCRS (Modern) or Yoruba (Legacy) mtDNA reference.",
            "  SNs             - Total count of named sequences in the reference.",
            "",
            "OTHER:",
            "  Bio Gender      - Non-PAR depth screening; Unknown if insufficient.",
            "  Map Quality     - Mean ± SD mapping quality of reads near chr1:20 Mb.",
            "  Base Quality    - % of those reads' bases at Q30 or better; Q20 or better.",
            "  Avg Read Length - Mean base pairs per read (SD = standard deviation).",
            "  Avg Insert Size - Mean fragment length (pair span, or read length for single-end).",
            "  Read N50        - Long reads: half the bases are in reads at least",
            "                    this long (from the first 20,000 records).",
            "  Mapped Reads    - Long reads: % of reads (not records) that map.",
            "  File Content    - Auto (Autosomes), X/Y, Mito, Other (Alts), Unmap.",
            "  Sequencer       - Identified sequencing platform based on read IDs.",
            "  Sequencing Type - WES when the exome regions are deep (10x or more)",
            "                    and 5 times deeper than the genome; else WGS.",
            "  File Stats      - Sorted (by coordinate), Name sorted (mates side by",
            "                    side) or Unsorted; Indexed or not; file size.",
            "=" * 60,
        ]
        output_lines.extend(glossary)

    return "\n".join(output_lines) + "\n"


# Wider windows for counting the records that start in them: long reads start
# about once per read length, and decoding costs the same either way.
MAPPING_WINDOW_BP = 10_000
# Mapping windows on one contig are at least this far apart (see
# sampled_primary_share); human chromosomes' are about 3 Mb apart anyway.
MAPPING_WINDOW_GAP_BP = 1_000_000
MAPPING_UNAVAILABLE = "not estimated: no read starts in the sampled windows"


def region_file_tag(region: str | None) -> str:
    """Filename-safe tag that keys per-region coverage outputs."""
    if not region:
        return ""
    return "_" + (re.sub(r"[^A-Za-z0-9.]+", "_", region).strip("_") or "region")


def _input_reference_opts(input_p: str, ref_p: str | None) -> list[str]:
    """The CRAM reference for tools without --reference, such as flagstat."""
    opts = cram_reference_opts(input_p, ref_p)
    return ["--input-fmt-option", f"reference={opts[1]}"] if opts else []


def is_fresh_output(path: str, input_p: str) -> bool:
    """True when ``path`` is a non-empty file written after ``input_p`` last changed."""
    try:
        return (
            Path(path).stat().st_size > 0
            and Path(path).stat().st_mtime >= Path(input_p).stat().st_mtime
        )
    except OSError:
        return False


def existing_full_coverage(
    input_p: str,
    out_p: str,
    n_lengths: Mapping[str, int],
    contig_lengths: Mapping[str, int],
) -> dict[str, str]:
    """Breadth from a whole-file ``samtools coverage`` result newer than the
    input, or {} when there is none; never runs anything."""
    if not is_fresh_output(out_p, input_p):
        return {}
    try:
        covered = parse_samtools_coverage(out_p)
    except (OSError, ValueError, IndexError) as exc:
        logging.warning(f"Ignoring unreadable coverage file {out_p}: {exc}")
        return {}
    return exact_breadth(covered, True, n_lengths, contig_lengths) if covered else {}


def run_full_coverage(
    input_p: str,
    ref_p: str | None,
    out_p: str,
    region: str | None = None,
    legacy_p: str | None = None,
    n_lengths: Mapping[str, int] | None = None,
    contig_lengths: Mapping[str, int] | None = None,
) -> dict[str, str]:
    """Exact per-contig breadth of coverage via ``samtools coverage``, leaving
    out the `n_lengths` N bases of contigs covered whole (by `contig_lengths`).

    A previous result is reused only when it is newer than the input. For
    whole-file runs an up-to-date legacy ``_bincvg.csv`` is also accepted.
    """

    def breadth(covered: Mapping[str, tuple[int, int]]) -> dict[str, str]:
        return exact_breadth(covered, with_total, n_lengths, contig_lengths)

    with_total = not region
    candidates = [(out_p, parse_samtools_coverage)]
    if legacy_p:
        candidates.append((legacy_p, parse_legacy_bincvg))
    for cached, parser in candidates:
        if is_fresh_output(cached, input_p):
            try:
                covered = parser(cached)
            except (OSError, ValueError, IndexError) as exc:
                logging.warning(f"Ignoring unreadable coverage file {cached}: {exc}")
                continue
            if covered:
                logging.info(f"Using existing coverage results from {cached}")
                current_result().add_output(cached, "coverage")
                return breadth(covered)

    logging.info(f"Calculating breadth of coverage... saving to {out_p}")
    from contextlib import ExitStack

    from wgsextract_cli.core.working_copies import (
        AccessPattern,
        working_alignment,
        working_cram_reference,
    )

    region_args: list[str] = []
    if region:
        try:
            region_args = [
                "-r",
                normalized_region(region, contig_lengths or None, brace_contigs=True),
            ]
        except ValueError as exc:
            raise WGSExtractError(f"Invalid region: {exc}") from exc
    try:
        with atomic_output(out_p, retire_indexes=False) as tmp_p, ExitStack() as copies:
            access: AccessPattern = "sampled" if region else "sequential-once"
            disk = [(str(Path(out_p).parent), 8 * 1024**2)]
            reads = working_alignment(
                copies, input_p, access=access, disk=disk, indexed=bool(region)
            )
            ref = working_cram_reference(
                copies, input_p, ref_p, access=access, disk=disk
            )
            run_command(
                [
                    "samtools",
                    "coverage",
                    *cram_reference_opts(reads, ref),
                    *region_args,
                    "-o",
                    tmp_p,
                    reads,
                ]
            )
            covered = parse_samtools_coverage(tmp_p)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WGSExtractError(f"samtools coverage failed for {input_p}: {exc}") from exc
    current_result().add_output(out_p, "coverage")
    return breadth(covered)


def _resolve_sample_targets(
    idx_stats: Sequence[IdxStat], region: str | None
) -> list[tuple[str, int, int]]:
    """Return 1-based inclusive (contig, start, end) spans to sample."""
    lengths = {s["name"]: s["length"] for s in idx_stats if s["name"] != "*"}
    if not region:
        return [
            (name, 1, length)
            for name, length in lengths.items()
            if length > 100_000 and is_primary_contig(name)
        ]

    try:
        name, start, end = literal_region(region, lengths, clip=True)
    except ValueError as exc:
        raise WGSExtractError(f"Invalid region: {exc}") from exc
    return [(name, start + 1, end)]


# A CRAM need only decode FLAG, RNAME, POS and CIGAR to count records: 4x
# faster on a 30x ONT genome than decoding whole records. htslib 1.25
# requires the mask in decimal.
_COUNT_FIELDS = ["--input-fmt-option", f"required_fields={0x2E:d}"]


def _flagstat_counts(
    cmds: list[list[str]], names: Sequence[str], tmp: str, description: str
) -> dict[str, int]:
    """``names``' counts from a pipeline ending in ``samtools flagstat -O tsv``,
    QC-passed and QC-failed records together (as idxstats counts them)."""
    stats_p = Path(tmp, "flagstat.tsv")
    with open(stats_p, "wb") as out:
        run_pipeline(cmds, stdout=out, description=description)
    # The TSV also has percentage lines ("100.00%"), hence picking by name.
    return {
        name: int(passed) + int(failed)
        for passed, failed, name in (
            line.split("\t", 2)
            for line in stats_p.read_text(encoding="utf-8").splitlines()
        )
        if name in names
    }


def _mapped_and_primary(
    input_p: str, ref_p: str | None, bed_p: str, tmp: str
) -> tuple[int, int]:
    """Mapped and primary mapped records overlapping the BED's regions, each
    record counted once however many regions it overlaps."""
    counts = _flagstat_counts(
        [
            ["samtools", "view", "-u", "-M", "-L", bed_p, *_COUNT_FIELDS,
             *cram_reference_opts(input_p, ref_p), input_p],
            ["samtools", "flagstat", "-O", "tsv", "-"],
        ],
        ("mapped", "primary mapped"),
        tmp,
        "Sampled mapping counts",
    )  # fmt: skip
    return counts["mapped"], counts["primary mapped"]


def _spaced_windows(
    windows: Sequence[tuple[str, int, int]], gap: int
) -> list[tuple[str, int, int]]:
    """``windows`` (in order along each contig) thinned to at least ``gap``
    apart, so no record shorter than that spans from one into the next."""
    kept: list[tuple[str, int, int]] = []
    for window in windows:
        if not kept or kept[-1][0] != window[0] or window[1] - kept[-1][2] >= gap:
            kept.append(window)
    return kept


def _mapping_strata(
    windows: Sequence[tuple[str, int, int]],
    own: Sequence[tuple[str, int, int]],
    pooled: Sequence[tuple[str, int]],
) -> list[tuple[list[tuple[str, int, int]], float]]:
    """The windows grouped by how densely they sample their contig (chrM's
    one window covers most of it, a chromosome's a fraction of a percent),
    each group with the inverse of its sampled fraction. The pooled small
    contigs count as one. A record starting on a window's first base is
    not counted, so that base is not sampled."""
    pool = {name for name, _length in pooled}
    span = {name: length for name, _s, length in own}
    span[""] = sum(length for _name, length in pooled)
    sampled: dict[str, int] = {}
    for name, start, end in windows:
        unit = "" if name in pool else name
        sampled[unit] = sampled.get(unit, 0) + end - start - 1
    buckets: dict[int, list[str]] = {}
    for unit, bp in sampled.items():
        if bp > 0:
            buckets.setdefault(round(math.log(bp / span[unit], 1.25)), []).append(unit)
    strata = []
    for units in buckets.values():
        chosen = set(units)
        strata.append(
            (
                [w for w in windows if ("" if w[0] in pool else w[0]) in chosen],
                sum(span[u] for u in units) / sum(sampled[u] for u in units),
            )
        )
    return strata


def sampled_primary_share(
    input_p: str,
    ref_p: str | None,
    idx_stats: Sequence[IdxStat],
    temp_parent: str | None = None,
) -> tuple[float, int] | None:
    """The share of mapped records that are primary, and how many records it
    is measured from, sampled from evenly spaced 10 kb windows: idxstats
    counts every record, and long reads have many supplementary ones.

    Each record that starts in a window counts once, whatever its length: the
    records overlapping the windows less those overlapping their first bases.
    (Counting overlaps alone would favour long primary records over short
    split ones.) Windows are kept 1 Mb apart, so only a longer alignment can
    start in one and reach the next's first base, and be missed. Like
    idxstats, it counts QC-failed and duplicate records. Windows that sample
    their contig more densely (chrM) are counted apart and weighted less.

    None when no sampled primary record starts in a window: a mapped read
    always has a mapped primary record, so that sample is too sparse."""
    own, pooled = contigs_with_reads(idx_stats)
    windows = _spaced_windows(
        contig_windows(own, pooled, MAPPING_WINDOW_BP), MAPPING_WINDOW_GAP_BP
    )
    if not windows:
        return None
    logging.info(f"Estimating mapped reads from {len(windows)} sampled windows...")
    starts = est_mapped = est_primary = 0.0
    primary_starts = 0
    with tempfile.TemporaryDirectory(dir=temp_parent) as tmp:
        overlaps, first_bases = Path(tmp, "windows.bed"), Path(tmp, "first.bed")
        for stratum, weight in _mapping_strata(windows, own, pooled):
            overlaps.write_text(
                "".join(f"{n}\t{s}\t{e}\n" for n, s, e in stratum),
                encoding="utf-8",
                newline="\n",
            )
            first_bases.write_text(
                "".join(f"{n}\t{s}\t{s + 1}\n" for n, s, _ in stratum),
                encoding="utf-8",
                newline="\n",
            )
            mapped, primary = _mapped_and_primary(input_p, ref_p, str(overlaps), tmp)
            on_first, primary_on_first = _mapped_and_primary(
                input_p, ref_p, str(first_bases), tmp
            )
            starts += mapped - on_first
            primary_starts += primary - primary_on_first
            est_mapped += (mapped - on_first) * weight
            est_primary += (primary - primary_on_first) * weight
    if primary_starts <= 0:
        return None
    return est_primary / est_mapped, int(starts)


def exact_mapped_read_pct(
    input_p: str, ref_p: str | None, temp_parent: str | None = None
) -> float:
    """Percentage of primary records (reads) mapped, counting the whole file,
    QC-failed reads included."""
    with tempfile.TemporaryDirectory(dir=temp_parent) as tmp:
        counts = _flagstat_counts(
            [["samtools", "flagstat", "-O", "tsv", *_COUNT_FIELDS,
              *_input_reference_opts(input_p, ref_p), input_p]],
            ("primary", "primary mapped"),
            tmp,
            "Mapping counts",
        )  # fmt: skip
    reads = counts["primary"]
    return round(100 * counts["primary mapped"] / reads, 2) if reads else 0.0


def run_sampled_coverage(
    input_p: str,
    ref_p: str | None,
    idx_stats: Sequence[IdxStat],
    out_p: str,
    region: str | None = None,
    n_lengths: Mapping[str, int] | None = None,
) -> dict[str, str]:
    """Estimate breadth of coverage from evenly spaced 1 kb windows, leaving
    out the `n_lengths` N bases of contigs sampled whole.

    Windows falling in N runs are uncovered, so the covered share of a
    contig's span estimates its covered bases, of which the Ns are none."""
    targets = _resolve_sample_targets(idx_stats, region)
    if not targets:
        raise WGSExtractError(
            "No primary chromosomes found to sample; use --region to choose one."
        )
    windows = sample_windows(targets)
    logging.info(
        f"Estimating breadth of coverage from {len(windows)} sampled windows..."
    )

    from contextlib import ExitStack

    from wgsextract_cli.core.working_copies import (
        working_alignment,
        working_cram_reference,
    )

    sampled = sampled_bp(targets, windows)
    output_parent = str(absolute_path(out_p).parent)
    disk = [
        (
            output_parent,
            sum((end - start) * (len(name) + 32) for name, start, end in windows),
        )
    ]
    with ExitStack() as copies:
        reads = working_alignment(copies, input_p, access="sampled", disk=disk)
        reference = working_cram_reference(
            copies, input_p, ref_p, access="sampled", disk=disk
        )
        covered_bp = {
            name: covered
            for name, (covered, _depth) in window_depths(
                reads, reference, windows, output_parent
            ).items()
        }
    # Scale each contig's sampled fraction to its full span so the total is
    # length-weighted rather than window-weighted.
    spans = {name: end - start + 1 for name, start, end in targets}
    covered = {
        name: (
            round(covered_bp.get(name, 0) / sampled[name] * spans[name]),
            spans[name],
        )
        for name in sampled
    }
    lengths = {s["name"]: s["length"] for s in idx_stats}
    ns = whole_contig_ns(n_lengths or {}, lengths, spans)
    final_map = breadth_map(covered, with_total=not region, approx=True, excluded=ns)
    with open(out_p, "w", encoding="utf-8", newline="\n") as f:
        json.dump(final_map, f)
    current_result().add_output(out_p, "coverage")
    return final_map
