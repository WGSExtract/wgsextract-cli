"""Stream a gVCF (or VCF) into a coordinate-preserving consensus FASTA (``.cfa`` / ``.bfa``)."""

from __future__ import annotations

import hashlib
import itertools
import logging
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import IO, TYPE_CHECKING

from wgsextract_cli.core.online_only import indexed_fasta_read, reference_read
from wgsextract_cli.core.par_regions import (
    non_par_x_intervals_0based,
    resolve_chry_par_masks,
)
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.sample_ploidy import normalize_sex_label, ploidy_contig_kind
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
from wgsextract_cli.core.variant_files import (
    match_chromosome_name,
    vcf_index_chromosomes,
)

from ._io import (
    default_fasta_metadata,
    detect_format_tags,
    fetch_reference_region,
    format_bcftools_region,
    iter_reference_fasta,
    merge_intervals,
    parse_region_spec,
    query_vcf_records,
    read_mask_bed,
    reference_contig_lengths,
    write_wrapped_sequence,
)
from .bfa import BfaWriter
from .consensus_codes import (
    DELETION_CHARS,
    INSERTION_FLAG_UPPER,
    align_allele_to_ref,
    encode_consensus_pair,
    encode_insertion_pair,
    format_insertion_header,
    format_ref_header,
    insertion_needs_allele_metadata,
    strip_insertion_flag,
    to_insertion_anchor,
)

if TYPE_CHECKING:
    import numpy as np

_GVCF_SYMBOLIC_ALTS = frozenset({".", *SYMBOLIC_REFERENCE_ALTS})
_N_ORD = ord("N")
_DASH_ORD = ord("-")
_EQ_ORD = ord("=")
_TALLY_CHUNK_BASES = 4_194_304


@cache
def _tally_luts() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    import numpy as np

    upper_lut = np.arange(256, dtype=np.uint8)
    upper_lut[ord("a") : ord("z") + 1] = np.arange(
        ord("A"), ord("Z") + 1, dtype=np.uint8
    )
    acgt_upper_lut = np.zeros(256, dtype=np.bool_)
    acgt_upper_lut[list(b"ACGT")] = True
    het_del_ords = np.frombuffer(b"BDHVbdhv", dtype=np.uint8)
    het_snv_ords = np.frombuffer(b"RYSWKMryswkm", dtype=np.uint8)
    acgt_anycase_ords = np.frombuffer(b"ACGTacgt", dtype=np.uint8)
    return upper_lut, acgt_upper_lut, het_del_ords, het_snv_ords, acgt_anycase_ords


# Map any non-ACGTN reference ambiguity code (e.g. R/Y/M/K in GRCh38) to 'N'
# when copying reference bases into consensus, so reference ambiguities are
# never misinterpreted as called heterozygous SNVs or deletions.
_REF_CONSENSUS_TABLE = bytes(ch if ch in b"ACGTN" else _N_ORD for ch in range(256))


def _sanitize_ref_for_consensus(ref_bytes: bytes) -> bytes:
    return ref_bytes.translate(_REF_CONSENSUS_TABLE)


@dataclass
class GvcfToFastaStats:
    """Summary counters collected during gVCF -> consensus FASTA conversion."""

    contigs_written: int = 0
    total_ref_bases: int = 0
    called_ref_bases: int = 0
    called_het_snvs: int = 0
    called_hom_alt_snvs: int = 0
    called_hom_del_bases: int = 0
    called_het_del_bases: int = 0
    insertion_contigs: int = 0
    unread_bases: int = 0
    ref_n_bases: int = 0
    records_applied: int = 0
    records_filtered: int = 0
    warnings: list[str] = field(default_factory=list)

    def merge(self, other: GvcfToFastaStats) -> None:
        self.contigs_written += other.contigs_written
        self.total_ref_bases += other.total_ref_bases
        self.called_ref_bases += other.called_ref_bases
        self.called_het_snvs += other.called_het_snvs
        self.called_hom_alt_snvs += other.called_hom_alt_snvs
        self.called_hom_del_bases += other.called_hom_del_bases
        self.called_het_del_bases += other.called_het_del_bases
        self.insertion_contigs += other.insertion_contigs
        self.unread_bases += other.unread_bases
        self.ref_n_bases += other.ref_n_bases
        self.records_applied += other.records_applied
        self.records_filtered += other.records_filtered
        self.warnings.extend(other.warnings)

    def to_metrics(self) -> dict[str, int]:
        return {
            "contigs_written": self.contigs_written,
            "total_ref_bases": self.total_ref_bases,
            "called_ref_bases": self.called_ref_bases,
            "called_het_snvs": self.called_het_snvs,
            "called_hom_alt_snvs": self.called_hom_alt_snvs,
            "called_hom_del_bases": self.called_hom_del_bases,
            "called_het_del_bases": self.called_het_del_bases,
            "insertion_contigs": self.insertion_contigs,
            "unread_bases": self.unread_bases,
            "ref_n_bases": self.ref_n_bases,
            "records_applied": self.records_applied,
            "records_filtered": self.records_filtered,
        }


