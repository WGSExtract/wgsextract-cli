"""Stream a consensus multi-FASTA (``.cfa`` / ``.bfa``) back into a standard gVCF."""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from functools import cache
from typing import IO, TYPE_CHECKING

from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import (
    InsertionContig,
    fetch_ref_seq_str,
    iter_main_sequences,
    parse_declared_ln,
    parse_region_spec,
    reference_contig_lengths,
    sanitize_vcf_sample,
    scan_insertions_and_metadata,
    write_gvcf_header,
)
from .consensus_codes import (
    CANONICAL_BASES,
    DELETION_CHARS,
    INSERTION_FLAG_LOWER,
    INSERTION_FLAG_UPPER,
    MICROARRAY_INDEL_CODES,
    align_allele_to_ref,
    decode_consensus_base,
    decode_insertion_seq,
    encode_consensus_pair,
    encode_insertion_pair,
    strip_insertion_flag,
    to_insertion_anchor,
)

if TYPE_CHECKING:
    import numpy as np

_MAX_SPAN_HET_SEARCH = 10
_GVCF_CHUNK_BASES = 4_194_304
_N_ORD = ord("N")


@cache
def _canonical_lut() -> np.ndarray:
    import numpy as np

    lut = np.zeros(256, dtype=np.bool_)
    lut[list(b"ACGT")] = True
    return lut


class _UnrepresentableSpanError(WGSExtractError):
    """Raised only when a valid span cannot be represented as one VCF record."""


@dataclass
class FastaToGvcfStats:
    """Summary counters collected during consensus FASTA -> gVCF conversion."""

    contigs_processed: int = 0
    ref_blocks_written: int = 0
    variant_records_written: int = 0
    snv_records: int = 0
    deletion_records: int = 0
    insertion_records: int = 0
    complex_records: int = 0
    nocall_blocks_written: int = 0
    insertions_consumed: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_metrics(self) -> dict[str, int]:
        return {
            "contigs_processed": self.contigs_processed,
            "ref_blocks_written": self.ref_blocks_written,
            "variant_records_written": self.variant_records_written,
            "snv_records": self.snv_records,
            "deletion_records": self.deletion_records,
            "insertion_records": self.insertion_records,
            "complex_records": self.complex_records,
            "nocall_blocks_written": self.nocall_blocks_written,
            "insertions_consumed": self.insertions_consumed,
        }


def _format_variant_record(
    chrom: str,
    pos1: int,
    ref_allele: str,
    hap1: str,
    hap2: str,
    *,
    haploid: bool,
    withhold_haploid_hets: bool = False,
    stats: FastaToGvcfStats,
) -> str | None:
    """Format one VCF variant record from reconstructed diploid haplotypes."""
    ref_u = ref_allele.upper()
    h1 = hap1.upper()
    h2 = hap2.upper()
    if h1 == ref_u and h2 == ref_u:
        return None

    if haploid:
        if h1 != h2:
            if withhold_haploid_hets:
                end1 = pos1 + len(ref_u) - 1
                stats.nocall_blocks_written += 1
                stats.warnings.append(f"haploid_het_withheld:{chrom}:{pos1}")
                return f"{chrom}\t{pos1}\t.\t{ref_u[0]}\t<NON_REF>\t.\t.\tEND={end1}\tGT\t.\n"
            raise WGSExtractError(
                f"Heterozygous call ({h1}/{h2}) at {chrom}:{pos1} on haploid contig "
                f"'{chrom}'; haploid mode requires homozygous calls."
            )
        alts = [h1, "<NON_REF>"]
        gt = "1"
    elif h1 == h2:
        alts = [h1, "<NON_REF>"]
        gt = "1/1"
    elif h1 == ref_u:
        alts = [h2, "<NON_REF>"]
        gt = "0/1"
    elif h2 == ref_u:
        alts = [h1, "<NON_REF>"]
        gt = "0/1"
    else:
        ordered = sorted((h1, h2))
        alts = [ordered[0], ordered[1], "<NON_REF>"]
        gt = "1/2"

    # Classify record type for metrics.
    real_alts = [a for a in alts if a != "<NON_REF>"]
    if len(ref_u) == 1 and all(len(a) == 1 for a in real_alts):
        stats.snv_records += 1
    elif all(len(a) < len(ref_u) for a in real_alts):
        stats.deletion_records += 1
    elif all(len(a) > len(ref_u) for a in real_alts):
        stats.insertion_records += 1
    else:
        stats.complex_records += 1
    stats.variant_records_written += 1

    return f"{chrom}\t{pos1}\t.\t{ref_u}\t{','.join(alts)}\t.\tPASS\t.\tGT\t{gt}\n"


