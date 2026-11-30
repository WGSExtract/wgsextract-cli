"""Detailed summary analysis for consumer microarray RAW genotype files.

Parses a raw-data export (plain text, gzip, or single-file ZIP; 4-column TSV/CSV
or 5-column AncestryDNA), detects its chip revision, computes formatting/order
integrity counters, per-chromosome call/zygosity/reference-comparison/ploidy
statistics, and allele frequency distribution, and renders both monospaced text
and styled HTML (for the standalone HTML report and GUI Result Card).
"""

from __future__ import annotations

import csv
import hashlib
import zipfile
import zlib
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.builds import canonical_build, display_build
from wgsextract_cli.core.microarray.quirks import load_strand_quirks
from wgsextract_cli.core.microarray.ref_bases import (
    PRIMARY_CHROMS,
    fetch_fasta_bases,
    find_local_fasta_for_build,
    load_ref_bases,
)
from wgsextract_cli.core.microarray.revisions import (
    _BUILD_CUES,
    _CHIP_CUES,
    _COLUMN_LABELS,
    _HEADER_LIMIT,
    _VENDOR_CUES,
    Detection,
    RawExport,
    _first,
    _header_month,
    decode_text,
    detect,
    fingerprint,
    read_raw_bytes,
)
from wgsextract_cli.core.microarray.templates import (
    chr_to_int,
    sort_alleles,
    vendor_chrom,
)
from wgsextract_cli.core.utils import WGSExtractError

_NOCALL_CHARS = frozenset("-0?N.")
_SNV_BASES = frozenset("ACGT")
_INDEL_BASES = frozenset("ID")
_COMPLEMENT = str.maketrans("ACGT", "TGCA")
_PAR_RAW_CHROMS = frozenset({"25", "XY", "PAR", "PAR1", "PAR2"})
_X_PAR_RANGES: dict[str, tuple[tuple[int, int], ...]] = {
    "hg19": ((60001, 2699520), (154931044, 155260560)),
    "hg38": ((10001, 2781479), (155701383, 156030895)),
}


@dataclass(frozen=True)
class SequenceStats:
    """Summary counts and percentages for one sequence (or the 'all' total row)."""

    name: str
    num_seq: int
    num_probes: int
    nocalls: int
    het: int
    hom: int
    ref_evaluated: int
    ref_full: int
    ref_half: int
    ref_var: int
    ploidy: float | None

    @property
    def called(self) -> int:
        return self.num_probes - self.nocalls

    @property
    def het_pct(self) -> float | None:
        return (100.0 * self.het / self.called) if self.called > 0 else None

    @property
    def hom_pct(self) -> float | None:
        return (100.0 * self.hom / self.called) if self.called > 0 else None

    @property
    def ref_full_pct(self) -> float | None:
        return (
            (100.0 * self.ref_full / self.ref_evaluated)
            if self.ref_evaluated > 0
            else None
        )

    @property
    def ref_half_pct(self) -> float | None:
        return (
            (100.0 * self.ref_half / self.ref_evaluated)
            if self.ref_evaluated > 0
            else None
        )

    @property
    def ref_var_pct(self) -> float | None:
        return (
            (100.0 * self.ref_var / self.ref_evaluated)
            if self.ref_evaluated > 0
            else None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "num_seq": self.num_seq,
            "num_probes": self.num_probes,
            "nocalls": self.nocalls,
            "called": self.called,
            "heterozygous": self.het,
            "homozygous": self.hom,
            "heterozygous_pct": round(self.het_pct, 4)
            if self.het_pct is not None
            else None,
            "homozygous_pct": round(self.hom_pct, 4)
            if self.hom_pct is not None
            else None,
            "ref_evaluated": self.ref_evaluated,
            "reference": self.ref_full,
            "half_variant": self.ref_half,
            "variant": self.ref_var,
            "reference_pct": round(self.ref_full_pct, 4)
            if self.ref_full_pct is not None
            else None,
            "half_variant_pct": round(self.ref_half_pct, 4)
            if self.ref_half_pct is not None
            else None,
            "variant_pct": round(self.ref_var_pct, 4)
            if self.ref_var_pct is not None
            else None,
            "ploidy": round(self.ploidy, 2) if self.ploidy is not None else None,
        }


