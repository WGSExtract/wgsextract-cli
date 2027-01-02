"""Pairwise genotype comparison for consensus FASTA (``.cfa`` / ``.bfa``) and microarray RAW files.

Supports all three input combinations:
1. **cFASTA vs cFASTA** — vectorized 8-bit ``.bfa`` comparison (SNVs, deletions,
   and insertion contigs) with GEDMatch-style shared segment matching (>= 1 cM).
2. **cFASTA vs Microarray RAW** (either order) — converts the cFASTA to the same
   microarray form as the RAW file and runs a microarray-to-microarray comparison.
3. **Microarray RAW vs Microarray RAW** — delegates directly to
   :func:`compare_raw_files`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.builds import canonical_build, major_build_name
from wgsextract_cli.core.microarray.raw_compare import (
    RawCompareSummary,
    compare_raw_files,
)
from wgsextract_cli.core.microarray.raw_parse import build_key
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import InsertionContig, parse_region_spec
from .bfa import (
    BFA_FLAG_IEL,
    BFA_FLAG_INSERTION,
    IBS_BOTH_UNREAD,
    IBS_EXACT,
    IBS_MISMATCH,
    IBS_ONLY_FILE1,
    IBS_ONLY_FILE2,
    IBS_PARTIAL,
    _bfa_allele_pair,
    bfa_ibs_lut,
    decode_bfa_to_char,
)
from .cfasta_compare_microarray import (
    _microarray_alleles as _microarray_alleles,
)
from .cfasta_compare_microarray import (
    compare_cfasta_as_microarray as _compare_cfasta_as_microarray,
)
from .cfasta_compare_models import (
    CfastaCompareSummary as CfastaCompareSummary,
)
from .cfasta_compare_models import (
    CompareContigStats as CompareContigStats,
)
from .cfasta_compare_models import (
    CompareFileSummary as CompareFileSummary,
)
from .cfasta_compare_models import (
    CompareMismatch as CompareMismatch,
)
from .cfasta_compare_models import (
    _ContigAcc,
    _sum_contigs,
)
from .consensus_codes import (
    decode_consensus_base,
    decode_insertion_seq,
)
from .reader import ConsensusFastaReader, FaiEntry, is_cfasta_file
from .segment_match import (
    DEFAULT_MAX_GAP_BP,
    DEFAULT_MIN_CM,
    DEFAULT_MIN_SNPS,
    PREVENT_HARD_BREAKS_MAX_GAP_BP,
    ContigSegmentTracker,
    GeneticMapConverter,
    SegmentMatchSummary,
    SharedSegment,
)

if TYPE_CHECKING:
    import numpy as np

# 1,000,000 bp (exact multiple of 10,000 bp segment window) for L3-cache-friendly vectorized scans
_CHUNK_SIZE = 1_000_000
_DEFAULT_MAX_MISMATCHES = 100_000


def _normalize_allele_pair(pair: tuple[str, str]) -> tuple[str, str]:
    a1 = pair[0].upper().replace("U", "T")
    a2 = pair[1].upper().replace("U", "T")
    return (a1, a2) if a1 <= a2 else (a2, a1)


def _insertion_key(ins: InsertionContig | None, *, anchored: bool = False) -> str:
    if ins is None:
        return ""
    if anchored and ins.anchor_alleles is not None:
        return "/".join(_normalize_allele_pair(ins.anchor_alleles))
    if ins.alleles is not None:
        return "/".join(_normalize_allele_pair(ins.alleles))
    if ins.anchor_alleles is not None:
        return "/".join(
            _normalize_allele_pair(
                (ins.anchor_alleles[0][1:], ins.anchor_alleles[1][1:])
            )
        )
    return "/".join(_normalize_allele_pair(decode_insertion_seq(ins.seq)))


def _compare_binary_chunk(
    acc: _ContigAcc,
    tracker: ContigSegmentTracker,
    chrom: str,
    b1: np.ndarray,
    b2: np.ndarray,
    start1: int,
    ins1_get: Callable[[int], InsertionContig | None],
    ins2_get: Callable[[int], InsertionContig | None],
    records: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    """Vectorized 8-bit ``.bfa`` chunk comparison using ``BFA_IBS_LUT``."""
    import numpy as np

    n = len(b1)
    if n == 0:
        return

    lut = bfa_ibs_lut()
    ibs_cls = lut[b1, b2]

    # Tally all 6 IBS categories in one C-speed bincount
    counts = np.bincount(ibs_cls, minlength=6)
    n_unread = int(counts[IBS_BOTH_UNREAD])
    n_only1 = int(counts[IBS_ONLY_FILE1])
    n_only2 = int(counts[IBS_ONLY_FILE2])
    n_exact = int(counts[IBS_EXACT])
    n_partial = int(counts[IBS_PARTIAL])
    n_mismatch = int(counts[IBS_MISMATCH])

    acc.sites_evaluated += n
    acc.both_unread += n_unread
    acc.only_file1_called += n_only1
    acc.only_file2_called += n_only2
    acc.both_called += n_exact + n_partial + n_mismatch
    acc.exact_matches += n_exact
    acc.partial_matches += n_partial
    acc.mismatches += n_mismatch

    # Feed GEDMatch-style segment tracker directly from the vectorized IBS array
    tracker.add_chunk(start1, ibs_cls)

    # Record discordant SNV/deletion positions up to max_mismatches
    if (n_partial or n_mismatch) and len(records) < max_mismatches:
        diff_idx = np.flatnonzero((ibs_cls == IBS_PARTIAL) | (ibs_cls == IBS_MISMATCH))
        remaining = max_mismatches - len(records)
        if len(diff_idx) > remaining:
            truncated_flag[0] = True
            diff_idx = diff_idx[:remaining]
        for idx_val in diff_idx:
            i = int(idx_val)
            pos1 = start1 + i
            c1 = decode_bfa_to_char(int(b1[i]))
            c2 = decode_bfa_to_char(int(b2[i]))
            p1 = (
                _bfa_allele_pair(int(b1[i]))
                if int(b1[i]) & BFA_FLAG_IEL
                else decode_consensus_base(c1)
            )
            p2 = (
                _bfa_allele_pair(int(b2[i]))
                if int(b2[i]) & BFA_FLAG_IEL
                else decode_consensus_base(c2)
            )
            assert p1 is not None and p2 is not None
            cat = "partial_match" if ibs_cls[i] == IBS_PARTIAL else "mismatch"
            records.append(
                CompareMismatch(
                    chrom=chrom,
                    pos=pos1,
                    rsid=".",
                    kind="snv_or_del",
                    file1_call=f"{c1} ({p1[0]}/{p1[1]})",
                    file2_call=f"{c2} ({p2[0]}/{p2[1]})",
                    category=cat,
                )
            )
    elif (n_partial or n_mismatch) and len(records) >= max_mismatches:
        truncated_flag[0] = True

    # Check insertion anchor flags (bit 7 = 0x80) only on sites where both are called
    ins_mask = ((b1 | b2) & BFA_FLAG_INSERTION) != 0
    if np.any(ins_mask):
        both_called_mask = ibs_cls >= IBS_EXACT
        ins_idx = np.flatnonzero(ins_mask & both_called_mask)
        for idx_val in ins_idx:
            i = int(idx_val)
            pos1 = start1 + i
            h1 = bool(int(b1[i]) & BFA_FLAG_INSERTION)
            h2 = bool(int(b2[i]) & BFA_FLAG_INSERTION)
            i1 = ins1_get(pos1) if h1 else None
            i2 = ins2_get(pos1) if h2 else None
            if i1 is None and i2 is None:
                continue
            both_anchored = (
                i1 is not None
                and i2 is not None
                and i1.anchor_alleles is not None
                and i2.anchor_alleles is not None
            )
            k1 = _insertion_key(i1, anchored=both_anchored) if h1 else ""
            k2 = _insertion_key(i2, anchored=both_anchored) if h2 else ""
            if h1 and h2 and i1 is not None and i2 is not None and k1 == k2:
                acc.insertion_matches += 1
            else:
                acc.insertion_mismatches += 1
                cat_ins = (
                    "insertion_mismatch"
                    if (h1 and h2 and i1 is not None and i2 is not None)
                    else ("only_file1_ins" if i1 is not None else "only_file2_ins")
                )
                if len(records) < max_mismatches:
                    c1 = decode_bfa_to_char(int(b1[i]))
                    c2 = decode_bfa_to_char(int(b2[i]))
                    records.append(
                        CompareMismatch(
                            chrom=chrom,
                            pos=pos1,
                            rsid=".",
                            kind="insertion",
                            file1_call=f"{c1}+{k1 or '?'}" if i1 is not None else c1,
                            file2_call=f"{c2}+{k2 or '?'}" if i2 is not None else c2,
                            category=cat_ins,
                        )
                    )
                else:
                    truncated_flag[0] = True


def _compare_contig_chunks(
    acc: _ContigAcc,
    tracker: ContigSegmentTracker,
    chrom: str,
    fetch1: Callable[[int, int], np.ndarray],
    fetch2: Callable[[int, int], np.ndarray],
    ins1_get: Callable[[int], InsertionContig | None],
    ins2_get: Callable[[int], InsertionContig | None],
    start1: int,
    end1: int,
    mismatches: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    pos = start1
    while pos <= end1:
        chunk_end = min(pos + _CHUNK_SIZE - 1, end1)
        b1 = fetch1(pos, chunk_end)
        b2 = fetch2(pos, chunk_end)
        _compare_binary_chunk(
            acc,
            tracker,
            chrom,
            b1,
            b2,
            pos,
            ins1_get,
            ins2_get,
            mismatches,
            max_mismatches,
            truncated_flag,
        )
        pos = chunk_end + 1


def _indexed_ins_getter(
    reader: ConsensusFastaReader, chrom: str
) -> Callable[[int], InsertionContig | None]:
    positions = {pos1 for (ins_c, pos1) in reader.insertion_index if ins_c == chrom}
    if not positions:
        return lambda _pos1: None

    def _get(pos1: int) -> InsertionContig | None:
        if pos1 not in positions:
            return None
        return reader.fetch_insertion(chrom, pos1)

    return _get


def _bounds_for_region(
    len1: int,
    len2: int,
    contig_label: str,
    region: str | None,
    req_start1: int,
    req_end1: int | None,
    warnings: list[str],
) -> tuple[int, int]:
    if len1 != len2:
        warnings.append(
            f"Contig '{contig_label}' length differs ({len1:,} vs {len2:,} bp); "
            f"comparing overlapping prefix {min(len1, len2):,} bp."
        )
    max_len = min(len1, len2)
    if region is None:
        return 1, max_len
    hi = max_len if req_end1 is None else min(req_end1, max_len)
    if req_start1 < 1 or req_start1 > hi:
        raise WGSExtractError(f"Invalid region bounds '{region}'.")
    return req_start1, hi


def _compare_indexed_slice(
    reader: ConsensusFastaReader, entry: FaiEntry
) -> Callable[[int, int], np.ndarray]:
    def _slice(start1: int, end1: int) -> np.ndarray:
        return reader.fetch_binary_slice(entry, start1 - 1, end1)

    return _slice


def _compare_mem_slice(arr: np.ndarray) -> Callable[[int, int], np.ndarray]:
    def _slice(start1: int, end1: int) -> np.ndarray:
        return arr[start1 - 1 : end1]

    return _slice


def compare_cfasta_pair(
    path1: Path,
    path2: Path,
    *,
    region: str | None = None,
    max_mismatches: int = _DEFAULT_MAX_MISMATCHES,
    min_cm: float = DEFAULT_MIN_CM,
    min_snps: int = DEFAULT_MIN_SNPS,
    prevent_hard_breaks: bool = False,
    include_segments: bool = True,
    reflib: Path | None = None,
) -> CfastaCompareSummary:
    """Compare two cFASTA (``.cfa`` / ``.bfa``) files with vectorized IBS and segment matching."""
    warnings: list[str] = []
    mismatches: list[CompareMismatch] = []
    truncated_flag = [False]
    contig_accs: list[_ContigAcc] = []
    contig_lengths: dict[str, int] = {}
    uncalled_regions: dict[str, tuple[tuple[int, int], ...]] = {}
    all_segments: list[SharedSegment] = []

    with ConsensusFastaReader(path1) as r1, ConsensusFastaReader(path2) as r2:
        info1 = CompareFileSummary(
            filename=path1.name,
            kind="cfasta",
            sample=r1.sample,
            build=r1.build,
            reference_code=r1.reference_code,
        )
        info2 = CompareFileSummary(
            filename=path2.name,
            kind="cfasta",
            sample=r2.sample,
            build=r2.build,
            reference_code=r2.reference_code,
        )
        b1 = canonical_build(r1.build) or build_key(r1.build)
        b2 = canonical_build(r2.build) or build_key(r2.build)
        build_mismatch = bool(b1 and b2 and b1 != b2)
        if build_mismatch:
            d1 = major_build_name(r1.build) or r1.build or b1
            d2 = major_build_name(r2.build) or r2.build or b2
            raise WGSExtractError(
                f"Cannot coordinate-compare two consensus FASTA files on different "
                f"major builds ({d1} vs {d2}). Both cFASTA files must use "
                "the same major build."
            )

        converter = GeneticMapConverter(
            build=r1.build or r2.build,
            reflib=reflib,
        )

        reg_raw_c = ""
        reg_start1 = 1
        reg_end1: int | None = None
        if region:
            known = set(r1.main_contigs) or set(r2.main_contigs)
            reg_raw_c, reg_start1, reg_end1 = parse_region_spec(
                region, known_contigs=known
            )

        def _run_contig(
            label: str,
            full_len: int,
            fetch1: Callable[[int, int], np.ndarray],
            fetch2: Callable[[int, int], np.ndarray],
            ins1_get: Callable[[int], InsertionContig | None],
            ins2_get: Callable[[int], InsertionContig | None],
            s1_p: int,
            e1_p: int,
        ) -> None:
            acc = _ContigAcc(label)
            contig_lengths[label] = full_len
            max_gap = (
                PREVENT_HARD_BREAKS_MAX_GAP_BP
                if prevent_hard_breaks
                else DEFAULT_MAX_GAP_BP
            )
            tracker = ContigSegmentTracker(label, full_len, max_gap_bp=max_gap)
            _compare_contig_chunks(
                acc,
                tracker,
                label,
                fetch1,
                fetch2,
                ins1_get,
                ins2_get,
                s1_p,
                e1_p,
                mismatches,
                max_mismatches,
                truncated_flag,
            )
            contig_accs.append(acc)
            all_segments.extend(
                tracker.finalize_segments(converter, min_cm=min_cm, min_snps=min_snps)
            )
            gaps = tracker.uncalled_intervals()
            if gaps:
                uncalled_regions[label] = gaps

        if r1.indexed and r2.indexed:
            pairs: list[tuple[str, str, int, int, int]] = []
            if region:
                c1 = r1.resolve_contig(reg_raw_c)
                c2 = r2.resolve_contig(reg_raw_c)
                if c1 is None or c2 is None:
                    raise WGSExtractError(
                        f"Region contig '{reg_raw_c}' is not present in both cFASTA files."
                    )
                l1 = r1.main_contigs[c1].length
                l2 = r2.main_contigs[c2].length
                s1_p, e1_p = _bounds_for_region(
                    l1, l2, c1, region, reg_start1, reg_end1, warnings
                )
                pairs.append((c1, c2, min(l1, l2), s1_p, e1_p))
            else:
                for c1, ent1 in r1.main_contigs.items():
                    c2 = r2.resolve_contig(c1)
                    if c2 is None:
                        continue
                    l2 = r2.main_contigs[c2].length
                    s1_p, e1_p = _bounds_for_region(
                        ent1.length, l2, c1, None, 1, None, warnings
                    )
                    pairs.append((c1, c2, min(ent1.length, l2), s1_p, e1_p))

            for c1, c2, full_len, s1_p, e1_p in pairs:
                _run_contig(
                    c1,
                    full_len,
                    _compare_indexed_slice(r1, r1.main_contigs[c1]),
                    _compare_indexed_slice(r2, r2.main_contigs[c2]),
                    _indexed_ins_getter(r1, c1),
                    _indexed_ins_getter(r2, c2),
                    s1_p,
                    e1_p,
                )
        elif r1.indexed or r2.indexed:
            idx_r, stream_r = (r1, r2) if r1.indexed else (r2, r1)
            r1_is_idx = r1.indexed
            target_idx_c = idx_r.resolve_contig(reg_raw_c) if region else None
            if region and target_idx_c is None:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in '{Path(idx_r.path).name}'."
                )
            matched_region = False
            for hdr_s, arr_s, ins_s in stream_r.iter_binary_contigs():
                idx_c = idx_r.resolve_contig(hdr_s.name)
                if idx_c is None:
                    continue
                if region and idx_c != target_idx_c:
                    continue
                matched_region = True
                ent_i = idx_r.main_contigs[idx_c]
                label = idx_c if r1_is_idx else hdr_s.name
                len1, len2 = (
                    (ent_i.length, len(arr_s))
                    if r1_is_idx
                    else (len(arr_s), ent_i.length)
                )
                s1_p, e1_p = _bounds_for_region(
                    len1, len2, label, region, reg_start1, reg_end1, warnings
                )
                idx_slice = _compare_indexed_slice(idx_r, ent_i)
                mem_slice = _compare_mem_slice(arr_s)
                idx_ins = _indexed_ins_getter(idx_r, idx_c)
                _run_contig(
                    label,
                    min(len1, len2),
                    idx_slice if r1_is_idx else mem_slice,
                    mem_slice if r1_is_idx else idx_slice,
                    idx_ins if r1_is_idx else ins_s.get,
                    ins_s.get if r1_is_idx else idx_ins,
                    s1_p,
                    e1_p,
                )
                if region:
                    break
            if region and not matched_region:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in both cFASTA files."
                )
        else:
            iter2 = r2.iter_binary_contigs()
            pending2: dict[str, tuple[np.ndarray, dict[int, InsertionContig]]] = {}
            exhausted2 = False
            matched_region = False
            for hdr1, arr1, ins1 in r1.iter_binary_contigs():
                if region and match_chromosome_name(reg_raw_c, [hdr1.name]) is None:
                    continue
                match2 = match_chromosome_name(hdr1.name, pending2)
                if match2 is not None:
                    arr2, ins2 = pending2.pop(match2)
                else:
                    found = False
                    arr2_found: np.ndarray | None = None
                    ins2 = {}
                    while not exhausted2:
                        try:
                            hdr2, cand_arr2, cand_ins2 = next(iter2)
                        except StopIteration:
                            exhausted2 = True
                            break
                        if match_chromosome_name(hdr1.name, [hdr2.name]) is not None:
                            arr2_found, ins2 = cand_arr2, cand_ins2
                            found = True
                            break
                        pending2[hdr2.name] = (cand_arr2, cand_ins2)
                    if not found or arr2_found is None:
                        continue
                    arr2 = arr2_found
                matched_region = True
                s1_p, e1_p = _bounds_for_region(
                    len(arr1),
                    len(arr2),
                    hdr1.name,
                    region,
                    reg_start1,
                    reg_end1,
                    warnings,
                )
                _run_contig(
                    hdr1.name,
                    min(len(arr1), len(arr2)),
                    _compare_mem_slice(arr1),
                    _compare_mem_slice(arr2),
                    ins1.get,
                    ins2.get,
                    s1_p,
                    e1_p,
                )
                if region:
                    break
            if region and not matched_region:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in both cFASTA files."
                )

    frozen = tuple(acc.freeze() for acc in contig_accs)
    totals = _sum_contigs(frozen)
    seg_summary = (
        SegmentMatchSummary(
            min_cm=min_cm,
            genetic_map_source=converter.source_label,
            segments=tuple(all_segments),
            contig_lengths=contig_lengths,
            min_snps=min_snps,
            uncalled_regions=uncalled_regions or None,
            build=major_build_name(r1.build or r2.build),
            prevent_hard_breaks=prevent_hard_breaks,
            is_dense=True,
        )
        if include_segments
        else None
    )
    return CfastaCompareSummary(
        mode="cfasta_vs_cfasta",
        file1=info1,
        file2=info2,
        region=region,
        build_mismatch=build_mismatch,
        warnings=tuple(warnings),
        totals=totals,
        contigs=frozen,
        mismatches=tuple(mismatches),
        mismatches_truncated=truncated_flag[0],
        segment_match=seg_summary,
    )


def compare_cfasta_files(
    path1: str | Path,
    path2: str | Path,
    *,
    region: str | None = None,
    max_mismatches: int = _DEFAULT_MAX_MISMATCHES,
    min_cm: float = DEFAULT_MIN_CM,
    min_snps: int = DEFAULT_MIN_SNPS,
    prevent_hard_breaks: bool = False,
    include_segments: bool = True,
    reflib: Path | None = None,
    template_roots: list[str] | None = None,
) -> CfastaCompareSummary | RawCompareSummary:
    """Compare any two files: cFASTA vs cFASTA, cFASTA vs RAW, or RAW vs RAW."""
    p1 = Path(path1)
    p2 = Path(path2)
    c1 = is_cfasta_file(p1)
    c2 = is_cfasta_file(p2)
    if c1 and c2:
        return compare_cfasta_pair(
            p1,
            p2,
            region=region,
            max_mismatches=max_mismatches,
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
            include_segments=include_segments,
            reflib=reflib,
        )
    if not c1 and not c2:
        summary = compare_raw_files(
            p1,
            p2,
            template_roots=template_roots or [],
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
            include_segments=include_segments,
            auto_liftover=True,
            reflib=reflib,
        )
    elif c1:
        summary = _compare_cfasta_as_microarray(
            p1,
            p2,
            cfasta_is_first=True,
            region=region,
            template_roots=template_roots,
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
            include_segments=include_segments,
            reflib=reflib,
        )
    else:
        summary = _compare_cfasta_as_microarray(
            p2,
            p1,
            cfasta_is_first=False,
            region=region,
            template_roots=template_roots,
            min_cm=min_cm,
            min_snps=min_snps,
            prevent_hard_breaks=prevent_hard_breaks,
            include_segments=include_segments,
            reflib=reflib,
        )
    return replace(summary, mismatch_records=summary.mismatch_records[:max_mismatches])