def _reencode_span(
    ref_slice: str,
    hap1: str,
    hap2: str,
    span_start_pos1: int,
) -> tuple[str, dict[int, str]]:
    """Simulate ``gvcf_to_fasta`` on one candidate VCF record for exact verification."""
    slots1, ins1 = align_allele_to_ref(ref_slice, hap1)
    slots2, ins2 = align_allele_to_ref(ref_slice, hap2)
    chars = [
        encode_consensus_pair(slots1[k], slots2[k], ref_base=ref_slice[k])
        for k in range(len(ref_slice))
    ]
    raw_ins: dict[int, tuple[str, str]] = {}
    if ins1 is not None and ins2 is not None and ins1[0] == ins2[0]:
        raw_ins[ins1[0]] = (ins1[1], ins2[1])
    else:
        if ins1 is not None:
            raw_ins[ins1[0]] = (ins1[1], "")
        if ins2 is not None:
            raw_ins[ins2[0]] = ("", ins2[1])
    ins_map: dict[int, str] = {}
    for offset, (s1, s2) in raw_ins.items():
        code = encode_insertion_pair(s1, s2)
        if code and strip_insertion_flag(chars[offset]) in INSERTION_FLAG_UPPER:
            chars[offset] = to_insertion_anchor(chars[offset])
            ins_map[span_start_pos1 + offset] = code
    return "".join(chars), ins_map


def _reconstruct_span(
    chrom: str,
    ref_seq: str,
    cons_seq: str,
    span_start: int,
    span_end: int,
    region_start1: int,
    insertions: dict[tuple[str, int], InsertionContig],
    consumed: set[tuple[str, int]],
    stats: FastaToGvcfStats,
    *,
    ignore_insertions: bool = False,
) -> tuple[str, str]:
    """Reconstruct ``(hap1, hap2)`` across 0-based inclusive ``[span_start, span_end]``.

    Verifies that the reconstructed alleles re-encode identically to the input
    consensus slice and insertion contigs; when heterozygous allele ordering
    affects indel alignment (e.g. ``GARBT`` over ``GACGT``), searches valid
    pairings so genotypes never shift between reference positions.
    """
    ref_slice = ref_seq[span_start : span_end + 1]
    span_start_pos1 = region_start1 + span_start
    slots: list[tuple[str, str, str, str, bool]] = []
    expected_cons: list[str] = []
    expected_ins: dict[int, str] = {}
    trial_consumed: list[tuple[str, int]] = []

    for idx in range(span_start, span_end + 1):
        ch = strip_insertion_flag(cons_seq[idx]) if ignore_insertions else cons_seq[idx]
        pos1 = region_start1 + idx
        ref_b = ref_seq[idx]
        if ch == "N":
            raise WGSExtractError(
                f"Cannot anchor deletion across unread position {chrom}:{pos1} "
                "without fabricating a reference call."
            )
        a1, a2 = decode_consensus_base(ch)
        has_ins = ch in INSERTION_FLAG_LOWER
        ins1 = ins2 = ""
        locked = False
        if has_ins:
            key = (chrom, pos1)
            ins_entry = insertions.get(key)
            if ins_entry is None:
                warn(
                    "missing_insertion_contig",
                    f"Lowercase insertion flag at {chrom}:{pos1} has no matching insertion contig.",
                )
                stats.warnings.append(f"missing_insertion_contig:{chrom}:{pos1}")
                expected_cons.append(strip_insertion_flag(ch))
            else:
                trial_consumed.append(key)
                expected_cons.append(ch)
                expected_ins[pos1] = ins_entry.seq
                if ins_entry.anchor_alleles is not None:
                    p1, p2 = ins_entry.anchor_alleles
                    if encode_consensus_pair(
                        p1[0], p2[0], ref_base=ref_b
                    ) != strip_insertion_flag(ch):
                        raise WGSExtractError(
                            f"Modifier [anchor_alleles={p1},{p2}] at {chrom}:{pos1} "
                            f"conflicts with anchor base '{ch}'."
                        )
                    a1, ins1 = p1[0], p1[1:]
                    a2, ins2 = p2[0], p2[1:]
                    locked = True
                elif ins_entry.alleles is not None:
                    ins1, ins2 = ins_entry.alleles
                else:
                    ins1, ins2 = decode_insertion_seq(ins_entry.seq)
        else:
            expected_cons.append(ch)

        if not locked and ins1 and not ins2 and a1 != a2 and a1 == ref_b and a2 != "-":
            a1, a2 = a2, a1
        slots.append((a1, a2, ins1, ins2, locked))

    def _assemble(flip_mask: int, het_indices: list[int]) -> tuple[str, str]:
        h1_parts: list[str] = []
        h2_parts: list[str] = []
        flipped = {
            het_indices[bit]
            for bit in range(len(het_indices))
            if flip_mask & (1 << bit)
        }
        for pos_idx, (a1, a2, ins1, ins2, locked) in enumerate(slots):
            if pos_idx in flipped:
                if locked:
                    a1, a2, ins1, ins2 = a2, a1, ins2, ins1
                else:
                    a1, a2 = a2, a1
            if a1 != "-":
                h1_parts.append(a1)
            if ins1:
                h1_parts.append(ins1)
            if a2 != "-":
                h2_parts.append(a2)
            if ins2:
                h2_parts.append(ins2)
        return "".join(h1_parts), "".join(h2_parts)

    target_cons = "".join(expected_cons)
    het_indices = [
        idx
        for idx, (a1, a2, ins1, ins2, locked) in enumerate(slots)
        if a1 != a2 or (locked and ins1 != ins2)
    ]
    hap1, hap2 = _assemble(0, het_indices)
    if _reencode_span(ref_slice, hap1, hap2, span_start_pos1) == (
        target_cons,
        expected_ins,
    ):
        for key in trial_consumed:
            consumed.add(key)
            stats.insertions_consumed += 1
        return hap1, hap2

    # Try alternate allele pairings on heterozygous positions so deletions stay
    # pinned to their exact reference slots without shifting.
    if len(het_indices) <= _MAX_SPAN_HET_SEARCH:
        for mask in range(1, 1 << len(het_indices)):
            cand1, cand2 = _assemble(mask, het_indices)
            if not cand1 or not cand2:
                continue
            if _reencode_span(ref_slice, cand1, cand2, span_start_pos1) == (
                target_cons,
                expected_ins,
            ):
                for key in trial_consumed:
                    consumed.add(key)
                    stats.insertions_consumed += 1
                return cand1, cand2

    raise _UnrepresentableSpanError(
        f"Compound indel span at {chrom}:{span_start_pos1}-{region_start1 + span_end} "
        f"('{target_cons}') cannot be represented losslessly as an unphased gVCF record."
    )