@dataclass(frozen=True)
class AlleleStat:
    allele: str
    count: int
    pct: float

    def display_value(self) -> str:
        """Percent when >= 1%, exact count when < 1%."""
        return f"{self.pct:.3f}%" if self.pct >= 1.0 else f"{self.count:,}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "allele": self.allele,
            "count": self.count,
            "pct": round(self.pct, 4),
            "display": self.display_value(),
        }


@dataclass(frozen=True)
class RawInfoSummary:
    filename: str
    md5: str
    vendor_version: str
    build: str | None
    build_source: str
    ref_source: str | None
    inferred_sex: str | None
    detection: Detection
    skipped_lines: int
    duplicated_coords_adjacent: int
    duplicated_labels_adjacent: int
    out_of_order_transitions: int
    out_of_order_total: int
    totals: SequenceStats
    sequences: tuple[SequenceStats, ...]
    alleles: tuple[AlleleStat, ...]
    snv_called: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "md5": self.md5,
            "vendor_version": self.vendor_version,
            "build": self.build,
            "build_source": self.build_source,
            "ref_source": self.ref_source,
            "inferred_sex": self.inferred_sex,
            "skipped_lines": self.skipped_lines,
            "duplicated_coords_adjacent": self.duplicated_coords_adjacent,
            "duplicated_labels_adjacent": self.duplicated_labels_adjacent,
            "out_of_order_transitions": self.out_of_order_transitions,
            "out_of_order_total": self.out_of_order_total,
            "snv_called": self.snv_called,
            "totals": self.totals.to_dict(),
            "sequences": [seq.to_dict() for seq in self.sequences],
            "alleles": [allele.to_dict() for allele in self.alleles],
        }


class _SeqAccum:
    __slots__ = (
        "num_probes",
        "nocalls",
        "het",
        "hom",
        "haploid_calls",
        "diploid_calls",
        "non_par_called",
        "non_par_het",
        "non_par_haploid",
        "non_par_diploid",
        "ref_evaluated",
        "ref_full",
        "ref_half",
        "ref_var",
    )

    def __init__(self) -> None:
        self.num_probes = 0
        self.nocalls = 0
        self.het = 0
        self.hom = 0
        self.haploid_calls = 0
        self.diploid_calls = 0
        self.non_par_called = 0
        self.non_par_het = 0
        self.non_par_haploid = 0
        self.non_par_diploid = 0
        self.ref_evaluated = 0
        self.ref_full = 0
        self.ref_half = 0
        self.ref_var = 0


def _file_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _normalize_chrom(raw: str) -> str:
    cleaned = raw.strip().upper().removeprefix("CHR")
    mapped = vendor_chrom(cleaned)
    return "MT" if mapped == "M" else mapped


def _order_block_key(raw: str) -> str:
    """Contig key for coordinate-order checks; keeps PAR blocks (25/XY) distinct from X."""
    cleaned = raw.strip().upper().removeprefix("CHR")
    if cleaned in _PAR_RAW_CHROMS:
        return "PAR"
    mapped = vendor_chrom(cleaned)
    return "MT" if mapped == "M" else mapped


def _is_x_par(raw_chrom: str, pos: int, build: str | None) -> bool:
    if raw_chrom.strip().upper().removeprefix("CHR") in _PAR_RAW_CHROMS:
        return True
    canon = (canonical_build(build) or "") if build else ""
    ranges = _X_PAR_RANGES.get(canon, _X_PAR_RANGES["hg19"])
    return any(start <= pos <= end for start, end in ranges)


def _normalize_genotype(raw: str) -> tuple[str, bool]:
    """Return ``(canonical_allele, is_nocall)`` for a raw genotype string."""
    cleaned = raw.strip().upper()
    if not cleaned or any(ch in _NOCALL_CHARS for ch in cleaned):
        return "--", True
    if len(cleaned) == 2:
        return sort_alleles(cleaned), False
    return cleaned, False


def _x_is_haploid(acc: _SeqAccum) -> bool:
    called = acc.non_par_called or (acc.num_probes - acc.nocalls)
    if called <= 0:
        return False
    het = acc.non_par_het if acc.non_par_called else acc.het
    hap = acc.non_par_haploid if acc.non_par_called else acc.haploid_calls
    dip = acc.non_par_diploid if acc.non_par_called else acc.diploid_calls
    return hap > dip or (het / called) < 0.05


