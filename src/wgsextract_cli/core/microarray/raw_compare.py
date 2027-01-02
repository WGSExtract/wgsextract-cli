"""Pairwise comparison engine for consumer microarray RAW genotype files.

Compares two RAW exports (plain text, gzip, or ZIP; 4-column TSV/CSV or
5-column AncestryDNA), reconciling pseudoautosomal (XY PAR) regions reported
under separate chromosomes (``25`` / ``XY``) vs lumped into ``X``, enforcing
diploid comparison on autosomes, ``XY`` PAR, and female non-PAR ``X`` while
allowing haploid-to-doubled equivalence on male non-PAR ``X``, ``Y``, and
``MT``.
"""

from __future__ import annotations

import tempfile
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from wgsextract_cli import __version__
from wgsextract_cli.core.builds import canonical_build, major_build_name
from wgsextract_cli.core.microarray.raw_info import _infer_sex, _SeqAccum, _x_is_haploid
from wgsextract_cli.core.microarray.raw_liftover import (
    lift_raw_file,
    provenance_line,
)
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    chain_directories,
    target_status,
)
from wgsextract_cli.core.microarray.raw_parse import (
    COMPLEMENT,
    INDEL_BASES,
    ParsedRawFile,
    build_key,
    is_par_raw_chrom,
    known_build_for_par,
    normalize_genotype,
    normalize_strand_for_ref,
    parse_raw_file,
)
from wgsextract_cli.core.microarray.revisions import template_id_cache
from wgsextract_cli.core.microarray.templates import chr_to_int, sort_alleles
from wgsextract_cli.core.par_regions import is_par_x
from wgsextract_cli.core.raw.bfa import IBS_EXACT, IBS_MISMATCH, IBS_PARTIAL
from wgsextract_cli.core.raw.segment_match import (
    DEFAULT_MIN_CM,
    DEFAULT_MIN_SNPS,
    SegmentMatchSummary,
    detect_marker_segments,
)

INLINE_MISMATCH_LIMIT = 100

_PRIMARY_COMPARE_CHROMS = (
    *(str(i) for i in range(1, 23)),
    "X",
    "XY",
    "Y",
    "MT",
)
_PRIMARY_RANK = {c: i for i, c in enumerate(_PRIMARY_COMPARE_CHROMS)}


@dataclass(frozen=True)
class RawFileStats:
    """Summary metadata and probe counts for one input file in a comparison."""

    filename: str
    md5: str
    vendor_version: str
    build: str | None
    build_source: str
    inferred_sex: str | None
    x_haploid: bool
    total_snps: int
    nocalls: int
    skipped_lines: int
    duplicate_positions: int
    par_probes: int
    par_encoding: str  # "explicit" (25/XY), "lumped_in_x", "mixed", or "none"

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "md5": self.md5,
            "vendor_version": self.vendor_version,
            "build": self.build,
            "build_source": self.build_source,
            "inferred_sex": self.inferred_sex,
            "x_haploid": self.x_haploid,
            "total_snps": self.total_snps,
            "nocalls": self.nocalls,
            "skipped_lines": self.skipped_lines,
            "duplicate_positions": self.duplicate_positions,
            "par_probes": self.par_probes,
            "par_encoding": self.par_encoding,
        }


@dataclass(frozen=True)
class ChromCompareStats:
    """Per-chromosome concordance counts."""

    chrom: str
    compared: int
    exact: int
    partial: int
    mixed_indel: int
    mismatch: int
    ploidy_mode: str  # "diploid" or "haploid"

    @property
    def matching_pct(self) -> float | None:
        return (100.0 * self.exact / self.compared) if self.compared > 0 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "chrom": self.chrom,
            "compared": self.compared,
            "exact": self.exact,
            "partial": self.partial,
            "mixed_indel": self.mixed_indel,
            "mismatch": self.mismatch,
            "matching_pct": round(self.matching_pct, 4)
            if self.matching_pct is not None
            else None,
            "ploidy_mode": self.ploidy_mode,
        }


@dataclass(frozen=True)
class MismatchRecord:
    """One discordant overlapping marker (0 shared alleles or mixed indel/SNV)."""

    rsid: str
    chrom: str
    pos: int
    file1_gt: str
    file2_gt: str
    category: str  # "mismatch" or "mixed_indel"
    notes: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "rsid": self.rsid,
            "chrom": self.chrom,
            "pos": self.pos,
            "file1": self.file1_gt,
            "file2": self.file2_gt,
            "category": self.category,
            "notes": self.notes,
        }