def _decompose_deletion_span(
    ref_seq: str,
    cons_seq: str,
    span_start: int,
    span_end: int,
    region_start1: int,
) -> list[tuple[int, str, str, str]]:
    """Decompose a deletion span into a spanning het deletion plus '*' overrides."""
    ref_slice = ref_seq[span_start : span_end + 1]
    start_u = strip_insertion_flag(cons_seq[span_start])
    if start_u in DELETION_CHARS:
        raise _UnrepresentableSpanError(
            f"Deletion span '{cons_seq[span_start : span_end + 1]}' cannot be decomposed."
        )
    records: list[tuple[int, str, str, str]] = [
        (region_start1 + span_start, ref_slice, ref_slice[0], ref_slice)
    ]
    if start_u != ref_slice[0]:
        a1, a2 = decode_consensus_base(start_u)
        records.append((region_start1 + span_start, ref_slice[0], a1, a2))
    for idx in range(span_start + 1, span_end + 1):
        ch_u = strip_insertion_flag(cons_seq[idx])
        ref_b = ref_seq[idx]
        if ch_u == encode_consensus_pair(ref_b, "-", ref_base=ref_b):
            continue
        b1, b2 = decode_consensus_base(ch_u)
        records.append(
            (
                region_start1 + idx,
                ref_b,
                "*" if b1 == "-" else b1,
                "*" if b2 == "-" else b2,
            )
        )
    return records