def _init_contig_buffer(ref_bytes: bytes, uncalled: str) -> bytearray:
    """Initialize output sequence buffer for one contig or region."""
    safe_ref = _sanitize_ref_for_consensus(ref_bytes)
    if uncalled == "ref":
        return bytearray(safe_ref)
    return bytearray(b"N") * len(safe_ref)


def _split_gt(gt: str) -> list[str] | None:
    """Split GT into allele tokens; returns None when missing/unparseable."""
    if not gt or gt == ".":
        return None
    sep = "|" if "|" in gt else "/"
    return gt.split(sep)


def _merge_insertions(
    insertions: dict[int, tuple[str, str]], anchor_pos1: int, ins1: str, ins2: str
) -> None:
    """Store or combine two haplotype insertions at the same 1-based anchor."""
    if anchor_pos1 not in insertions:
        insertions[anchor_pos1] = (ins1, ins2)
        return
    prev1, prev2 = insertions[anchor_pos1]
    # Combine two het records at the same anchor when each fills one empty slot.
    if not prev2 and not ins2:
        insertions[anchor_pos1] = (prev1, ins1)
    elif not prev1 and not ins1:
        insertions[anchor_pos1] = (prev2, ins2)
    else:
        insertions[anchor_pos1] = (ins1 or prev1, ins2 or prev2)


def _resolve_allele(idx: int, ref_allele: str, alts: list[str]) -> str | None:
    if idx == 0:
        return ref_allele
    if idx - 1 >= len(alts):
        return None
    return alts[idx - 1]


def _mask_span_unread(
    buf: bytearray,
    start_abs: int,
    end_abs: int,
    region_start0: int,
    region_end0: int,
) -> None:
    """Mark ``[start_abs, end_abs)`` unread (``N``)."""
    lo = max(start_abs, region_start0) - region_start0
    hi = min(end_abs, region_end0) - region_start0
    if lo < hi:
        buf[lo:hi] = b"N" * (hi - lo)


def _validate_ref_bases(
    chrom: str,
    rec_start0: int,
    ref_u: str,
    ref_bytes: bytes,
    region_start0: int,
    region_end0: int,
) -> None:
    """Verify every overlapping canonical REF base matches the reference FASTA."""
    for offset, ref_base in enumerate(ref_u):
        abs_i = rec_start0 + offset
        if not (region_start0 <= abs_i < region_end0):
            continue
        expected = chr(ref_bytes[abs_i - region_start0])
        if (
            expected in ("A", "C", "G", "T")
            and ref_base in ("A", "C", "G", "T")
            and ref_base != expected
        ):
            raise WGSExtractError(
                f"REF allele mismatch at {chrom}:{abs_i + 1}: "
                f"VCF has '{ref_base}', reference FASTA has '{expected}'. "
                "Check that --ref matches the build used to call the gVCF."
            )


def _pos_in_merged_intervals(pos0: int, intervals: list[tuple[int, int]]) -> bool:
    """Return True if 0-based ``pos0`` lies inside sorted non-overlapping ``intervals``."""
    for start0, end0 in intervals:
        if pos0 < start0:
            return False
        if pos0 < end0:
            return True
    return False


def _span_in_merged_intervals(
    start0: int, end0: int, intervals: list[tuple[int, int]]
) -> bool:
    """Return True if ``[start0, end0)`` is completely contained in one interval."""
    for iv_start, iv_end in intervals:
        if start0 < iv_start:
            return False
        if end0 <= iv_end:
            return True
    return False


def _contig_ploidy_and_masks(
    chrom: str,
    contig_length: int,
    *,
    ref_lengths: Mapping[str, int] | None,
    reference_code: str | None,
    sample_sex: str | None,
    base_mask_intervals: list[tuple[int, int]] | None,
) -> tuple[list[tuple[int, int]] | None, list[tuple[int, int]] | None]:
    """Return ``(haploid_intervals, mask_intervals)`` in 0-based half-open coords.

    Ploidy rules:
    - chrM (MT) and chrY are always haploid.
    - chrY PAR1/PAR2 are always masked to ``N`` regardless of reference masking.
    - chrX PAR1/PAR2 are always diploid (for both male and female samples).
    - chrX non-PAR is haploid for male samples (when build PARs are known),
      and diploid for female or unknown-sex samples.
    - Autosomes and other contigs are diploid.
    """
    kind = ploidy_contig_kind(chrom)
    masks: list[tuple[int, int]] = list(base_mask_intervals or ())
    haploid_intervals: list[tuple[int, int]] | None = None

    if kind == "M":
        haploid_intervals = [(0, contig_length)]
    elif kind == "Y":
        haploid_intervals = [(0, contig_length)]
        y_par = resolve_chry_par_masks(
            contig_length,
            contig_lengths=ref_lengths,
            reference_code=reference_code,
        )
        if y_par:
            masks.extend(y_par)
    elif kind == "X" and normalize_sex_label(sample_sex) == "Male":
        nonpar_x = non_par_x_intervals_0based(
            contig_length,
            contig_lengths=ref_lengths,
            reference_code=reference_code,
        )
        if nonpar_x:
            haploid_intervals = nonpar_x

    return haploid_intervals, (masks or None)


