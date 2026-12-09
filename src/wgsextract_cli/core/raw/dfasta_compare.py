"""Pairwise genotype comparison for diploid consensus FASTA (``.dfna``) files.

Supports:
1. ``dfasta_vs_dfasta`` — coordinate-aligned comparison of two ``.dfna``/``.dfna.gz``
   files (SNVs, deletions, and insertion contigs) with fast equal-chunk skipping.
2. ``dfasta_vs_microarray`` — direct comparison of a ``.dfna``/``.dfna.gz`` file
   against any consumer microarray RAW export (23andMe, AncestryDNA, FTDNA,
   MyHeritage, LivingDNA, CombinedKit) in either argument order.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from wgsextract_cli.core.microarray.raw_parse import build_key
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import InsertionContig, parse_region_spec
from .dfasta_compare_microarray import (
    _microarray_alleles as _microarray_alleles,
)
from .dfasta_compare_microarray import (
    compare_dfasta_and_microarray as _compare_dfasta_and_microarray,
)
from .dfasta_compare_models import (
    CompareContigStats as CompareContigStats,
)
from .dfasta_compare_models import (
    CompareFileSummary as CompareFileSummary,
)
from .dfasta_compare_models import (
    CompareMismatch as CompareMismatch,
)
from .dfasta_compare_models import (
    DfastaCompareSummary as DfastaCompareSummary,
)
from .dfasta_compare_models import (
    _classify_pair,
    _ContigAcc,
    _sum_contigs,
)
from .diploid_codes import (
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
    decode_insertion_seq,
)
from .reader import DiploidFastaReader, FaiEntry, is_dfasta_file

_CHUNK_SIZE = 65_536
_SUBCHUNK_SIZE = 256
_DEFAULT_MAX_MISMATCHES = 100_000
_LOWER_INS_RE = re.compile(r"[acgtryswkmbdhv]")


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


def _compare_equal_chunk(
    acc: _ContigAcc,
    chrom: str,
    chunk: str,
    start1: int,
    ins1_get: Callable[[int], InsertionContig | None],
    ins2_get: Callable[[int], InsertionContig | None],
    records: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    """Fast path when two chunks are byte-identical."""
    n_cnt = chunk.count("N") + chunk.count("n")
    acc.sites_evaluated += len(chunk)
    acc.both_unread += n_cnt
    acc.both_called += len(chunk) - n_cnt
    acc.exact_matches += len(chunk) - n_cnt
    if _LOWER_INS_RE.search(chunk):
        for match in _LOWER_INS_RE.finditer(chunk):
            pos1 = start1 + match.start()
            i1 = ins1_get(pos1)
            i2 = ins2_get(pos1)
            if i1 is None and i2 is None:
                continue
            both_anchored = (
                i1 is not None
                and i2 is not None
                and i1.anchor_alleles is not None
                and i2.anchor_alleles is not None
            )
            k1 = _insertion_key(i1, anchored=both_anchored)
            k2 = _insertion_key(i2, anchored=both_anchored)
            if i1 is not None and i2 is not None and k1 == k2:
                acc.insertion_matches += 1
            else:
                acc.insertion_mismatches += 1
                ch = match.group(0)
                if len(records) < max_mismatches:
                    records.append(
                        CompareMismatch(
                            chrom=chrom,
                            pos=pos1,
                            rsid=".",
                            kind="insertion",
                            file1_call=f"{ch}+{k1 or '?'}" if i1 is not None else ch,
                            file2_call=f"{ch}+{k2 or '?'}" if i2 is not None else ch,
                            category="insertion_mismatch"
                            if (i1 is not None and i2 is not None)
                            else (
                                "only_file1_ins" if i1 is not None else "only_file2_ins"
                            ),
                        )
                    )
                else:
                    truncated_flag[0] = True


def _compare_diff_chunk(
    acc: _ContigAcc,
    chrom: str,
    seq1: str,
    seq2: str,
    start1: int,
    ins1_get: Callable[[int], InsertionContig | None],
    ins2_get: Callable[[int], InsertionContig | None],
    records: list[CompareMismatch],
    max_mismatches: int,
    truncated_flag: list[bool],
) -> None:
    """Compare two equal-length chunks that differ at >=1 position."""
    length = len(seq1)
    for offset in range(0, length, _SUBCHUNK_SIZE):
        s1 = seq1[offset : offset + _SUBCHUNK_SIZE]
        s2 = seq2[offset : offset + _SUBCHUNK_SIZE]
        if s1 == s2:
            _compare_equal_chunk(
                acc,
                chrom,
                s1,
                start1 + offset,
                ins1_get,
                ins2_get,
                records,
                max_mismatches,
                truncated_flag,
            )
            continue
        for i, (c1, c2) in enumerate(zip(s1, s2, strict=True)):
            pos1 = start1 + offset + i
            acc.sites_evaluated += 1
            u1 = c1.upper()
            u2 = c2.upper()
            un1 = u1 == "N"
            un2 = u2 == "N"
            if un1 and un2:
                acc.both_unread += 1
                continue
            if un1:
                acc.only_file2_called += 1
                continue
            if un2:
                acc.only_file1_called += 1
                continue

            acc.both_called += 1
            if u1 == u2:
                acc.exact_matches += 1
            else:
                p1 = decode_diploid_base(u1)
                p2 = decode_diploid_base(u2)
                cat = _classify_pair(p1, p2)
                if cat == "exact_match":
                    acc.exact_matches += 1
                else:
                    if cat == "partial_match":
                        acc.partial_matches += 1
                    else:
                        acc.mismatches += 1
                    if len(records) < max_mismatches:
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
                    else:
                        truncated_flag[0] = True

            h1 = c1 in INSERTION_FLAG_LOWER
            h2 = c2 in INSERTION_FLAG_LOWER
            if h1 or h2:
                i1 = ins1_get(pos1) if h1 else None
                i2 = ins2_get(pos1) if h2 else None
                if h1 and h2 and i1 is None and i2 is None:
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
                        if (h1 and h2)
                        else ("only_file1_ins" if h1 else "only_file2_ins")
                    )
                    if len(records) < max_mismatches:
                        records.append(
                            CompareMismatch(
                                chrom=chrom,
                                pos=pos1,
                                rsid=".",
                                kind="insertion",
                                file1_call=f"{c1}+{k1 or '?'}" if h1 else c1,
                                file2_call=f"{c2}+{k2 or '?'}" if h2 else c2,
                                category=cat_ins,
                            )
                        )
                    else:
                        truncated_flag[0] = True


def _compare_contig_chunks(
    acc: _ContigAcc,
    chrom: str,
    fetch1: Callable[[int, int], str],
    fetch2: Callable[[int, int], str],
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
        s1 = fetch1(pos, chunk_end)
        s2 = fetch2(pos, chunk_end)
        if s1 == s2:
            _compare_equal_chunk(
                acc,
                chrom,
                s1,
                pos,
                ins1_get,
                ins2_get,
                mismatches,
                max_mismatches,
                truncated_flag,
            )
        else:
            _compare_diff_chunk(
                acc,
                chrom,
                s1,
                s2,
                pos,
                ins1_get,
                ins2_get,
                mismatches,
                max_mismatches,
                truncated_flag,
            )
        pos = chunk_end + 1


def _indexed_ins_getter(
    reader: DiploidFastaReader, chrom: str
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
    reader: DiploidFastaReader, entry: FaiEntry
) -> Callable[[int, int], str]:
    def _slice(start1: int, end1: int) -> str:
        return reader.fetch_raw_slice(entry, start1 - 1, end1)

    return _slice


def _compare_mem_slice(seq: str) -> Callable[[int, int], str]:
    def _slice(start1: int, end1: int) -> str:
        return seq[start1 - 1 : end1]

    return _slice


def _compare_dfasta_pair(
    path1: Path,
    path2: Path,
    *,
    region: str | None,
    max_mismatches: int,
) -> DfastaCompareSummary:
    warnings: list[str] = []
    mismatches: list[CompareMismatch] = []
    truncated_flag = [False]
    contig_accs: list[_ContigAcc] = []

    with DiploidFastaReader(path1) as r1, DiploidFastaReader(path2) as r2:
        info1 = CompareFileSummary(
            filename=path1.name,
            kind="dfasta",
            sample=r1.sample,
            build=r1.build,
            reference_code=r1.reference_code,
        )
        info2 = CompareFileSummary(
            filename=path2.name,
            kind="dfasta",
            sample=r2.sample,
            build=r2.build,
            reference_code=r2.reference_code,
        )
        b1 = build_key(r1.build)
        b2 = build_key(r2.build)
        build_mismatch = bool(b1 and b2 and b1 != b2)
        if build_mismatch:
            warnings.append(
                f"Reference builds differ ({r1.build} vs {r2.build}); coordinates may not align."
            )

        reg_raw_c = ""
        reg_start1 = 1
        reg_end1: int | None = None
        if region:
            known = set(r1.main_contigs) or set(r2.main_contigs)
            reg_raw_c, reg_start1, reg_end1 = parse_region_spec(
                region, known_contigs=known
            )

        if r1.indexed and r2.indexed:
            pairs: list[tuple[str, str, int, int]] = []
            if region:
                c1 = r1.resolve_contig(reg_raw_c)
                c2 = r2.resolve_contig(reg_raw_c)
                if c1 is None or c2 is None:
                    raise WGSExtractError(
                        f"Region contig '{reg_raw_c}' is not present in both dFASTA files."
                    )
                s1_p, e1_p = _bounds_for_region(
                    r1.main_contigs[c1].length,
                    r2.main_contigs[c2].length,
                    c1,
                    region,
                    reg_start1,
                    reg_end1,
                    warnings,
                )
                pairs.append((c1, c2, s1_p, e1_p))
            else:
                for c1, ent1 in r1.main_contigs.items():
                    c2 = r2.resolve_contig(c1)
                    if c2 is None:
                        continue
                    s1_p, e1_p = _bounds_for_region(
                        ent1.length,
                        r2.main_contigs[c2].length,
                        c1,
                        None,
                        1,
                        None,
                        warnings,
                    )
                    pairs.append((c1, c2, s1_p, e1_p))

            for c1, c2, s1_p, e1_p in pairs:
                acc = _ContigAcc(c1)
                _compare_contig_chunks(
                    acc,
                    c1,
                    _compare_indexed_slice(r1, r1.main_contigs[c1]),
                    _compare_indexed_slice(r2, r2.main_contigs[c2]),
                    _indexed_ins_getter(r1, c1),
                    _indexed_ins_getter(r2, c2),
                    s1_p,
                    e1_p,
                    mismatches,
                    max_mismatches,
                    truncated_flag,
                )
                contig_accs.append(acc)
        elif r1.indexed or r2.indexed:
            idx_r, stream_r = (r1, r2) if r1.indexed else (r2, r1)
            r1_is_idx = r1.indexed
            target_idx_c = idx_r.resolve_contig(reg_raw_c) if region else None
            if region and target_idx_c is None:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in '{Path(idx_r.path).name}'."
                )
            matched_region = False
            for hdr_s, seq_s, ins_s in stream_r.iter_contigs():
                idx_c = idx_r.resolve_contig(hdr_s.name)
                if idx_c is None:
                    continue
                if region and idx_c != target_idx_c:
                    continue
                matched_region = True
                ent_i = idx_r.main_contigs[idx_c]
                label = idx_c if r1_is_idx else hdr_s.name
                len1, len2 = (
                    (ent_i.length, len(seq_s))
                    if r1_is_idx
                    else (len(seq_s), ent_i.length)
                )
                s1_p, e1_p = _bounds_for_region(
                    len1, len2, label, region, reg_start1, reg_end1, warnings
                )
                acc = _ContigAcc(label)
                idx_slice = _compare_indexed_slice(idx_r, ent_i)
                mem_slice = _compare_mem_slice(seq_s)
                idx_ins = _indexed_ins_getter(idx_r, idx_c)
                _compare_contig_chunks(
                    acc,
                    label,
                    idx_slice if r1_is_idx else mem_slice,
                    mem_slice if r1_is_idx else idx_slice,
                    idx_ins if r1_is_idx else ins_s.get,
                    ins_s.get if r1_is_idx else idx_ins,
                    s1_p,
                    e1_p,
                    mismatches,
                    max_mismatches,
                    truncated_flag,
                )
                contig_accs.append(acc)
                if region:
                    break
            if region and not matched_region:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in both dFASTA files."
                )
        else:
            # Lockstep streaming over two unindexed dFASTA files: only buffers contigs
            # encountered out of order until consumed.
            iter2 = r2.iter_contigs()
            pending2: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
            exhausted2 = False
            matched_region = False
            for hdr1, seq1, ins1 in r1.iter_contigs():
                if region and match_chromosome_name(reg_raw_c, [hdr1.name]) is None:
                    continue
                match2 = match_chromosome_name(hdr1.name, pending2)
                if match2 is not None:
                    seq2, ins2 = pending2.pop(match2)
                else:
                    seq2 = ""
                    ins2 = {}
                    found = False
                    while not exhausted2:
                        try:
                            hdr2, candidate_seq2, candidate_ins2 = next(iter2)
                        except StopIteration:
                            exhausted2 = True
                            break
                        if match_chromosome_name(hdr1.name, [hdr2.name]) is not None:
                            seq2, ins2 = candidate_seq2, candidate_ins2
                            found = True
                            break
                        pending2[hdr2.name] = (candidate_seq2, candidate_ins2)
                    if not found:
                        continue
                matched_region = True
                s1_p, e1_p = _bounds_for_region(
                    len(seq1),
                    len(seq2),
                    hdr1.name,
                    region,
                    reg_start1,
                    reg_end1,
                    warnings,
                )
                acc = _ContigAcc(hdr1.name)
                _compare_contig_chunks(
                    acc,
                    hdr1.name,
                    _compare_mem_slice(seq1),
                    _compare_mem_slice(seq2),
                    ins1.get,
                    ins2.get,
                    s1_p,
                    e1_p,
                    mismatches,
                    max_mismatches,
                    truncated_flag,
                )
                contig_accs.append(acc)
                if region:
                    break
            if region and not matched_region:
                raise WGSExtractError(
                    f"Region contig '{reg_raw_c}' is not present in both dFASTA files."
                )

    frozen = tuple(acc.freeze() for acc in contig_accs)
    totals = _sum_contigs(frozen)
    return DfastaCompareSummary(
        mode="dfasta_vs_dfasta",
        file1=info1,
        file2=info2,
        region=region,
        build_mismatch=build_mismatch,
        warnings=tuple(warnings),
        totals=totals,
        contigs=frozen,
        mismatches=tuple(mismatches),
        mismatches_truncated=truncated_flag[0],
    )


def compare_dfasta_files(
    path1: str | Path,
    path2: str | Path,
    *,
    region: str | None = None,
    max_mismatches: int = _DEFAULT_MAX_MISMATCHES,
    template_roots: list[str] | None = None,
) -> DfastaCompareSummary:
    """Compare two ``.dfna`` files, or one ``.dfna`` file and one microarray RAW file."""
    p1 = Path(path1)
    p2 = Path(path2)
    d1 = is_dfasta_file(p1)
    d2 = is_dfasta_file(p2)
    if not d1 and not d2:
        raise WGSExtractError(
            "Neither input is a diploid consensus FASTA (.dfna); for two "
            "microarray RAW files use 'wgsextract microarray compare'."
        )
    if d1 and d2:
        return _compare_dfasta_pair(
            p1, p2, region=region, max_mismatches=max_mismatches
        )
    if d1:
        return _compare_dfasta_and_microarray(
            p1,
            p2,
            dfna_is_first=True,
            region=region,
            max_mismatches=max_mismatches,
            template_roots=template_roots,
        )
    return _compare_dfasta_and_microarray(
        p2,
        p1,
        dfna_is_first=False,
        region=region,
        max_mismatches=max_mismatches,
        template_roots=template_roots,
    )