def _reconstruct_span_records(
    chrom: str,
    ref_seq: str,
    cons_seq: str,
    span_start: int,
    span_end: int,
    region_start1: int,
    insertions: dict[tuple[str, int], InsertionContig],
    consumed: set[tuple[str, int]],
    stats: FastaToGvcfStats,
    *,
    skip_trailing_ins: bool = False,
) -> list[tuple[int, str, str, str]]:
    """Reconstruct one or more VCF records for ``[span_start, span_end]``.

    Tries a single compound record first; falls back to insertion-stripped
    reconstruction and/or spanning-``*`` deletion decomposition plus pure
    insertion records in non-decreasing genomic order.
    """
    eff_cons = cons_seq
    if skip_trailing_ins and cons_seq[span_end] in INSERTION_FLAG_LOWER:
        eff_cons = (
            cons_seq[:span_end]
            + strip_insertion_flag(cons_seq[span_end])
            + cons_seq[span_end + 1 :]
        )
    try:
        hap1, hap2 = _reconstruct_span(
            chrom,
            ref_seq,
            eff_cons,
            span_start,
            span_end,
            region_start1,
            insertions,
            consumed,
            stats,
        )
        return [
            (region_start1 + span_start, ref_seq[span_start : span_end + 1], hap1, hap2)
        ]
    except _UnrepresentableSpanError:
        if span_end <= span_start:
            raise

    has_ins = any(
        eff_cons[idx] in INSERTION_FLAG_LOWER for idx in range(span_start, span_end + 1)
    )
    records: list[tuple[int, str, str, str]] | None = None
    if has_ins:
        try:
            del_h1, del_h2 = _reconstruct_span(
                chrom,
                ref_seq,
                eff_cons,
                span_start,
                span_end,
                region_start1,
                insertions,
                consumed,
                stats,
                ignore_insertions=True,
            )
            records = [
                (
                    region_start1 + span_start,
                    ref_seq[span_start : span_end + 1],
                    del_h1,
                    del_h2,
                )
            ]
        except _UnrepresentableSpanError:
            records = None
    if records is None:
        records = _decompose_deletion_span(
            ref_seq, eff_cons, span_start, span_end, region_start1
        )
    for idx in range(span_start, span_end + 1):
        if eff_cons[idx] not in INSERTION_FLAG_LOWER:
            continue
        pos1 = region_start1 + idx
        key = (chrom, pos1)
        ins_entry = insertions.get(key)
        if ins_entry is None:
            warn(
                "missing_insertion_contig",
                f"Lowercase insertion flag at {chrom}:{pos1} has no matching insertion contig.",
            )
            stats.warnings.append(f"missing_insertion_contig:{chrom}:{pos1}")
            continue
        consumed.add(key)
        stats.insertions_consumed += 1
        if ins_entry.anchor_alleles is not None:
            ins1, ins2 = (
                ins_entry.anchor_alleles[0][1:],
                ins_entry.anchor_alleles[1][1:],
            )
        elif ins_entry.alleles is not None:
            ins1, ins2 = ins_entry.alleles
        else:
            ins1, ins2 = decode_insertion_seq(ins_entry.seq)
        ref_b = ref_seq[idx]
        records.append((pos1, ref_b, ref_b + ins1, ref_b + ins2))
    records.sort(key=lambda rec: rec[0])
    return records


def _classify_gvcf_chunk(
    ref_chunk: str, cons_chunk: str
) -> tuple[list[int], list[int]] | None:
    """Run-length encode hom-ref (1) and unread ``N`` (2) spans; variants stay 0.

    Returns ``(run_starts, run_states)`` as Python ``int`` lists, or ``None`` when
    non-ASCII characters require the scalar fallback path.
    """
    chunk_len = len(cons_chunk)
    if chunk_len == 0:
        return [], []
    try:
        c_bytes = cons_chunk.encode("ascii")
        r_bytes = ref_chunk.encode("ascii")
    except UnicodeEncodeError:
        return None
    import numpy as np

    c_arr = np.frombuffer(c_bytes, dtype=np.uint8)
    r_arr = np.frombuffer(r_bytes, dtype=np.uint8)
    state = np.zeros(chunk_len, dtype=np.uint8)
    state[(c_arr == r_arr) & _canonical_lut()[r_arr]] = 1
    state[c_arr == _N_ORD] = 2
    stops = np.empty(chunk_len, dtype=np.bool_)
    stops[0] = True
    if chunk_len > 1:
        stops[1:] = (state[1:] == 0) | (state[1:] != state[:-1])
    idx_arr = np.flatnonzero(stops)
    starts: list[int] = idx_arr.tolist()
    states: list[int] = state[idx_arr].tolist()
    return starts, states