@dataclass(frozen=True)
class GenotypeCount:
    genotype: str
    count: int

    def to_dict(self) -> dict[str, Any]:
        return {"genotype": self.genotype, "count": self.count}


@dataclass(frozen=True)
class RawCompareSummary:
    """Complete result of comparing two consumer microarray RAW files."""

    compared_on: str
    file1: RawFileStats
    file2: RawFileStats
    match_mode: str  # "coordinates" or "rsid"
    build_mismatch: bool
    sex_mismatch: bool
    par_reconciled: bool
    strand_normalized: int
    verdict: str
    common_snps: int
    comparable_snps: int
    only_in_file1: int
    only_in_file2: int
    coverage_file1_pct: float
    coverage_file2_pct: float
    exact_matches: int
    partial_matches: int
    mixed_indels: int
    mismatches: int
    chromosomes: tuple[ChromCompareStats, ...]
    identical_distribution: tuple[GenotypeCount, ...]
    mismatch_records: tuple[MismatchRecord, ...]
    mismatches_file: str | None = None
    inline_mismatch_limit: int = INLINE_MISMATCH_LIMIT
    segment_match: SegmentMatchSummary | None = None
    liftover_note: str | None = None

    @property
    def matching_pct(self) -> float | None:
        return (
            (100.0 * self.exact_matches / self.comparable_snps)
            if self.comparable_snps > 0
            else None
        )

    @property
    def partial_pct(self) -> float | None:
        return (
            (100.0 * self.partial_matches / self.comparable_snps)
            if self.comparable_snps > 0
            else None
        )

    @property
    def mixed_indel_pct(self) -> float | None:
        return (
            (100.0 * self.mixed_indels / self.comparable_snps)
            if self.comparable_snps > 0
            else None
        )

    @property
    def mismatch_pct(self) -> float | None:
        return (
            (100.0 * self.mismatches / self.comparable_snps)
            if self.comparable_snps > 0
            else None
        )

    def with_mismatches_file(self, filename: str | None) -> RawCompareSummary:
        return replace(self, mismatches_file=filename)

    def with_segments_file(self, filename: str) -> RawCompareSummary:
        if self.segment_match is None:
            return self
        return replace(
            self, segment_match=self.segment_match.with_segments_file(filename)
        )

    @property
    def mismatches_count(self) -> int:
        """Report rows before any cap, including mixed-indel differences."""
        return self.mismatches + self.mixed_indels

    @property
    def mismatches_truncated(self) -> bool:
        return len(self.mismatch_records) < self.mismatches_count

    def to_dict(self) -> dict[str, Any]:
        inline = (
            not self.mismatches_truncated
            and self.mismatches_count < self.inline_mismatch_limit
        )
        return {
            "compared_on": self.compared_on,
            "file1": self.file1.to_dict(),
            "file2": self.file2.to_dict(),
            "match_mode": self.match_mode,
            "build_mismatch": self.build_mismatch,
            "sex_mismatch": self.sex_mismatch,
            "par_reconciled": self.par_reconciled,
            "strand_normalized": self.strand_normalized,
            "verdict": self.verdict,
            "common_snps": self.common_snps,
            "comparable_snps": self.comparable_snps,
            "only_in_file1": self.only_in_file1,
            "only_in_file2": self.only_in_file2,
            "coverage_file1_pct": round(self.coverage_file1_pct, 4),
            "coverage_file2_pct": round(self.coverage_file2_pct, 4),
            "exact_matches": self.exact_matches,
            "partial_matches": self.partial_matches,
            "mixed_indels": self.mixed_indels,
            "mismatches": self.mismatches,
            "matching_pct": round(self.matching_pct, 4)
            if self.matching_pct is not None
            else None,
            "chromosomes": [c.to_dict() for c in self.chromosomes],
            "identical_distribution": [
                g.to_dict() for g in self.identical_distribution
            ],
            "mismatches_count": self.mismatches_count,
            "mismatches_truncated": self.mismatches_truncated,
            "mismatches_inline": inline,
            "mismatches_file": self.mismatches_file,
            "mismatched_snps": [m.to_dict() for m in self.mismatch_records]
            if inline
            else [],
            **(
                {"segment_match": self.segment_match.to_dict()}
                if self.segment_match is not None
                else {}
            ),
            **(
                {"liftover_note": self.liftover_note}
                if self.liftover_note is not None
                else {}
            ),
        }