def _apply_records_to_contig(
    chrom: str,
    ref_bytes: bytes,
    records: Iterable[
        tuple[str, int, int, str, str, str, str, int | None, int | None, int | None]
    ],
    *,
    region_start0: int,
    uncalled: str,
    include_filtered: bool,
    min_dp: int,
    min_gq: int,
    mask_intervals: list[tuple[int, int]] | None,
    stats: GvcfToFastaStats,
    haploid_intervals: list[tuple[int, int]] | None = None,
) -> tuple[
    bytearray, dict[int, tuple[str, tuple[str, str] | None, tuple[str, str] | None]]
]:
    """Apply VCF/gVCF records to one contig (or region slice)."""
    length = len(ref_bytes)
    region_end0 = region_start0 + length
    safe_ref = _sanitize_ref_for_consensus(ref_bytes)
    buf = _init_contig_buffer(ref_bytes, uncalled)
    raw_insertions: dict[int, tuple[str, str]] = {}
    anchor_pairings: dict[int, tuple[str, str]] = {}
    haploid_het_masks: list[tuple[int, int]] = []
    merged_haploid = merge_intervals(haploid_intervals) if haploid_intervals else None
    variant_end0 = (
        region_start0  # Guard against overlapping records clobbering deletions
    )

    for _chrom, pos1, end1, ref_allele, alt_str, flt, gt, dp, min_dp_val, gq in records:
        rec_start0 = pos1 - 1
        rec_end0 = max(end1, pos1 + len(ref_allele) - 1)
        if rec_end0 <= region_start0 or rec_start0 >= region_end0:
            continue

        alts = alt_str.split(",") if alt_str and alt_str != "." else []
        is_ref_block = (
            gt in ("0/0", "0|0", "0")
            and (not alts or all(a in _GVCF_SYMBOLIC_ALTS for a in alts))
            and len(ref_allele) == 1
        )
        eff_dp = min_dp_val if (is_ref_block and min_dp_val is not None) else dp
        rejected = (
            (not include_filtered and flt not in ("PASS", "."))
            or (min_dp > 0 and (eff_dp is None or eff_dp < min_dp))
            or (min_gq > 0 and (gq is None or gq < min_gq))
        )
        if rejected:
            # Mask rejected records to 'N' even under uncalled='ref' so filtered
            # or low-quality variants are never silently promoted to reference calls.
            _mask_span_unread(
                buf,
                max(rec_start0, variant_end0),
                rec_end0,
                region_start0,
                region_end0,
            )
            stats.records_filtered += 1
            continue

        tokens = _split_gt(gt)
        if tokens is None or any(tok == "." for tok in tokens):
            # Spec: any '.' or partial missing is always homozygous unread ('N').
            _mask_span_unread(
                buf,
                max(rec_start0, variant_end0),
                rec_end0,
                region_start0,
                region_end0,
            )
            stats.records_applied += 1
            continue

        # Fast path: homozygous-reference gVCF block.
        if is_ref_block:
            _validate_ref_bases(
                _chrom,
                rec_start0,
                ref_allele.upper(),
                ref_bytes,
                region_start0,
                region_end0,
            )
            lo_abs = max(rec_start0, region_start0, variant_end0)
            hi_abs = min(rec_end0, region_end0)
            if lo_abs < hi_abs:
                lo = lo_abs - region_start0
                hi = hi_abs - region_start0
                buf[lo:hi] = safe_ref[lo:hi]
            stats.records_applied += 1
            continue

        # Resolve called allele indices (haploid -> duplicate allele).
        if len(tokens) == 1:
            idx1 = idx2 = int(tokens[0])
        elif len(tokens) == 2:
            idx1, idx2 = int(tokens[0]), int(tokens[1])
        else:
            # Polyploid calls are outside the diploid consensus model: treat unread.
            _mask_span_unread(
                buf,
                max(rec_start0, variant_end0),
                rec_end0,
                region_start0,
                region_end0,
            )
            stats.records_applied += 1
            continue

        is_het_record = idx1 != idx2
        if (
            is_het_record
            and merged_haploid
            and _span_in_merged_intervals(rec_start0, rec_end0, merged_haploid)
        ):
            # Diploid heterozygous call inside a strictly haploid interval
            # (chrY, chrM, or male non-PAR chrX): mask actual span to unread 'N'
            # and advance variant_end0 so later overlapping ref blocks cannot
            # overwrite the masked span.
            _mask_span_unread(
                buf,
                rec_start0,
                rec_end0,
                region_start0,
                region_end0,
            )
            haploid_het_masks.append((rec_start0, rec_end0))
            variant_end0 = max(variant_end0, rec_end0)
            stats.records_applied += 1
            continue

        a1 = _resolve_allele(idx1, ref_allele, alts)
        a2 = _resolve_allele(idx2, ref_allele, alts)
        if (
            a1 is None
            or a2 is None
            or a1 in _GVCF_SYMBOLIC_ALTS
            or a2 in _GVCF_SYMBOLIC_ALTS
        ):
            _mask_span_unread(
                buf,
                max(rec_start0, variant_end0),
                rec_end0,
                region_start0,
                region_end0,
            )
            stats.records_applied += 1
            continue

        ref_u = ref_allele.upper()
        _validate_ref_bases(
            _chrom, rec_start0, ref_u, ref_bytes, region_start0, region_end0
        )

        # Symbolic <DEL> SV (e.g. REF=A, ALT=<DEL>,G, END=3): iterate only over
        # in-region positions so large SVs never materialize out-of-region lists.
        if a1 == "<DEL>" or a2 == "<DEL>":
            other = a2 if a1 == "<DEL>" else a1
            if other != "<DEL>" and other.startswith("<") and other.endswith(">"):
                _mask_span_unread(
                    buf,
                    max(rec_start0, variant_end0),
                    rec_end0,
                    region_start0,
                    region_end0,
                )
                stats.records_filtered += 1
                continue
            span_end_abs = max(end1, rec_start0 + len(ref_u))
            ref_len = len(ref_u)
            slots1_head: list[str] | None = None
            slots2_head: list[str] | None = None
            ins1: tuple[int, str] | None = None
            ins2: tuple[int, str] | None = None
            if a1 != "<DEL>":
                slots1_head, ins1 = align_allele_to_ref(ref_u, a1)
            if a2 != "<DEL>":
                slots2_head, ins2 = align_allele_to_ref(ref_u, a2)
            lo_abs = max(rec_start0, region_start0)
            hi_abs = min(span_end_abs, region_end0)
            for abs_i in range(lo_abs, hi_abs):
                offset = abs_i - rec_start0
                local_i = abs_i - region_start0
                if (
                    is_het_record
                    and merged_haploid
                    and _pos_in_merged_intervals(abs_i, merged_haploid)
                ):
                    buf[local_i] = _N_ORD
                    continue
                ref_ch = chr(safe_ref[local_i])
                if a1 == "<DEL>":
                    b1 = ref_u[0] if offset == 0 else "-"
                elif slots1_head is not None and offset < ref_len:
                    b1 = slots1_head[offset]
                elif a1 == "*" and chr(buf[local_i]).upper() in DELETION_CHARS:
                    b1 = "-"
                else:
                    b1 = ref_ch
                if a2 == "<DEL>":
                    b2 = ref_u[0] if offset == 0 else "-"
                elif slots2_head is not None and offset < ref_len:
                    b2 = slots2_head[offset]
                elif a2 == "*" and chr(buf[local_i]).upper() in DELETION_CHARS:
                    b2 = "-"
                else:
                    b2 = ref_ch
                code = encode_consensus_pair(b1, b2, ref_base=ref_ch)
                buf[local_i] = ord(code)
            if ins1 is not None:
                anchor_pos1 = pos1 + ins1[0]
                if region_start0 <= anchor_pos1 - 1 < region_end0 and not (
                    is_het_record
                    and merged_haploid
                    and _pos_in_merged_intervals(anchor_pos1 - 1, merged_haploid)
                ):
                    had = anchor_pos1 in raw_insertions
                    _merge_insertions(raw_insertions, anchor_pos1, ins1[1], "")
                    b1_a = slots1_head[ins1[0]] if slots1_head else ref_u[0]
                    b2_a = ref_u[0] if ins1[0] == 0 else "-"
                    if not had and b1_a != b2_a:
                        anchor_pairings[anchor_pos1] = (f"{b1_a}{ins1[1]}", b2_a)
                    else:
                        anchor_pairings.pop(anchor_pos1, None)
            if ins2 is not None:
                anchor_pos1 = pos1 + ins2[0]
                if region_start0 <= anchor_pos1 - 1 < region_end0 and not (
                    is_het_record
                    and merged_haploid
                    and _pos_in_merged_intervals(anchor_pos1 - 1, merged_haploid)
                ):
                    had = anchor_pos1 in raw_insertions
                    _merge_insertions(raw_insertions, anchor_pos1, "", ins2[1])
                    b1_a = ref_u[0] if ins2[0] == 0 else "-"
                    b2_a = slots2_head[ins2[0]] if slots2_head else ref_u[0]
                    if not had and b1_a != b2_a:
                        anchor_pairings[anchor_pos1] = (b1_a, f"{b2_a}{ins2[1]}")
                    else:
                        anchor_pairings.pop(anchor_pos1, None)
            variant_end0 = max(variant_end0, span_end_abs)
            stats.records_applied += 1
            continue

        # Ignore other unsupported symbolic alleles (e.g. <DUP>, <INV>, <INS>).
        if (a1.startswith("<") and a1.endswith(">")) or (
            a2.startswith("<") and a2.endswith(">")
        ):
            _mask_span_unread(
                buf,
                max(rec_start0, variant_end0),
                rec_end0,
                region_start0,
                region_end0,
            )
            stats.records_filtered += 1
            continue

        slots1, ins1 = align_allele_to_ref(ref_u, a1)
        slots2, ins2 = align_allele_to_ref(ref_u, a2)
        pure_insertion = (
            (ins1 is not None or ins2 is not None)
            and slots1 == list(ref_u)
            and slots2 == list(ref_u)
        )

        for offset in range(len(ref_u)):
            abs_i = rec_start0 + offset
            if not (region_start0 <= abs_i < region_end0):
                continue
            local_i = abs_i - region_start0
            if (
                is_het_record
                and merged_haploid
                and _pos_in_merged_intervals(abs_i, merged_haploid)
            ):
                buf[local_i] = _N_ORD
                continue
            ref_ch = chr(safe_ref[local_i])
            code = encode_consensus_pair(
                slots1[offset], slots2[offset], ref_base=ref_ch
            )
            # On decomposed same-POS records (e.g. SNV followed by pure insertion),
            # preserve an already-called variant base at the shared anchor instead
            # of overwriting it back to REF.
            if (
                pure_insertion
                and abs_i < variant_end0
                and chr(buf[local_i]).upper() not in (ref_ch, "N")
            ):
                continue
            # Do not let a later SNV/indel silently overwrite a spanning deletion
            # (e.g. a CNV <DEL> merged into the gVCF): mark conflicting sites unread.
            if (
                abs_i < variant_end0
                and chr(buf[local_i]).upper() in DELETION_CHARS
                and code.upper() not in DELETION_CHARS
            ):
                buf[local_i] = ord("N")
                continue
            buf[local_i] = ord(code)

        # Record any insertion(s) attached to an anchor inside this region.
        if ins1 is not None or ins2 is not None:
            ins_entries: list[tuple[int, str, str]] = []
            if ins1 is not None and ins2 is not None and ins1[0] == ins2[0]:
                ins_entries.append((ins1[0], ins1[1], ins2[1]))
            else:
                if ins1 is not None:
                    ins_entries.append((ins1[0], ins1[1], ""))
                if ins2 is not None:
                    ins_entries.append((ins2[0], "", ins2[1]))
            for off, s1_ins, s2_ins in ins_entries:
                anchor_pos1 = pos1 + off
                if not (region_start0 <= anchor_pos1 - 1 < region_end0):
                    continue
                if (
                    is_het_record
                    and merged_haploid
                    and _pos_in_merged_intervals(anchor_pos1 - 1, merged_haploid)
                ):
                    continue
                had = anchor_pos1 in raw_insertions
                _merge_insertions(raw_insertions, anchor_pos1, s1_ins, s2_ins)
                b1_a, b2_a = slots1[off], slots2[off]
                if not had and b1_a != b2_a and s1_ins != s2_ins:
                    anchor_pairings[anchor_pos1] = (
                        f"{b1_a}{s1_ins}",
                        f"{b2_a}{s2_ins}",
                    )
                else:
                    anchor_pairings.pop(anchor_pos1, None)

        variant_end0 = max(variant_end0, rec_start0 + len(ref_u))
        stats.records_applied += 1

    # Apply optional BED mask + any haploid-het masked spans (O(M log M + I log I) sweep).
    combined_masks: list[tuple[int, int]] = list(mask_intervals or ())
    if haploid_het_masks:
        combined_masks.extend(haploid_het_masks)
    if combined_masks:
        for start0, end0 in combined_masks:
            _mask_span_unread(buf, start0, end0, region_start0, region_end0)
        if raw_insertions:
            merged = merge_intervals(combined_masks)
            iv_idx = 0
            for anchor_pos1 in sorted(raw_insertions):
                pos0 = anchor_pos1 - 1
                while iv_idx < len(merged) and merged[iv_idx][1] <= pos0:
                    iv_idx += 1
                if (
                    iv_idx < len(merged)
                    and merged[iv_idx][0] <= pos0 < merged[iv_idx][1]
                ):
                    del raw_insertions[anchor_pos1]
                    anchor_pairings.pop(anchor_pos1, None)

    # Encode insertion contigs and mark anchor bases lowercase in main sequence.
    encoded_insertions: dict[
        int, tuple[str, tuple[str, str] | None, tuple[str, str] | None]
    ] = {}
    for anchor_pos1 in sorted(raw_insertions):
        ins1_s, ins2_s = raw_insertions[anchor_pos1]
        ins_code = encode_insertion_pair(ins1_s, ins2_s)
        if not ins_code:
            continue
        local_idx = anchor_pos1 - 1 - region_start0
        if "N" in ins_code:
            buf[local_idx] = _N_ORD
            warn(
                "undetermined_insertion_dropped",
                f"Insertion at {chrom}:{anchor_pos1} contains undetermined bases and was marked unread.",
            )
            stats.warnings.append(
                f"undetermined_insertion_dropped:{chrom}:{anchor_pos1}"
            )
            continue
        anchor_ch = chr(buf[local_idx])
        if anchor_ch == "N":
            # Aligned reads overlapping a reference N boundary: overwrite the N
            # (and any immediately following N's) with the called insertion bases,
            # without writing diploid codes into a strictly haploid interval.
            has_diploid_code = any(ch not in "ACGT" for ch in ins_code)
            filled = 0
            while (
                filled < len(ins_code)
                and local_idx + filled < len(buf)
                and buf[local_idx + filled] == _N_ORD
                and not (
                    has_diploid_code
                    and merged_haploid
                    and _pos_in_merged_intervals(
                        region_start0 + local_idx + filled, merged_haploid
                    )
                )
            ):
                buf[local_idx + filled] = ord(ins_code[filled])
                filled += 1
            if filled == 0:
                continue
            rem_code = ins_code[filled:]
            if not rem_code:
                continue
            new_local_idx = local_idx + filled - 1
            new_anchor_pos1 = region_start0 + new_local_idx + 1
            new_anchor_ch = chr(buf[new_local_idx])
            if strip_insertion_flag(new_anchor_ch) in INSERTION_FLAG_UPPER:
                buf[new_local_idx] = ord(to_insertion_anchor(new_anchor_ch))
                rem_ins1 = ins1_s[filled:]
                rem_ins2 = ins2_s[filled:]
                alleles_meta = (
                    (rem_ins1, rem_ins2)
                    if insertion_needs_allele_metadata(rem_ins1, rem_ins2, rem_code)
                    else None
                )
                encoded_insertions[new_anchor_pos1] = (rem_code, alleles_meta, None)
            continue
        anchor_upper = strip_insertion_flag(anchor_ch)
        if anchor_upper in INSERTION_FLAG_UPPER:
            buf[local_idx] = ord(to_insertion_anchor(anchor_ch))
            pairing = anchor_pairings.get(anchor_pos1)
            if pairing is not None and (
                encode_consensus_pair(pairing[0][0], pairing[1][0]) != anchor_upper
                or encode_insertion_pair(pairing[0][1:], pairing[1][1:]) != ins_code
            ):
                pairing = None
            alleles_meta = (
                None
                if pairing is not None
                else (
                    (ins1_s, ins2_s)
                    if insertion_needs_allele_metadata(ins1_s, ins2_s, ins_code)
                    else None
                )
            )
            encoded_insertions[anchor_pos1] = (ins_code, alleles_meta, pairing)
        else:
            warn(
                "unanchored_insertion_dropped",
                f"Insertion at {chrom}:{anchor_pos1} could not be anchored on '{anchor_ch}' and was dropped.",
            )
            stats.warnings.append(f"unanchored_insertion_dropped:{chrom}:{anchor_pos1}")

    # Reapply masks after boundary-N insertion fill so an insertion starting at
    # an N immediately before a masked region (such as chrY PAR or a haploid-het
    # masked site) can never fill into or relocate an anchor inside a mask.
    if combined_masks:
        for start0, end0 in combined_masks:
            _mask_span_unread(buf, start0, end0, region_start0, region_end0)
        if encoded_insertions:
            merged = merge_intervals(combined_masks)
            iv_idx = 0
            for anchor_pos1 in sorted(encoded_insertions):
                pos0 = anchor_pos1 - 1
                while iv_idx < len(merged) and merged[iv_idx][1] <= pos0:
                    iv_idx += 1
                if (
                    iv_idx < len(merged)
                    and merged[iv_idx][0] <= pos0 < merged[iv_idx][1]
                ):
                    del encoded_insertions[anchor_pos1]

    _tally_contig_stats(
        buf, safe_ref, len(encoded_insertions), stats, ref_sanitized=True
    )
    return buf, encoded_insertions