def _infer_ploidy(
    chrom: str, acc: _SeqAccum, *, inferred_sex: str | None = None
) -> float | None:
    called = acc.num_probes - acc.nocalls
    if called <= 0:
        return None
    if chrom == "MT":
        return 1.0
    if chrom == "Y":
        if inferred_sex == "Female (XX)" or (
            acc.num_probes >= 20 and (called / acc.num_probes) < 0.05
        ):
            return 0.0
        return 1.0
    if chrom == "X":
        return 1.0 if _x_is_haploid(acc) else 2.0
    if acc.haploid_calls > acc.diploid_calls:
        return 1.0
    return 2.0


def _infer_sex(per_seq: dict[str, _SeqAccum]) -> str | None:
    x_acc = per_seq.get("X")
    y_acc = per_seq.get("Y")
    x_called = (
        (x_acc.non_par_called or (x_acc.num_probes - x_acc.nocalls)) if x_acc else 0
    )
    y_called = (y_acc.num_probes - y_acc.nocalls) if y_acc else 0
    if x_called < 50:
        return None
    assert x_acc is not None
    x_haploid = _x_is_haploid(x_acc)
    y_call_rate = (y_called / y_acc.num_probes) if (y_acc and y_acc.num_probes) else 0.0
    if x_haploid and (y_acc is None or y_acc.num_probes == 0 or y_call_rate >= 0.15):
        return "Male (XY)"
    if not x_haploid and (y_acc is None or y_acc.num_probes == 0 or y_call_rate < 0.25):
        return "Female (XX)"
    return None


def _vendor_version_text(detection: Detection) -> str:
    export = detection.export
    best = detection.best
    if best is not None and (best.match in {"exact", "markers"} or best.score >= 0.5):
        rev = best.revision
        variant = f" ({rev.variant})" if rev.variant else ""
        return f"{rev.vendor} {rev.chip}{variant} — {rev.revision} [{rev.id}]"
    parts = [p for p in (export.vendor, export.declared_chip) if p]
    return ", ".join(parts) if parts else "Unknown"


def _select_build(detection: Detection) -> tuple[str | None, str]:
    best = detection.best
    if best is not None and best.match == "exact":
        return best.revision.build, "detected revision"
    if detection.export.declared_build:
        return detection.export.declared_build, "file header"
    if best is not None and best.score >= 0.5:
        return best.revision.build, "closest detected revision"
    return "GRCh37", "assumed default (no build detected or declared)"


def _classify_ref(allele: str, ref_base: str, acc: _SeqAccum) -> None:
    acc.ref_evaluated += 1
    if len(allele) == 1:
        if allele == ref_base:
            acc.ref_full += 1
        else:
            acc.ref_var += 1
    else:
        a1, a2 = allele[0], allele[1]
        if a1 == ref_base and a2 == ref_base:
            acc.ref_full += 1
        elif a1 == ref_base or a2 == ref_base:
            acc.ref_half += 1
        else:
            acc.ref_var += 1


def _is_valid_genotype(raw_gt: str) -> bool:
    """Validate that a genotype field uses only supported SNP, indel, or no-call symbols."""
    cleaned = raw_gt.strip().upper()
    if not cleaned:
        return True
    if len(cleaned) > 2:
        return False
    chars = set(cleaned)
    if chars <= _SNV_BASES or chars <= _INDEL_BASES or chars <= _NOCALL_CHARS:
        return True
    # Allow partial no-calls such as "A-" or "-I", normalized to no-call.
    valid_alleles = _SNV_BASES | _INDEL_BASES
    return (
        len(cleaned) == 2
        and bool(chars & _NOCALL_CHARS)
        and chars <= (valid_alleles | _NOCALL_CHARS)
    )


def _infer_delimiter(body: Sequence[str]) -> str:
    """Infer TSV vs CSV from column headers or structurally valid data rows."""
    sample = body[:50]
    for line in sample:
        for delim in ("\t", ","):
            if delim not in line:
                continue
            parts = (
                next(csv.reader([line], delimiter=delim))
                if '"' in line
                else line.split(delim)
            )
            if len(parts) >= 4 and parts[0].strip().lower() in _COLUMN_LABELS:
                return delim
    for line in sample:
        for delim in ("\t", ","):
            if delim not in line:
                continue
            parts = (
                next(csv.reader([line], delimiter=delim))
                if '"' in line
                else line.split(delim)
            )
            if (
                len(parts) >= 4
                and parts[0].strip()
                and parts[1].strip()
                and parts[2].strip().isdigit()
            ):
                return delim
    return "\t" if any("\t" in line for line in sample) else ","