@dataclass(slots=True)
class _Marker:
    rsid: str
    compare_chrom: str
    pos: int
    allele: str
    is_nocall: bool
    raw_gt: str
    quirk_allele: str | None
    is_indel: bool


@dataclass(slots=True)
class _ChromAccum:
    compared: int = 0
    exact: int = 0
    partial: int = 0
    mixed_indel: int = 0
    mismatch: int = 0


def _chrom_sort_key(chrom: str) -> tuple[int, int, str]:
    return (_PRIMARY_RANK.get(chrom, 100), chr_to_int(chrom), chrom)


def _index_file(
    parsed: ParsedRawFile, *, by_rsid: bool
) -> tuple[
    RawFileStats, dict[tuple[str, int] | tuple[str, str], _Marker | list[_Marker]], int
]:
    """Index a parsed RAW file by coordinate or rsID, normalizing XY PAR into ``XY``."""
    build = parsed.build
    par_build = known_build_for_par(parsed)
    strand_quirks = parsed.strand_quirks
    index: dict[tuple[str, int] | tuple[str, str], _Marker | list[_Marker]] = {}

    nocalls = 0
    unindexed = 0
    duplicate_positions = 0
    seen_coords: set[tuple[str, int]] = set()
    par_explicit = 0
    par_lumped_x = 0

    x_acc = _SeqAccum()
    y_acc = _SeqAccum()

    for rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed.rows:
        explicit_par = is_par_raw_chrom(raw_chrom)
        if explicit_par:
            par_status: bool | None = True
            compare_chrom = "XY"
            par_explicit += 1
        elif norm_chrom == "X":
            par_status = is_par_x(pos, par_build)
            if par_status is True:
                compare_chrom = "XY"
                par_lumped_x += 1
            else:
                compare_chrom = "X"
        else:
            par_status = False
            compare_chrom = norm_chrom

        allele, is_nocall = normalize_genotype(raw_gt)
        if is_nocall:
            nocalls += 1
        quirk_allele: str | None = None
        is_indel = False
        if not is_nocall:
            is_indel = allele[0] in INDEL_BASES
            if not is_indel and pos >= 1:
                quirk = strand_quirks.get((rsid, norm_chrom, pos))
                if quirk is not None:
                    normalized = normalize_strand_for_ref(allele, quirk)
                    if normalized != allele:
                        quirk_allele = normalized
            if compare_chrom == "X" and par_status is False:
                x_acc.non_par_called += 1
                if len(allele) == 1:
                    x_acc.non_par_haploid += 1
                else:
                    x_acc.non_par_diploid += 1
                    if allele[0] != allele[1]:
                        x_acc.non_par_het += 1
        if compare_chrom == "Y":
            y_acc.num_probes += 1
            if is_nocall:
                y_acc.nocalls += 1

        marker = _Marker(
            rsid=rsid,
            compare_chrom=compare_chrom,
            pos=pos,
            allele=allele,
            is_nocall=is_nocall,
            raw_gt=raw_gt.strip().upper() or "--",
            quirk_allele=quirk_allele,
            is_indel=is_indel,
        )

        if by_rsid and pos > 0:
            coord = (compare_chrom, pos)
            if coord in seen_coords:
                duplicate_positions += 1
            else:
                seen_coords.add(coord)

        key: tuple[str, int] | tuple[str, str] | None
        if by_rsid:
            key = (rsid, compare_chrom) if rsid and rsid != "." else None
        else:
            key = (compare_chrom, pos) if pos > 0 else None

        if key is None:
            unindexed += 1
            continue

        existing = index.get(key)
        if existing is None:
            index[key] = marker
        elif isinstance(existing, list):
            existing.append(marker)
            if not by_rsid:
                duplicate_positions += 1
        else:
            index[key] = [existing, marker]
            if not by_rsid:
                duplicate_positions += 1

    if par_explicit and par_lumped_x:
        par_encoding = "mixed"
    elif par_explicit:
        par_encoding = "explicit"
    elif par_lumped_x:
        par_encoding = "lumped_in_x"
    else:
        par_encoding = "none"

    stats = RawFileStats(
        filename=parsed.filename,
        md5=parsed.md5,
        vendor_version=parsed.vendor_version,
        build=build,
        build_source=parsed.build_source,
        inferred_sex=_infer_sex({"X": x_acc, "Y": y_acc}),
        x_haploid=_x_is_haploid(x_acc, min_calls_for_het_rate=50),
        total_snps=len(parsed.rows),
        nocalls=nocalls,
        skipped_lines=parsed.skipped_lines,
        duplicate_positions=duplicate_positions,
        par_probes=par_explicit + par_lumped_x,
        par_encoding=par_encoding,
    )
    return stats, index, unindexed