def _tally_contig_stats(
    buf: bytearray,
    ref_bytes: bytes,
    ins_count: int,
    stats: GvcfToFastaStats,
    *,
    ref_sanitized: bool = False,
) -> None:
    stats.contigs_written += 1
    length = len(buf)
    stats.total_ref_bases += length
    stats.insertion_contigs += ins_count
    if length == 0:
        return

    import numpy as np

    upper_lut, acgt_upper_lut, het_del_ords, het_snv_ords, acgt_anycase_ords = (
        _tally_luts()
    )
    b_arr = np.frombuffer(buf, dtype=np.uint8)
    r_arr = np.frombuffer(ref_bytes, dtype=np.uint8)
    unread = 0
    ref_n = 0
    hom_del = 0
    het_del = 0
    het_snv = 0
    hom_alt = 0
    called_ref = 0

    # Process in L3-cache chunks with zero full-contig copies.
    # For sanitized reference bytes (ACGTN only), every non-'N' position where
    # buf == ref is guaranteed hom-ref (ACGT), so only the ~0.15% differing
    # positions need byte-class histogramming.
    for start in range(0, length, _TALLY_CHUNK_BASES):
        end = min(length, start + _TALLY_CHUNK_BASES)
        b_chunk = b_arr[start:end]
        r_chunk = r_arr[start:end]
        chunk_len = end - start

        is_n = b_chunk == _N_ORD
        is_ref_n = r_chunk == _N_ORD if ref_sanitized else ~acgt_upper_lut[r_chunk]
        n_buf_n = int(np.count_nonzero(is_n))
        n_ref_n = int(np.count_nonzero(is_n & is_ref_n))
        n_unread = n_buf_n - n_ref_n
        ref_n += n_ref_n
        unread += n_unread

        if ref_sanitized:
            diff_mask = (b_chunk != r_chunk) & (~is_n)
        else:
            diff_mask = ((b_chunk != r_chunk) | (~acgt_upper_lut[r_chunk])) & (~is_n)
        diff_idx = np.flatnonzero(diff_mask)
        n_diff = len(diff_idx)
        called_ref += chunk_len - n_buf_n - n_diff

        if n_diff:
            sub_b = b_chunk[diff_idx]
            sub_r = r_chunk[diff_idx]
            sub_counts = np.bincount(sub_b, minlength=256)
            hom_del += int(sub_counts[_DASH_ORD]) + int(sub_counts[_EQ_ORD])
            het_del += int(sub_counts[het_del_ords].sum())
            het_snv += int(sub_counts[het_snv_ords].sum())
            sub_acgt = int(sub_counts[acgt_anycase_ords].sum())
            sub_u = upper_lut[sub_b]
            sub_hom_alt = int(
                np.count_nonzero((sub_u != sub_r) & acgt_upper_lut[sub_u])
            )
            hom_alt += sub_hom_alt
            called_ref += sub_acgt - sub_hom_alt

    stats.unread_bases += unread
    stats.ref_n_bases += ref_n
    stats.called_hom_del_bases += hom_del
    stats.called_het_del_bases += het_del
    stats.called_het_snvs += het_snv
    stats.called_hom_alt_snvs += hom_alt
    stats.called_ref_bases += called_ref