def _strand_quirk_map(
    detection: Detection,
) -> dict[tuple[str, str, int], tuple[frozenset[str], frozenset[str]]]:
    """Map ``(rsid, norm_chrom, pos) -> (reported_bases, forward_bases)`` for known
    reverse-strand markers of the detected chip revision."""
    best = detection.best
    if best is None or (best.match not in {"exact", "markers"} and best.score < 0.5):
        return {}
    rev_id = best.revision.id
    template = best.revision.template
    mapping: dict[tuple[str, str, int], tuple[frozenset[str], frozenset[str]]] = {}
    for quirk in load_strand_quirks():
        if quirk.revision == rev_id or (template and template in quirk.templates):
            key = (quirk.marker, _normalize_chrom(quirk.chrom), int(quirk.position))
            mapping[key] = (frozenset(quirk.reported), frozenset(quirk.forward))
    return mapping


def _normalize_strand_for_ref(
    allele: str,
    quirk_alleles: tuple[frozenset[str], frozenset[str]] | None,
) -> str:
    """Complement a reverse-strand vendor call to forward strand before REF comparison.

    Leaves already-forward calls (e.g. WGS Extract corrected exports) untouched.
    """
    if quirk_alleles is None:
        return allele
    reported_set, forward_set = quirk_alleles
    allele_chars = set(allele)
    if allele_chars <= reported_set and not (allele_chars <= forward_set):
        return allele.translate(_COMPLEMENT)
    return allele


def _parse_rows(
    lines: list[str], name: str
) -> tuple[list[str], str, int, list[tuple[str, str, str, int, str]]]:
    """Parse raw microarray lines into ``(header, layout, skipped, rows)``.

    Each parsed row is ``(rsid, raw_chrom, norm_chrom, pos, raw_genotype)``.
    Badly formatted data lines are counted in ``skipped`` rather than aborting.
    """
    header = [line.strip() for line in lines[:_HEADER_LIMIT] if line[:1] == "#"]
    body = [line for line in lines if line[:1] != "#" and line.strip()]
    if not body:
        raise WGSExtractError(f"{name} contains no markers.")
    delimiter = _infer_delimiter(body)
    has_quotes = any('"' in line for line in body)
    parsed_fields = (
        list(csv.reader(body, delimiter=delimiter))
        if has_quotes
        else [line.split(delimiter) for line in body]
    )
    if parsed_fields[0] and parsed_fields[0][0].strip().lower() in _COLUMN_LABELS:
        header.append(delimiter.join(parsed_fields[0]))

    skipped = 0
    rows: list[tuple[str, str, str, int, str]] = []
    first_col_count = 0

    for fields in parsed_fields:
        if not fields:
            continue
        first_cell = fields[0].strip().lower()
        if first_cell in _COLUMN_LABELS:
            continue
        if len(fields) < 4:
            skipped += 1
            continue
        rsid = fields[0].strip()
        raw_chrom = fields[1].strip()
        pos_text = fields[2].strip()
        if not rsid or not raw_chrom or not pos_text.isdigit():
            skipped += 1
            continue
        pos = int(pos_text)
        if len(fields) >= 5:
            a1 = fields[3].strip()
            a2 = fields[4].strip()
            raw_gt = f"{a1}{a2}" if (a1 or a2) else "--"
            cols = 5
        else:
            raw_gt = fields[3].strip()
            cols = 4
        if not _is_valid_genotype(raw_gt):
            skipped += 1
            continue
        if first_col_count == 0:
            first_col_count = cols
        rows.append((rsid, raw_chrom, _normalize_chrom(raw_chrom), pos, raw_gt))

    if not rows:
        raise WGSExtractError(f"{name} contains no valid markers.")
    layout = ("tsv" if delimiter == "\t" else "csv") + str(first_col_count or 4)
    return header, layout, skipped, rows