def _pair_bucket(
    bucket1: _Marker | list[_Marker], bucket2: _Marker | list[_Marker]
) -> tuple[list[tuple[_Marker, _Marker]], int, int]:
    """Pair markers sharing one index key, returning ``(pairs, rem1, rem2)``."""
    if not isinstance(bucket1, list) and not isinstance(bucket2, list):
        return [(bucket1, bucket2)], 0, 0

    list1 = bucket1 if isinstance(bucket1, list) else [bucket1]
    list2 = bucket2 if isinstance(bucket2, list) else [bucket2]
    used1 = [False] * len(list1)
    used2 = [False] * len(list2)
    pairs: list[tuple[_Marker, _Marker]] = []

    # 1. Exact rsID matches first (preferring called rows over no-calls).
    order1 = sorted(range(len(list1)), key=lambda i: list1[i].is_nocall)
    order2 = sorted(range(len(list2)), key=lambda j: list2[j].is_nocall)
    for i in order1:
        if used1[i]:
            continue
        for j in order2:
            if not used2[j] and list1[i].rsid == list2[j].rsid:
                pairs.append((list1[i], list2[j]))
                used1[i] = True
                used2[j] = True
                break

    # 2. Same variant class (SNV with SNV, InDel with InDel) among remaining
    #    called markers; exclude no-calls so a no-call never consumes a called
    #    SNV ahead of an unpaired called InDel.
    for i in order1:
        if used1[i] or list1[i].is_nocall:
            continue
        for j in order2:
            if (
                not used2[j]
                and not list2[j].is_nocall
                and list1[i].is_indel == list2[j].is_indel
            ):
                pairs.append((list1[i], list2[j]))
                used1[i] = True
                used2[j] = True
                break

    # 3. Pair any leftover markers 1-to-1.
    rem1_idx = [i for i in order1 if not used1[i]]
    rem2_idx = [j for j in order2 if not used2[j]]
    for i, j in zip(rem1_idx, rem2_idx, strict=False):
        pairs.append((list1[i], list2[j]))
        used1[i] = True
        used2[j] = True

    return (
        pairs,
        sum(1 for u in used1 if not u),
        sum(1 for u in used2 if not u),
    )


def _is_strand_flip(gt1: str, gt2: str, *, is_haploid: bool) -> bool:
    if is_haploid:
        h1 = gt1[0] if (len(gt1) == 1 or gt1[0] == gt1[1]) else gt1
        h2 = gt2[0] if (len(gt2) == 1 or gt2[0] == gt2[1]) else gt2
        if len(h1) == 1 and len(h2) == 1:
            return h1.translate(COMPLEMENT) == h2
        if len(h1) == 2 and len(h2) == 2:
            return sort_alleles(h1.translate(COMPLEMENT)) == h2
        return False
    if len(gt1) == 2 and len(gt2) == 2:
        return sort_alleles(gt1.translate(COMPLEMENT)) == gt2
    if len(gt1) == 1 and len(gt2) == 1:
        return gt1.translate(COMPLEMENT) == gt2
    return False


