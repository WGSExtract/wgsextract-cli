"""Detailed summary analysis for consumer microarray RAW genotype files.

Parses a raw-data export (plain text, gzip, or single-file ZIP; 4-column TSV/CSV
or 5-column AncestryDNA), detects its chip revision, computes formatting/order
integrity counters, per-chromosome call/zygosity/reference-comparison/ploidy
statistics, and allele frequency distribution, and renders both monospaced text
and styled HTML (for the standalone HTML report and GUI Result Card).
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.builds import display_build
from wgsextract_cli.core.microarray.raw_parse import (
    SNV_BASES,
    RawRow,
    is_par_raw_chrom,
    is_x_par,
    known_build_for_par,
    normalize_chrom,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
    parse_rows,
)
from wgsextract_cli.core.microarray.ref_bases import (
    PRIMARY_CHROMS,
    fetch_fasta_bases,
    find_local_fasta_for_build,
    load_ref_bases,
)
from wgsextract_cli.core.microarray.revisions import (
    Detection,
    declared_raw_build,
    decode_text,
    read_raw_bytes,
)
from wgsextract_cli.core.microarray.templates import chr_to_int
from wgsextract_cli.core.par_regions import is_par_x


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
        "par_called",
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
        self.par_called = 0
        self.non_par_called = 0
        self.non_par_het = 0
        self.non_par_haploid = 0
        self.non_par_diploid = 0
        self.ref_evaluated = 0
        self.ref_full = 0
        self.ref_half = 0
        self.ref_var = 0


def _order_block_key(raw: str) -> str:
    """Contig key for coordinate-order checks; keeps PAR blocks (25/XY) distinct from X."""
    if is_par_raw_chrom(raw):
        return "PAR"
    return normalize_chrom(raw)


_HAPLOID_X_HET_LIMIT = 0.05


def _x_is_haploid(acc: _SeqAccum, *, min_calls_for_het_rate: int = 1) -> bool:
    if acc.non_par_called <= 0:
        return False
    return acc.non_par_haploid > acc.non_par_diploid or (
        acc.non_par_called >= min_calls_for_het_rate
        and (acc.non_par_het / acc.non_par_called) < _HAPLOID_X_HET_LIMIT
    )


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
        if acc.non_par_called > 0:
            return 1.0 if _x_is_haploid(acc) else 2.0
        if acc.par_called > 0:
            return 2.0
        return None
    if acc.haploid_calls > acc.diploid_calls:
        return 1.0
    return 2.0


def _infer_sex(per_seq: dict[str, _SeqAccum]) -> str | None:
    x_acc = per_seq.get("X")
    y_acc = per_seq.get("Y")
    if x_acc is None or x_acc.non_par_called < 50:
        return None

    x_het_rate = x_acc.non_par_het / x_acc.non_par_called
    x_supports_xx = x_het_rate >= 0.10 and not _x_is_haploid(x_acc)
    if y_acc is None or y_acc.num_probes < 10:
        # Some exports omit Y. Heterozygous X supports XX, but X alone
        # cannot distinguish XY from a single X without a Y chromosome.
        return "Female (XX)" if x_supports_xx else None

    y_called = y_acc.num_probes - y_acc.nocalls
    y_call_rate = y_called / y_acc.num_probes
    # Cross-hybridization gave up to 10.1% Y calls in XX samples, while
    # some XY 23andMe v3 files had only 39.4%. Leave the middle unresolved.
    if x_het_rate < _HAPLOID_X_HET_LIMIT and y_called >= 10 and y_call_rate >= 0.35:
        return "Male (XY)"
    if x_supports_xx and y_call_rate < 0.15:
        return "Female (XX)"
    return None


def quick_raw_sex(path: Path) -> str | None:
    """Reuse the kit's sex screen without reference lookups or a full report."""
    text = decode_text(read_raw_bytes(path, limit=32 << 20))
    header, _, _, rows = parse_rows(
        text.splitlines(), path.name, sex_chromosomes_only=True
    )
    return raw_rows_sex(header, rows)


def raw_rows_sex(header: list[str], rows: list[RawRow]) -> str | None:
    """Apply the quick sex screen to already parsed RAW rows."""
    build = declared_raw_build("\n".join(header))
    if not build:
        return None
    counts = {"X": _SeqAccum(), "Y": _SeqAccum()}
    seen: set[tuple[str, int]] = set()
    for _, raw_chrom, chrom, pos, gt in rows:
        if chrom not in counts or pos < 1 or (chrom, pos) in seen:
            continue
        if chrom == "X" and is_x_par(raw_chrom, pos, build) is not False:
            continue
        seen.add((chrom, pos))
        acc = counts[chrom]
        acc.num_probes += 1
        alleles, missing = normalize_genotype(gt)
        if missing or not set(alleles) <= SNV_BASES:
            acc.nocalls += 1
        elif chrom == "X":
            acc.non_par_called += 1
            if len(alleles) == 1:
                acc.non_par_haploid += 1
            elif len(alleles) == 2:
                acc.non_par_diploid += 1
                acc.non_par_het += alleles[0] != alleles[1]
    return _infer_sex(counts)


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


def analyze_raw_file(
    path: str | Path,
    *,
    template_roots: Sequence[str] = (),
    ref_hint: str | Path | None = None,
) -> RawInfoSummary:
    """Analyze a consumer microarray raw-data file in detail."""
    parsed = parse_raw_file(path, template_roots=template_roots)
    build = parsed.build
    par_build = known_build_for_par(parsed)
    ref_table = load_ref_bases(build)
    strand_quirks = parsed.strand_quirks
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

    for rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed.rows:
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

        allele, is_nocall = normalize_genotype(raw_gt)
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

        if norm_chrom == "X":
            par_status = (
                True if is_par_raw_chrom(raw_chrom) else is_par_x(pos, par_build)
            )
            if par_status is False:
                acc.non_par_called += 1
                if is_hap:
                    acc.non_par_haploid += 1
                else:
                    acc.non_par_diploid += 1
                    if is_het:
                        acc.non_par_het += 1
            elif par_status is True:
                acc.par_called += 1

        # Only single-base nucleotide alleles (A/C/G/T) can be compared to 1-bp REF.
        if pos >= 1 and all(ch in SNV_BASES for ch in allele):
            snv_called += 1
            ref_allele = normalize_strand_for_ref(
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
        filename=parsed.filename,
        md5=parsed.md5,
        vendor_version=parsed.vendor_version,
        build=build,
        build_source=parsed.build_source,
        ref_source=ref_source_label,
        inferred_sex=inferred_sex,
        detection=parsed.detection,
        skipped_lines=parsed.skipped_lines,
        duplicated_coords_adjacent=dup_coords,
        duplicated_labels_adjacent=dup_labels,
        out_of_order_transitions=ooo_transitions,
        out_of_order_total=ooo_total,
        totals=totals,
        sequences=tuple(seq_stats),
        alleles=alleles,
        snv_called=snv_called,
    )