def _emit_contig_gvcf(
    chrom: str,
    ref_seq: str,
    cons_seq: str,
    *,
    region_start1: int,
    insertions: dict[tuple[str, int], InsertionContig],
    consumed: set[tuple[str, int]],
    haploid: bool,
    emit_nocall_blocks: bool,
    withhold_haploid_hets: bool = False,
    out_stream: IO[str],
    stats: FastaToGvcfStats,
) -> None:
    """Walk one contig and stream sorted gVCF records to ``out_stream``."""
    length = len(ref_seq)
    gt_hom_ref = "0" if haploid else "0/0"
    gt_nocall = "." if haploid else "./."

    ref_block_start: int | None = None
    nocall_start: int | None = None

    def flush_ref_block(end_idx: int) -> None:
        nonlocal ref_block_start
        if ref_block_start is None:
            return
        start1 = region_start1 + ref_block_start
        end1 = region_start1 + end_idx
        ref_b = ref_seq[ref_block_start]
        out_stream.write(
            f"{chrom}\t{start1}\t.\t{ref_b}\t<NON_REF>\t.\tPASS\tEND={end1}\tGT\t{gt_hom_ref}\n"
        )
        stats.ref_blocks_written += 1
        ref_block_start = None

    def flush_nocall_block(end_idx: int) -> None:
        nonlocal nocall_start
        if nocall_start is None:
            return
        start1 = region_start1 + nocall_start
        end1 = region_start1 + end_idx
        ref_b = ref_seq[nocall_start]
        out_stream.write(
            f"{chrom}\t{start1}\t.\t{ref_b}\t<NON_REF>\t.\t.\tEND={end1}\tGT\t{gt_nocall}\n"
        )
        stats.nocall_blocks_written += 1
        nocall_start = None

    def is_deletion_at(index: int) -> bool:
        return (
            index < length and strip_insertion_flag(cons_seq[index]) in DELETION_CHARS
        )

    def is_uncalled_at(index: int) -> bool:
        return index < length and cons_seq[index] == "N"

    def is_hom_ref_at(index: int) -> bool:
        return (
            index < length
            and cons_seq[index] == ref_seq[index]
            and ref_seq[index] in CANONICAL_BASES
        )

    def compound_deletion_end(anchor_idx: int) -> int | None:
        """If ``anchor_idx`` precedes a deletion (directly or across at most 3
        adjacent non-insertion SNVs), return the inclusive end index of that
        deletion run so left-anchoring stays lossless without pulling unrelated
        upstream insertions or long SNV runs into the indel span."""
        if cons_seq[anchor_idx] in INSERTION_FLAG_LOWER and not is_deletion_at(
            anchor_idx + 1
        ):
            return None
        k = anchor_idx + 1
        has_del = False
        preceding_snvs = 0
        while k < length and not is_uncalled_at(k) and not is_hom_ref_at(k):
            if is_deletion_at(k):
                has_del = True
            elif has_del:
                break
            else:
                if cons_seq[k] in INSERTION_FLAG_LOWER:
                    return None
                preceding_snvs += 1
                if preceding_snvs > 3:
                    return None
            k += 1
        return (k - 1) if has_del else None

    def emit_span(
        span_start: int, span_end: int, *, skip_trailing_ins: bool = False
    ) -> None:
        span_records = _reconstruct_span_records(
            chrom,
            ref_seq,
            cons_seq,
            span_start,
            span_end,
            region_start1,
            insertions,
            consumed,
            stats,
            skip_trailing_ins=skip_trailing_ins,
        )
        if (
            haploid
            and withhold_haploid_hets
            and any(h1.upper() != h2.upper() for _, _, h1, h2 in span_records)
        ):
            start1 = region_start1 + span_start
            end1 = region_start1 + span_end
            ref_b_span = ref_seq[span_start].upper()
            out_stream.write(
                f"{chrom}\t{start1}\t.\t{ref_b_span}\t<NON_REF>\t.\t.\tEND={end1}\tGT\t.\n"
            )
            stats.nocall_blocks_written += 1
            stats.warnings.append(f"haploid_het_withheld:{chrom}:{start1}")
            return
        for rec_pos1, rec_ref, hap1, hap2 in span_records:
            rec = _format_variant_record(
                chrom,
                rec_pos1,
                rec_ref,
                hap1,
                hap2,
                haploid=haploid,
                withhold_haploid_hets=withhold_haploid_hets,
                stats=stats,
            )
            if rec:
                out_stream.write(rec)

    i = 0
    chunk_start = 0
    chunk_end = 0
    run_starts: list[int] = []
    run_states: list[int] = []
    run_idx = 0
    n_runs = 0
    chunk_scalar_fallback = False

    while i < length:
        if i >= chunk_end:
            chunk_start = i
            chunk_end = min(length, i + _GVCF_CHUNK_BASES)
            classified = _classify_gvcf_chunk(
                ref_seq[chunk_start:chunk_end], cons_seq[chunk_start:chunk_end]
            )
            if classified is None:
                chunk_scalar_fallback = True
                run_starts = []
                run_states = []
                run_idx = 0
                n_runs = 0
            else:
                chunk_scalar_fallback = False
                run_starts, run_states = classified
                run_idx = 0
                n_runs = len(run_starts)

        if not chunk_scalar_fallback:
            while run_idx < n_runs:
                seg_end = (
                    chunk_start + run_starts[run_idx + 1]
                    if run_idx + 1 < n_runs
                    else chunk_end
                )
                if seg_end > i:
                    break
                run_idx += 1

            if run_idx < n_runs:
                st = run_states[run_idx]
                seg_end = (
                    chunk_start + run_starts[run_idx + 1]
                    if run_idx + 1 < n_runs
                    else chunk_end
                )
                if st == 2:
                    # Entire unread 'N' run [i, seg_end) handled in O(1).
                    flush_ref_block(i - 1)
                    if emit_nocall_blocks:
                        if nocall_start is None:
                            nocall_start = i
                    else:
                        flush_nocall_block(i - 1)
                    i = seg_end
                    run_idx += 1
                    continue
                if st == 1:
                    # Contiguous hom-ref run [i, seg_end); interior bases cannot
                    # anchor a deletion because the next base is also hom-ref.
                    run_end = seg_end - 1
                    if (
                        run_end + 1 == length
                        or is_uncalled_at(run_end + 1)
                        or is_hom_ref_at(run_end + 1)
                    ):
                        flush_nocall_block(i - 1)
                        if ref_block_start is None:
                            ref_block_start = i
                        i = seg_end
                        run_idx += 1
                        continue
                    if i < run_end:
                        flush_nocall_block(i - 1)
                        if ref_block_start is None:
                            ref_block_start = i
                        i = run_end
                    run_idx += 1
                else:
                    run_idx += 1

        ch = cons_seq[i]
        ch_u = strip_insertion_flag(ch)
        ref_b = ref_seq[i]

        if ch_u in MICROARRAY_INDEL_CODES:
            raise WGSExtractError(
                f"Microarray shorthand code {ch!r} at {chrom}:{region_start1 + i} "
                "cannot be converted to a sequence-defined gVCF allele."
            )

        # Uncalled / unread positions
        if ch == "N":
            flush_ref_block(i - 1)
            if emit_nocall_blocks:
                if nocall_start is None:
                    nocall_start = i
            else:
                flush_nocall_block(i - 1)
            i += 1
            continue

        flush_nocall_block(i - 1)

        # Deletion starting directly at i (pos 1 or immediately after unread 'N')
        if ch_u in DELETION_CHARS:
            flush_ref_block(i - 1)
            span_start = i
            span_end = i
            while span_end + 1 < length and is_deletion_at(span_end + 1):
                span_end += 1
            # Right-anchor only when a concrete called base follows; never fabricate
            # a reference call for an unread anchor.
            if span_end + 1 < length and not is_uncalled_at(span_end + 1):
                span_end += 1
            else:
                raise WGSExtractError(
                    f"Deletion at {chrom}:{region_start1 + span_start} has no adjacent "
                    "called anchor base and cannot be represented in gVCF without "
                    "fabricating an unread call."
                )
            # Reuse the right anchor as the left anchor if another deletion follows immediately.
            reuse_right_anchor = span_end + 1 < length and is_deletion_at(span_end + 1)
            emit_span(span_start, span_end, skip_trailing_ins=reuse_right_anchor)
            i = span_end if reuse_right_anchor else span_end + 1
            continue

        # Called base at i preceding a deletion (directly or via an adjacent variant run)
        if (span_end_del := compound_deletion_end(i)) is not None:
            flush_ref_block(i - 1)
            emit_span(i, span_end_del)
            i = span_end_del + 1
            continue

        # Insertion anchored at i (lowercase base, no deletion immediately following)
        if ch in INSERTION_FLAG_LOWER:
            flush_ref_block(i - 1)
            hap1, hap2 = _reconstruct_span(
                chrom,
                ref_seq,
                cons_seq,
                i,
                i,
                region_start1,
                insertions,
                consumed,
                stats,
            )
            rec = _format_variant_record(
                chrom,
                region_start1 + i,
                ref_b,
                hap1,
                hap2,
                haploid=haploid,
                withhold_haploid_hets=withhold_haploid_hets,
                stats=stats,
            )
            if rec:
                out_stream.write(rec)
            else:
                # Missing insertion contig turned anchor back into hom-ref
                if ref_b in CANONICAL_BASES:
                    ref_block_start = i
            i += 1
            continue

        # Homozygous reference base
        if ch == ref_b and ref_b in CANONICAL_BASES:
            if ref_block_start is None:
                ref_block_start = i
            i += 1
            continue

        # Single-base SNV (hom-alt, het, or multiallelic het)
        flush_ref_block(i - 1)
        a1, a2 = decode_consensus_base(ch)
        rec = _format_variant_record(
            chrom,
            region_start1 + i,
            ref_b,
            a1,
            a2,
            haploid=haploid,
            withhold_haploid_hets=withhold_haploid_hets,
            stats=stats,
        )
        if rec:
            out_stream.write(rec)
        i += 1

    flush_ref_block(length - 1)
    flush_nocall_block(length - 1)
    stats.contigs_processed += 1