def _compare_alleles(
    gt1: str, gt2: str, *, is_indel1: bool, is_indel2: bool, is_haploid: bool
) -> tuple[str, str | None, str]:
    """Compare two normalized called alleles; return ``(category, identical_gt, notes)``.

    Categories: ``"exact"``, ``"partial"``, ``"mixed_indel"``, ``"mismatch"``.
    """
    if is_indel1 != is_indel2:
        return "mixed_indel", None, "Mixed indel vs SNV"

    if is_haploid:
        h1 = gt1[0] if (len(gt1) == 1 or gt1[0] == gt1[1]) else gt1
        h2 = gt2[0] if (len(gt2) == 1 or gt2[0] == gt2[1]) else gt2
        if h1 == h2:
            # Canonical display for Identical Genotype Distribution:
            # fold A+AA into AA (matching diploid convention) while keeping
            # single-letter A when both files emitted 1-letter haploid calls.
            if len(h1) == 1 and (len(gt1) == 2 or len(gt2) == 2):
                return "exact", h1 + h1, ""
            return "exact", h1, ""
        if set(gt1) & set(gt2):
            return "partial", None, "Shared one allele"
        note = (
            "No shared alleles (possible strand flip)"
            if (not is_indel1 and _is_strand_flip(gt1, gt2, is_haploid=True))
            else "No shared alleles"
        )
        return "mismatch", None, note

    # Strictly diploid comparison (autosomes 1..22, XY PAR, female non-PAR X).
    if len(gt1) == 2 and len(gt2) == 2:
        if gt1 == gt2:
            return "exact", gt1, ""
        if set(gt1) & set(gt2):
            return "partial", None, "Shared one allele"
        note = (
            "No shared alleles (possible strand flip)"
            if (not is_indel1 and _is_strand_flip(gt1, gt2, is_haploid=False))
            else "No shared alleles"
        )
        return "mismatch", None, note

    if len(gt1) == 1 and len(gt2) == 1:
        if gt1 == gt2:
            return "exact", gt1, ""
        note = (
            "No shared alleles (possible strand flip; haploid call on diploid site)"
            if (not is_indel1 and _is_strand_flip(gt1, gt2, is_haploid=False))
            else "No shared alleles (haploid call on diploid site)"
        )
        return "mismatch", None, note

    # One haploid call and one diploid call on a strictly diploid site (e.g. XY PAR).
    if set(gt1) & set(gt2):
        return "partial", None, "Haploid vs diploid call on diploid site"
    return "mismatch", None, "No shared alleles (haploid call on diploid site)"


def _compare_calls(
    m1: _Marker, m2: _Marker, *, is_haploid: bool
) -> tuple[str, str | None, str, bool]:
    """Compare two markers, applying known revision strand quirks only when they resolve a mismatch."""
    cat, ident_gt, note = _compare_alleles(
        m1.allele,
        m2.allele,
        is_indel1=m1.is_indel,
        is_indel2=m2.is_indel,
        is_haploid=is_haploid,
    )
    if cat == "mismatch" and (
        m1.quirk_allele is not None or m2.quirk_allele is not None
    ):
        alt_cat, alt_ident, alt_note = _compare_alleles(
            m1.quirk_allele or m1.allele,
            m2.quirk_allele or m2.allele,
            is_indel1=m1.is_indel,
            is_indel2=m2.is_indel,
            is_haploid=is_haploid,
        )
        if alt_cat in {"exact", "partial"}:
            return alt_cat, alt_ident, alt_note, True
    return cat, ident_gt, note, False


def _verdict_text(
    comparable: int, exact: int, *, sex_mismatch: bool, build_mismatch: bool
) -> str:
    if comparable <= 0:
        return "No comparable overlapping SNPs"
    pct = 100.0 * exact / comparable
    if pct >= 99.5:
        base = "Very high genotype concordance on overlapping SNPs"
    elif pct >= 98.0:
        base = "High genotype concordance on overlapping SNPs"
    elif pct >= 90.0:
        base = "Moderate genotype concordance on overlapping SNPs"
    elif pct >= 70.0:
        base = "Partial genotype concordance on overlapping SNPs"
    else:
        base = "Low genotype concordance on overlapping SNPs"
    notes: list[str] = []
    if sex_mismatch:
        notes.append("inferred sex differs")
    if build_mismatch:
        notes.append("matched by rsID due to different genome builds")
    return f"{base} ({'; '.join(notes)})" if notes else base