def _write_contig(
    output_stream: IO[str] | BfaWriter,
    header_line: str,
    seq_data: bytes | bytearray | str,
) -> None:
    if isinstance(output_stream, BfaWriter):
        output_stream.write_contig_ascii(header_line, seq_data)
    else:
        output_stream.write(header_line + "\n")
        write_wrapped_sequence(output_stream, seq_data)


def gvcf_to_consensus_fasta(
    vcf_path: str,
    ref_path: str,
    output_stream: IO[str] | BfaWriter,
    *,
    sample: str | None = None,
    sample_label: str = "sample",
    reference_code: str | None = None,
    region: str | None = None,
    uncalled: str = "n",
    include_filtered: bool = False,
    min_dp: int = 0,
    min_gq: int = 0,
    mask_bed: str | None = None,
    metadata: Mapping[str, str] | None = None,
    omit_contigs: Collection[str] | None = None,
    sample_sex: str | None = None,
) -> GvcfToFastaStats:
    """Transform a gVCF/VCF + reference FASTA into a consensus multi-FASTA (``.cfa`` or ``.bfa``).

    Writes all reference contigs first (each with ``[LN=...] [M5=...]``, and
    assembly metadata on the first sequence), followed by all insertion contigs
    (``><chrom>_<pos> [LN=...] [anchor=<chrom>:<pos>]``) in genomic order.
    """
    stats = GvcfToFastaStats()
    format_tags = detect_format_tags(vcf_path)
    vcf_contigs = vcf_index_chromosomes(vcf_path)
    first_meta = default_fasta_metadata(sample_label, reference_code, metadata)
    all_insertions: list[
        tuple[str, int, str, tuple[str, str] | None, tuple[str, str] | None]
    ] = []

    if region:
        ref_lengths = reference_contig_lengths(ref_path)
        raw_contig, start1, end1 = parse_region_spec(
            region, known_contigs=set(ref_lengths)
        )
        contig = match_chromosome_name(raw_contig, ref_lengths) or raw_contig
        if end1 is not None:
            span = f"{start1}-{end1}"
            norm_region = f"{contig}:{span}"
        elif start1 > 1:
            contig_len = ref_lengths.get(contig)
            span = f"{start1}-{contig_len}" if contig_len else f"{start1}-"
            norm_region = f"{contig}:{span}"
        else:
            span = ""
            norm_region = contig
        header_name, ref_bytes = fetch_reference_region(ref_path, norm_region)
        region_start0 = start1 - 1
        vcf_contig = match_chromosome_name(
            contig, vcf_contigs, length=ref_lengths.get(contig)
        )
        vcf_region = format_bcftools_region(vcf_contig, span) if vcf_contig else None
        records = (
            query_vcf_records(vcf_path, sample, format_tags, region=vcf_region)
            if vcf_region
            else iter(())
        )
        mask_map = (
            read_mask_bed(mask_bed, {contig: ref_lengths.get(contig)})
            if mask_bed
            else {}
        )
        contig_len = ref_lengths.get(contig, region_start0 + len(ref_bytes))
        haploid_intervals, effective_masks = _contig_ploidy_and_masks(
            contig,
            contig_len,
            ref_lengths=ref_lengths,
            reference_code=reference_code,
            sample_sex=sample_sex,
            base_mask_intervals=mask_map.get(contig),
        )
        buf, ins_map = _apply_records_to_contig(
            contig,
            ref_bytes,
            records,
            region_start0=region_start0,
            uncalled=uncalled,
            include_filtered=include_filtered,
            min_dp=min_dp,
            min_gq=min_gq,
            mask_intervals=effective_masks,
            stats=stats,
            haploid_intervals=haploid_intervals,
        )
        md5 = hashlib.md5(ref_bytes).hexdigest()
        reg_meta = dict(first_meta)
        if span:
            reg_meta["region"] = header_name
        _write_contig(
            output_stream,
            format_ref_header(header_name, len(ref_bytes), md5, metadata=reg_meta),
            buf,
        )
        for pos1, (ins_seq, alleles_meta, anchor_meta) in ins_map.items():
            all_insertions.append((contig, pos1, ins_seq, alleles_meta, anchor_meta))
    else:
        # Collect reference contig names to map VCF contigs and BED masks.
        fai_path = Path(ref_path + ".fai")
        if not fai_path.is_file():
            from wgsextract_cli.core.fasta_index import build_fasta_indexes

            with indexed_fasta_read(ref_path):
                build_fasta_indexes(ref_path)
        with reference_read(fai_path):
            ref_contigs = {
                fields[0]: int(fields[1])
                for line in fai_path.read_text(encoding="utf-8").splitlines()
                if (fields := line.split("\t"))[0].strip()
            }
        ref_to_vcf: dict[str, str] = {}
        skipped_vcf: list[str] = []
        for vc in vcf_contigs:
            matched = match_chromosome_name(vc, ref_contigs)
            if matched:
                ref_to_vcf[matched] = vc
            else:
                skipped_vcf.append(vc)
        if not ref_to_vcf and vcf_contigs:
            raise WGSExtractError("None of the VCF's contigs are in the reference.")
        if skipped_vcf:
            warn(
                "contigs_skipped",
                f"Skipping {len(skipped_vcf)} VCF contig(s) not in the reference: "
                + ", ".join(sorted(skipped_vcf)[:10])
                + (" ..." if len(skipped_vcf) > 10 else ""),
                count=len(skipped_vcf),
            )
        mask_map = read_mask_bed(mask_bed, ref_contigs) if mask_bed else {}

        # Stream the reference FASTA sequentially, writing only contigs that have
        # called records in the source file and are not explicitly omitted.
        omitted = set(omit_contigs or ())
        is_first = True
        for ref_chrom, ref_bytes in iter_reference_fasta(ref_path):
            if ref_chrom in omitted:
                logging.info("Omitting %s from consensus FASTA.", ref_chrom)
                continue
            vcf_chrom = ref_to_vcf.get(ref_chrom)
            if not vcf_chrom:
                continue
            rec_iter = query_vcf_records(
                vcf_path,
                sample,
                format_tags,
                region=format_bcftools_region(vcf_chrom),
            )
            first_rec = next(rec_iter, None)
            if first_rec is None:
                continue
            contig_stats = GvcfToFastaStats()
            haploid_intervals, effective_masks = _contig_ploidy_and_masks(
                ref_chrom,
                len(ref_bytes),
                ref_lengths=ref_contigs,
                reference_code=reference_code,
                sample_sex=sample_sex,
                base_mask_intervals=mask_map.get(ref_chrom),
            )
            buf, ins_map = _apply_records_to_contig(
                ref_chrom,
                ref_bytes,
                itertools.chain((first_rec,), rec_iter),
                region_start0=0,
                uncalled=uncalled,
                include_filtered=include_filtered,
                min_dp=min_dp,
                min_gq=min_gq,
                mask_intervals=effective_masks,
                stats=contig_stats,
                haploid_intervals=haploid_intervals,
            )
            if contig_stats.records_applied == 0:
                stats.records_filtered += contig_stats.records_filtered
                stats.warnings.extend(contig_stats.warnings)
                continue
            stats.merge(contig_stats)
            md5 = hashlib.md5(ref_bytes).hexdigest()
            _write_contig(
                output_stream,
                format_ref_header(
                    ref_chrom,
                    len(ref_bytes),
                    md5,
                    metadata=first_meta if is_first else None,
                ),
                buf,
            )
            is_first = False
            for pos1, (ins_seq, alleles_meta, anchor_meta) in ins_map.items():
                all_insertions.append(
                    (ref_chrom, pos1, ins_seq, alleles_meta, anchor_meta)
                )

    # Write all insertion contigs after all reference contigs, per specification.
    for ins_chrom, pos1, ins_seq, alleles_meta, anchor_meta in all_insertions:
        _write_contig(
            output_stream,
            format_insertion_header(
                ins_chrom,
                pos1,
                len(ins_seq),
                alleles=alleles_meta,
                anchor_alleles=anchor_meta,
            ),
            ins_seq,
        )

    logging.info(
        "Wrote consensus FASTA: %d contig(s), %d insertion contig(s), %d record(s).",
        stats.contigs_written,
        stats.insertion_contigs,
        stats.records_applied,
    )
    return stats