def consensus_fasta_to_gvcf(
    fasta_path: str,
    ref_path: str,
    out_stream: IO[str],
    *,
    sample: str | None = None,
    region: str | None = None,
    haploid_contigs: set[str] | None = None,
    emit_nocall_blocks: bool = False,
    withhold_haploid_hets: bool = False,
    verify_md5: bool = True,
) -> FastaToGvcfStats:
    """Transform a consensus multi-FASTA (``.cfa`` / ``.bfa``) back into a VCFv4.2 gVCF stream."""
    stats = FastaToGvcfStats()
    ref_lengths = reference_contig_lengths(ref_path)
    ref_contig_set = set(ref_lengths)

    # Resolve optional --region filter.
    filter_chrom: str | None = None
    filter_start1 = 1
    filter_end1: int | None = None
    if region:
        raw_c, filter_start1, filter_end1 = parse_region_spec(
            region, known_contigs=ref_contig_set
        )
        filter_chrom = match_chromosome_name(raw_c, ref_lengths)
        if not filter_chrom:
            raise WGSExtractError(f"Region contig '{raw_c}' is not in the reference.")

    haploid_set: set[str] = set()
    if haploid_contigs:
        for name in haploid_contigs:
            matched = match_chromosome_name(name, ref_lengths)
            haploid_set.add(matched or name)

    # Fast O(1) random-access path when extracting a region from an indexed .cfa(.gz) / .bfa.
    if filter_chrom is not None and not verify_md5:
        from .reader import ConsensusFastaReader

        with ConsensusFastaReader(fasta_path) as reader:
            if reader.indexed and reader.main_contigs:
                resolved = reader.resolve_contig(filter_chrom)
                if resolved is not None:
                    _, _, resolved_end1 = parse_region_spec(
                        resolved, known_contigs=ref_contig_set, strict=False
                    )
                    if resolved_end1 is None:
                        entry = reader.main_contigs[resolved]
                        ref_len = ref_lengths[filter_chrom]
                        if entry.length != ref_len:
                            raise WGSExtractError(
                                f"Length mismatch on '{resolved}': consensus has "
                                f"{entry.length} bp, reference '{filter_chrom}' has "
                                f"{ref_len} bp. Consensus FASTA must preserve "
                                "exact reference coordinates."
                            )
                        sample_name = sanitize_vcf_sample(
                            sample
                            or reader.metadata.get("name")
                            or input_stem(fasta_path)
                        )
                        assembly_is_haploid = (
                            reader.metadata.get("assembly_type", "").lower()
                            == "haploid"
                        )
                        write_gvcf_header(
                            out_stream, fasta_path, ref_lengths, sample_name
                        )
                        eff_start1 = max(1, filter_start1)
                        eff_end1 = (
                            min(entry.length, filter_end1)
                            if filter_end1 is not None
                            else entry.length
                        )
                        if eff_start1 <= eff_end1:
                            sliced = reader.fetch_region(
                                resolved, eff_start1, eff_end1, include_insertions=True
                            )
                            ref_seq = fetch_ref_seq_str(
                                ref_path, f"{filter_chrom}:{eff_start1}-{eff_end1}"
                            )
                            norm_ins = {
                                (filter_chrom, pos1): ins
                                for pos1, ins in sliced.insertions.items()
                            }
                            _emit_contig_gvcf(
                                filter_chrom,
                                ref_seq,
                                sliced.sequence,
                                region_start1=eff_start1,
                                insertions=norm_ins,
                                consumed=set(),
                                haploid=assembly_is_haploid
                                or (filter_chrom in haploid_set),
                                emit_nocall_blocks=emit_nocall_blocks,
                                withhold_haploid_hets=withhold_haploid_hets,
                                out_stream=out_stream,
                                stats=stats,
                            )
                        return stats

    insertions, first_meta, main_headers = scan_insertions_and_metadata(
        fasta_path, ref_contig_set
    )
    if not main_headers:
        raise WGSExtractError(f"No reference sequences found in {fasta_path}.")

    sample_name = sanitize_vcf_sample(
        sample or first_meta.get("name") or input_stem(fasta_path)
    )
    assembly_is_haploid = first_meta.get("assembly_type", "").lower() == "haploid"

    write_gvcf_header(out_stream, fasta_path, ref_lengths, sample_name)

    # Normalize insertion contig keys to reference contig names.
    norm_insertions: dict[tuple[str, int], InsertionContig] = {}
    for (raw_chrom, pos1), ins_entry in insertions.items():
        matched = match_chromosome_name(raw_chrom, ref_lengths) or raw_chrom
        norm_insertions[(matched, pos1)] = ins_entry

    consumed: set[tuple[str, int]] = set()
    for header, cons_seq in iter_main_sequences(fasta_path, ref_contig_set):
        raw_chrom, seq_start1, seq_end1 = parse_region_spec(
            header.name, known_contigs=ref_contig_set, strict=False
        )
        ref_chrom = match_chromosome_name(raw_chrom, ref_lengths)
        if not ref_chrom:
            warn(
                "contigs_skipped",
                f"Skipping FASTA contig '{header.name}' not found in reference.",
            )
            stats.warnings.append(f"contigs_skipped:{header.name}")
            continue
        if filter_chrom and ref_chrom != filter_chrom:
            continue

        if seq_end1 is None and header.name != raw_chrom:
            seq_end1 = seq_start1 + len(cons_seq) - 1
        target = (
            f"{ref_chrom}:{seq_start1}-{seq_end1}"
            if seq_end1 is not None
            else ref_chrom
        )
        ref_seq = fetch_ref_seq_str(ref_path, target)

        parse_declared_ln(header, len(cons_seq), kind="contig")
        if len(cons_seq) != len(ref_seq):
            raise WGSExtractError(
                f"Length mismatch on '{header.name}': consensus has {len(cons_seq)} bp, "
                f"reference '{target}' has {len(ref_seq)} bp. Consensus FASTA "
                "must preserve exact reference coordinates."
            )
        if verify_md5 and (declared_m5 := header.modifiers.get("M5")):
            actual_m5 = hashlib.md5(ref_seq.encode("ascii")).hexdigest()
            if declared_m5.lower() != actual_m5:
                raise WGSExtractError(
                    f"Reference MD5 mismatch on '{header.name}': FASTA header declares "
                    f"M5={declared_m5}, but --ref '{target}' has M5={actual_m5}. "
                    "Supply the matching reference genome."
                )

        # Apply optional sub-region slice if --region narrowed inside this sequence.
        slice_start1 = seq_start1
        if filter_chrom == ref_chrom:
            seq_stop1 = seq_start1 + len(cons_seq) - 1
            eff_start1 = max(seq_start1, filter_start1)
            eff_end1 = (
                min(seq_stop1, filter_end1) if filter_end1 is not None else seq_stop1
            )
            if eff_start1 > eff_end1:
                continue
            lo = eff_start1 - seq_start1
            hi = eff_end1 - seq_start1 + 1
            cons_seq = cons_seq[lo:hi]
            ref_seq = ref_seq[lo:hi]
            slice_start1 = eff_start1

        _emit_contig_gvcf(
            ref_chrom,
            ref_seq,
            cons_seq,
            region_start1=slice_start1,
            insertions=norm_insertions,
            consumed=consumed,
            haploid=assembly_is_haploid or (ref_chrom in haploid_set),
            emit_nocall_blocks=emit_nocall_blocks,
            withhold_haploid_hets=withhold_haploid_hets,
            out_stream=out_stream,
            stats=stats,
        )

    # Warn on orphan insertion contigs not referenced by any lowercase anchor.
    if not filter_chrom:
        orphans = sorted(set(norm_insertions) - consumed)
        if orphans:
            sample_orphans = ", ".join(f"{c}:{p}" for c, p in orphans[:5])
            warn(
                "orphan_insertion_contigs",
                f"{len(orphans)} insertion contig(s) had no lowercase anchor in the main "
                f"sequence ({sample_orphans}{' ...' if len(orphans) > 5 else ''}).",
                count=len(orphans),
            )
            stats.warnings.append(f"orphan_insertion_contigs:{len(orphans)}")

    logging.info(
        "Wrote gVCF from consensus FASTA: %d contig(s), %d ref block(s), %d variant(s).",
        stats.contigs_processed,
        stats.ref_blocks_written,
        stats.variant_records_written,
    )
    return stats