def compare_raw_files(
    path1: str | Path,
    path2: str | Path,
    *,
    template_roots: Sequence[str] = (),
    compared_on: str | None = None,
    min_cm: float = DEFAULT_MIN_CM,
    min_snps: int = DEFAULT_MIN_SNPS,
    prevent_hard_breaks: bool = False,
    include_segments: bool = True,
    auto_liftover: bool = False,
    reflib: Path | None = None,
) -> RawCompareSummary:
    """Compare two consumer microarray RAW files and compute concordance statistics."""
    p2 = Path(path2)
    liftover_note: str | None = None
    with template_id_cache(template_roots):
        parsed1 = parse_raw_file(path1, template_roots=template_roots)
        parsed2 = parse_raw_file(p2, template_roots=template_roots)

        b1 = canonical_build(parsed1.build) or build_key(parsed1.build)
        b2 = canonical_build(parsed2.build) or build_key(parsed2.build)
        b1_determined = parsed1.build_source != "assumed default"
        b2_determined = parsed2.build_source != "assumed default"
        if auto_liftover and b1_determined and b2_determined and b1 and b2 and b1 != b2:
            dirs = chain_directories(str(reflib) if reflib else None)
            status = target_status(b2, b1, dirs)
            if status.state == "ready":
                with tempfile.TemporaryDirectory(prefix="wgse_raw_lift_") as tmpdir:
                    lifted_p2 = Path(tmpdir) / f"{p2.stem}_lifted_{b1}.txt"
                    tally = lift_raw_file(
                        p2,
                        lifted_p2,
                        status.steps,
                        target=b1,
                        provenance=provenance_line(b1, __version__),
                        strand_quirks=parsed2.strand_quirks,
                    )
                    parsed2 = parse_raw_file(lifted_p2, template_roots=template_roots)
                    parsed2 = replace(parsed2, filename=p2.name)
                    orig_b2 = b2
                    b2 = b1
                    liftover_note = (
                        f"Lifted {p2.name} from {major_build_name(orig_b2) or orig_b2} to "
                        f"{major_build_name(b1) or b1} ({tally.lifted:,} of {tally.total:,} "
                        "markers kept) for coordinate comparison."
                    )

    build_mismatch = bool(b1 and b2 and b1 != b2)
    match_mode = "rsid" if build_mismatch else "coordinates"

    stats1, index1, unindexed1 = _index_file(parsed1, by_rsid=build_mismatch)
    stats2, index2, unindexed2 = _index_file(parsed2, by_rsid=build_mismatch)

    x_haploid_compare = stats1.x_haploid or stats2.x_haploid
    sex_mismatch = bool(
        stats1.inferred_sex
        and stats2.inferred_sex
        and stats1.inferred_sex != stats2.inferred_sex
    )
    par_reconciled = (stats1.par_probes > 0 or stats2.par_probes > 0) and (
        stats1.par_encoding != stats2.par_encoding
        or stats1.par_encoding in {"lumped_in_x", "mixed"}
        or stats2.par_encoding in {"lumped_in_x", "mixed"}
    )

    per_chrom: dict[str, _ChromAccum] = {}
    markers_by_chrom: dict[str, list[tuple[int, int]]] = {}
    identical_counts: Counter[str] = Counter()
    mismatch_records: list[MismatchRecord] = []

    common_snps = 0
    comparable_snps = 0
    only_in_file1 = unindexed1
    only_in_file2 = unindexed2
    exact_matches = 0
    partial_matches = 0
    mixed_indels = 0
    mismatches = 0
    strand_normalized = 0

    for key, bucket1 in index1.items():
        bucket2 = index2.get(key)
        if bucket2 is None:
            only_in_file1 += len(bucket1) if isinstance(bucket1, list) else 1
            continue
        pairs, rem1, rem2 = _pair_bucket(bucket1, bucket2)
        only_in_file1 += rem1
        only_in_file2 += rem2
        common_snps += len(pairs)

        for m1, m2 in pairs:
            if m1.is_nocall or m2.is_nocall:
                continue
            comparable_snps += 1

            chrom = m1.compare_chrom
            acc = per_chrom.get(chrom)
            if acc is None:
                acc = _ChromAccum()
                per_chrom[chrom] = acc
            acc.compared += 1

            is_haploid = chrom in {"Y", "MT"} or (chrom == "X" and x_haploid_compare)
            category, ident_gt, note, normalized_strand = _compare_calls(
                m1, m2, is_haploid=is_haploid
            )
            if normalized_strand:
                strand_normalized += 1
            if category == "exact":
                exact_matches += 1
                acc.exact += 1
                if ident_gt is not None:
                    identical_counts[ident_gt] += 1
                markers_by_chrom.setdefault(chrom, []).append((m1.pos, IBS_EXACT))
            elif category == "partial":
                partial_matches += 1
                acc.partial += 1
                markers_by_chrom.setdefault(chrom, []).append((m1.pos, IBS_PARTIAL))
            elif category == "mixed_indel":
                mixed_indels += 1
                acc.mixed_indel += 1
                display_rsid = (
                    m1.rsid
                    if m1.rsid.startswith("rs")
                    else (m2.rsid if m2.rsid.startswith("rs") else m1.rsid)
                )
                mismatch_records.append(
                    MismatchRecord(
                        rsid=display_rsid,
                        chrom=chrom,
                        pos=m1.pos,
                        file1_gt=m1.raw_gt,
                        file2_gt=m2.raw_gt,
                        category="mixed_indel",
                        notes=note,
                    )
                )
            else:
                mismatches += 1
                acc.mismatch += 1
                markers_by_chrom.setdefault(chrom, []).append((m1.pos, IBS_MISMATCH))
                display_rsid = (
                    m1.rsid
                    if m1.rsid.startswith("rs")
                    else (m2.rsid if m2.rsid.startswith("rs") else m1.rsid)
                )
                mismatch_records.append(
                    MismatchRecord(
                        rsid=display_rsid,
                        chrom=chrom,
                        pos=m1.pos,
                        file1_gt=m1.raw_gt,
                        file2_gt=m2.raw_gt,
                        category="mismatch",
                        notes=note,
                    )
                )

    for key, bucket2 in index2.items():
        if key not in index1:
            only_in_file2 += len(bucket2) if isinstance(bucket2, list) else 1

    ordered_chroms = sorted(per_chrom, key=_chrom_sort_key)
    chrom_stats: list[ChromCompareStats] = []
    for chrom in ordered_chroms:
        acc = per_chrom[chrom]
        ploidy_mode = (
            "haploid"
            if (chrom in {"Y", "MT"} or (chrom == "X" and x_haploid_compare))
            else "diploid"
        )
        chrom_stats.append(
            ChromCompareStats(
                chrom=chrom,
                compared=acc.compared,
                exact=acc.exact,
                partial=acc.partial,
                mixed_indel=acc.mixed_indel,
                mismatch=acc.mismatch,
                ploidy_mode=ploidy_mode,
            )
        )

    identical_dist = tuple(
        GenotypeCount(genotype=gt, count=cnt)
        for gt, cnt in sorted(
            identical_counts.items(), key=lambda item: (-item[1], item[0])
        )
    )
    mismatch_records.sort(
        key=lambda rec: (_chrom_sort_key(rec.chrom), rec.pos, rec.rsid)
    )

    cov1 = (100.0 * common_snps / stats1.total_snps) if stats1.total_snps > 0 else 0.0
    cov2 = (100.0 * common_snps / stats2.total_snps) if stats2.total_snps > 0 else 0.0
    stamp = compared_on or datetime.now().strftime("%Y-%m-%d %H:%M")

    seg_summary = (
        detect_marker_segments(
            markers_by_chrom,
            build=stats1.build or stats2.build,
            reflib=reflib,
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
        )
        if include_segments
        else None
    )

    return RawCompareSummary(
        compared_on=stamp,
        file1=stats1,
        file2=stats2,
        match_mode=match_mode,
        build_mismatch=build_mismatch,
        sex_mismatch=sex_mismatch,
        par_reconciled=par_reconciled,
        strand_normalized=strand_normalized,
        verdict=_verdict_text(
            comparable_snps,
            exact_matches,
            sex_mismatch=sex_mismatch,
            build_mismatch=build_mismatch,
        ),
        common_snps=common_snps,
        comparable_snps=comparable_snps,
        only_in_file1=only_in_file1,
        only_in_file2=only_in_file2,
        coverage_file1_pct=cov1,
        coverage_file2_pct=cov2,
        exact_matches=exact_matches,
        partial_matches=partial_matches,
        mixed_indels=mixed_indels,
        mismatches=mismatches,
        chromosomes=tuple(chrom_stats),
        identical_distribution=identical_dist,
        mismatch_records=tuple(mismatch_records),
        segment_match=seg_summary,
        liftover_note=liftover_note,
    )