def analyze_raw_file(
    path: str | Path,
    *,
    template_roots: Sequence[str] = (),
    ref_hint: str | Path | None = None,
) -> RawInfoSummary:
    """Analyze a consumer microarray raw-data file in detail."""
    file_path = Path(path)
    try:
        md5_hex = _file_md5(file_path)
        text = decode_text(read_raw_bytes(file_path))
        lines = text.splitlines()
        del text
        header, layout, skipped_lines, rows = _parse_rows(lines, file_path.name)
        del lines
    except (
        OSError,
        EOFError,
        UnicodeDecodeError,
        csv.Error,
        zlib.error,
        zipfile.BadZipFile,
    ) as error:
        raise WGSExtractError(
            f"Cannot read microarray file {file_path}: {error}"
        ) from error

    header_text = "\n".join(header)
    declared_chip = next(
        (m.group(1) for pattern in _CHIP_CUES if (m := pattern.search(header_text))),
        None,
    )
    export = RawExport(
        vendor=_first(_VENDOR_CUES, header_text),
        declared_chip=declared_chip,
        declared_build=_first(_BUILD_CUES, header_text),
        export_month=_header_month(header_text),
        layout=layout,
        fingerprint=fingerprint(
            (rsid, raw_chrom, str(pos)) for rsid, raw_chrom, _, pos, _ in rows
        ),
    )
    detection = detect(export, template_roots=template_roots)
    build, build_source = _select_build(detection)

    # Pass 1: ordering/duplicate counters, per-sequence call stats, allele counts,
    # and reference-base comparison via packaged table (collecting misses for FASTA fallback).
    ref_table = load_ref_bases(build)
    strand_quirks = _strand_quirk_map(detection)
    per_seq: dict[str, _SeqAccum] = {}
    allele_counts: Counter[str] = Counter()
    pending_ref: list[tuple[str, int, str]] = []

    dup_coords = 0
    dup_labels = 0
    ooo_transitions = 0
    ooo_total = 0
    snv_called = 0

    prev_rsid: str | None = None
    prev_block: str | None = None
    prev_pos = -1
    max_pos_by_block: dict[str, int] = {}

    for rsid, raw_chrom, norm_chrom, pos, raw_gt in rows:
        block_key = _order_block_key(raw_chrom)
        if prev_rsid is not None and rsid == prev_rsid:
            dup_labels += 1
        if prev_block == block_key and pos > 0:
            if pos == prev_pos:
                dup_coords += 1
            elif prev_pos > 0 and pos < prev_pos:
                ooo_transitions += 1
        if pos > 0:
            prev_max = max_pos_by_block.get(block_key, 0)
            if pos < prev_max:
                ooo_total += 1
            else:
                max_pos_by_block[block_key] = pos
        prev_rsid = rsid
        prev_block = block_key
        prev_pos = pos

        acc = per_seq.get(norm_chrom)
        if acc is None:
            acc = _SeqAccum()
            per_seq[norm_chrom] = acc
        acc.num_probes += 1

        allele, is_nocall = _normalize_genotype(raw_gt)
        allele_counts[allele] += 1
        if is_nocall:
            acc.nocalls += 1
            continue

        is_het = len(allele) == 2 and allele[0] != allele[1]
        is_hap = len(allele) == 1
        if is_hap:
            acc.hom += 1
            acc.haploid_calls += 1
        elif is_het:
            acc.het += 1
            acc.diploid_calls += 1
        else:
            acc.hom += 1
            acc.diploid_calls += 1

        if norm_chrom == "X" and not _is_x_par(raw_chrom, pos, build):
            acc.non_par_called += 1
            if is_hap:
                acc.non_par_haploid += 1
            else:
                acc.non_par_diploid += 1
                if is_het:
                    acc.non_par_het += 1

        # Only single-base nucleotide alleles (A/C/G/T) can be compared to 1-bp REF.
        if pos >= 1 and all(ch in _SNV_BASES for ch in allele):
            snv_called += 1
            ref_allele = _normalize_strand_for_ref(
                allele, strand_quirks.get((rsid, norm_chrom, pos))
            )
            ref_base = ref_table.get(norm_chrom, pos) if ref_table is not None else None
            if ref_base is not None:
                _classify_ref(ref_allele, ref_base, acc)
            else:
                pending_ref.append((norm_chrom, pos, ref_allele))

    # Optional FASTA fallback for sites absent from the packaged table (or other builds).
    ref_sources: list[str] = []
    if ref_table is not None:
        ref_sources.append(f"packaged {display_build(build) or build} library")
    if pending_ref:
        fasta_path = find_local_fasta_for_build(build, ref_hint)
        if fasta_path is not None:
            missing_by_chrom: dict[str, set[int]] = defaultdict(set)
            for norm_chrom, pos, _allele in pending_ref:
                missing_by_chrom[norm_chrom].add(pos)
            fasta_bases = fetch_fasta_bases(fasta_path, missing_by_chrom)
            if fasta_bases:
                ref_sources.append(f"FASTA {fasta_path.name}")
                for norm_chrom, pos, allele in pending_ref:
                    ref_base = fasta_bases.get((norm_chrom, pos))
                    if ref_base is not None:
                        _classify_ref(allele, ref_base, per_seq[norm_chrom])

    # Order sequences: 1..22, X, Y, MT, then any additional contigs.
    primary_rank = {c: i for i, c in enumerate(PRIMARY_CHROMS)}
    ordered_chroms = sorted(
        per_seq,
        key=lambda c: (primary_rank.get(c, 100), chr_to_int(c), c),
    )

    inferred_sex = _infer_sex(per_seq)
    seq_stats: list[SequenceStats] = []
    tot_probes = tot_nocalls = tot_het = tot_hom = 0
    tot_ref_eval = tot_ref_full = tot_ref_half = tot_ref_var = 0
    weighted_ploidy_num = 0.0
    weighted_ploidy_den = 0

    for chrom in ordered_chroms:
        acc = per_seq[chrom]
        ploidy = _infer_ploidy(chrom, acc, inferred_sex=inferred_sex)
        stats = SequenceStats(
            name=chrom,
            num_seq=1,
            num_probes=acc.num_probes,
            nocalls=acc.nocalls,
            het=acc.het,
            hom=acc.hom,
            ref_evaluated=acc.ref_evaluated,
            ref_full=acc.ref_full,
            ref_half=acc.ref_half,
            ref_var=acc.ref_var,
            ploidy=ploidy,
        )
        seq_stats.append(stats)
        tot_probes += acc.num_probes
        tot_nocalls += acc.nocalls
        tot_het += acc.het
        tot_hom += acc.hom
        tot_ref_eval += acc.ref_evaluated
        tot_ref_full += acc.ref_full
        tot_ref_half += acc.ref_half
        tot_ref_var += acc.ref_var
        if ploidy is not None and stats.called > 0:
            weighted_ploidy_num += ploidy * stats.called
            weighted_ploidy_den += stats.called

    overall_ploidy = (
        (weighted_ploidy_num / weighted_ploidy_den) if weighted_ploidy_den > 0 else None
    )
    totals = SequenceStats(
        name="all",
        num_seq=len(seq_stats),
        num_probes=tot_probes,
        nocalls=tot_nocalls,
        het=tot_het,
        hom=tot_hom,
        ref_evaluated=tot_ref_eval,
        ref_full=tot_ref_full,
        ref_half=tot_ref_half,
        ref_var=tot_ref_var,
        ploidy=overall_ploidy,
    )

    # Sort alleles: descending by count, with "--" placed last (matching summary layout).
    sorted_alleles = sorted(
        ((a, c) for a, c in allele_counts.items() if a != "--"),
        key=lambda item: (-item[1], item[0]),
    )
    if "--" in allele_counts:
        sorted_alleles.append(("--", allele_counts["--"]))
    alleles = tuple(
        AlleleStat(
            allele=allele,
            count=count,
            pct=(100.0 * count / tot_probes) if tot_probes > 0 else 0.0,
        )
        for allele, count in sorted_alleles
    )

    ref_source_label: str | None = None
    if ref_sources and tot_ref_eval > 0:
        cov_pct = (100.0 * tot_ref_eval / snv_called) if snv_called > 0 else 0.0
        ref_source_label = (
            f"{' + '.join(ref_sources)} "
            f"({tot_ref_eval:,} / {snv_called:,} called SNPs, {cov_pct:.1f}%)"
        )
    elif ref_sources:
        ref_source_label = f"{' + '.join(ref_sources)} (0 matching SNP sites)"

    return RawInfoSummary(
        filename=file_path.name,
        md5=md5_hex,
        vendor_version=_vendor_version_text(detection),
        build=build,
        build_source=build_source,
        ref_source=ref_source_label,
        inferred_sex=inferred_sex,
        detection=detection,
        skipped_lines=skipped_lines,
        duplicated_coords_adjacent=dup_coords,
        duplicated_labels_adjacent=dup_labels,
        out_of_order_transitions=ooo_transitions,
        out_of_order_total=ooo_total,
        totals=totals,
        sequences=tuple(seq_stats),
        alleles=alleles,
        snv_called=snv_called,
    )
