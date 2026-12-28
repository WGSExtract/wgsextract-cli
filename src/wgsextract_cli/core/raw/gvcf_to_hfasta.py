"""Stream a gVCF/VCF or cFASTA into a single-contig guaranteed-haploid consensus FASTA (``.cfa``).

Designed for guaranteed-haploid targets (**chrM / mtDNA** and **chrY**):

- Preserves exact 1:1 reference coordinates on the main contig using strictly
  haploid symbols: ``A``, ``C``, ``G``, ``T``, ``-`` (deletion), ``N`` (unread /
  uncalled), and lowercase ``a``, ``c``, ``g``, ``t`` solely to flag an
  insertion immediately after that 1-based reference position.
- Trailing insertion contigs ``><chrom>_<pos> [LN=...] [anchor=<chrom>:<pos>]``
  store strictly haploid uppercase ``ACGT`` inserted bases without diploid
  IUPAC ambiguity (``RYSWKM`` / ``BDHV``) overhead.
- For **chrY**, pseudoautosomal regions (PAR1 and PAR2) are always masked to
  ``N`` regardless of whether the reference FASTA is PAR-masked.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from wgsextract_cli.core.chromosomes import (
    accession_chromosome,
    different_assemblies,
    is_chm13_mitochondrion,
    of_another_assembly,
)
from wgsextract_cli.core.par_regions import y_par_mask_intervals_0based
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_confidence import SYMBOLIC_REFERENCE_ALTS
from wgsextract_cli.core.variant_files import (
    get_bam_header,
    match_chromosome_name,
    not_the_accession,
    vcf_index_chromosomes,
)

from ._io import (
    InsertionContig,
    detect_format_tags,
    fetch_reference_region,
    format_bcftools_region,
    merge_intervals,
    query_vcf_records,
    read_mask_bed,
    reference_contig_lengths,
    write_wrapped_sequence,
)
from .consensus_codes import (
    CANONICAL_BASES,
    HAPLOID_FASTA_FORMAT_VERSION,
    HAPLOID_INSERTION_FLAG_UPPER,
    INSERTION_FLAG_LOWER,
    align_allele_to_ref,
    decode_insertion_seq,
    format_insertion_header,
    format_ref_header,
    normalize_allele_char,
)
from .consensus_codes import (
    decode_consensus_base as decode_diploid_base,
)
from .consensus_codes import (
    encode_consensus_pair as encode_diploid_pair,
)
from .gvcf_to_fasta import (
    _init_contig_buffer,
    _mask_span_unread,
    _resolve_allele,
    _sanitize_ref_for_consensus,
    _split_gt,
    _validate_ref_bases,
)
from .reader import ConsensusFastaReader

_GVCF_SYMBOLIC_ALTS = frozenset({".", *SYMBOLIC_REFERENCE_ALTS})
_HAPLOID_ALLELE_CHARS = frozenset({"A", "C", "G", "T", "-"})
_N_ORD = ord("N")
_DASH_ORD = ord("-")
_HAPLOID_TARGETS: dict[str, tuple[str, tuple[str, ...]]] = {
    "mt": ("chrM", ("chrM", "MT", "M")),
    "y": ("chrY", ("chrY", "Y")),
}
_MIN_HUMAN_CHRY_PAR_LENGTH = 1_000_000


def _resolve_chry_par_masks(
    y_length: int,
    *,
    contig_lengths: Mapping[str, int] | None = None,
    reference_code: str | None = None,
) -> list[tuple[int, int]]:
    """Return 0-based half-open chrY PAR1/PAR2 mask intervals for a chrY contig.

    For human-scale chrY contigs (>= 1 Mb), refuses unknown builds so Y PAR
    regions are never emitted unmasked. Small synthetic test contigs without a
    recognized build return an empty list.
    """
    par_masks = y_par_mask_intervals_0based(
        y_length,
        contig_lengths=contig_lengths,
        reference_code=reference_code,
    )
    if par_masks is None:
        if y_length >= _MIN_HUMAN_CHRY_PAR_LENGTH:
            raise WGSExtractError(
                f"Cannot mask chrY PAR1/PAR2 for unknown reference build "
                f"(chrY length {y_length:,} bp). Use a recognized human "
                "reference (NCBI36, GRCh37, GRCh38, or T2T-CHM13v2.0)."
            )
        return []
    return par_masks


@dataclass
class GvcfToHfastaStats:
    """Summary counters collected during guaranteed-haploid ``.hfna`` creation."""

    target: str = ""
    contig: str = ""
    contigs_written: int = 0
    total_ref_bases: int = 0
    called_bases: int = 0
    called_ref_bases: int = 0
    called_alt_snvs: int = 0
    called_del_bases: int = 0
    insertion_contigs: int = 0
    conflicting_insertions: int = 0
    unread_bases: int = 0
    het_sites_resolved: int = 0
    records_applied: int = 0
    records_filtered: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_metrics(self) -> dict[str, str | int]:
        return {
            "target": self.target,
            "contig": self.contig,
            "contigs_written": self.contigs_written,
            "total_ref_bases": self.total_ref_bases,
            "called_bases": self.called_bases,
            "called_ref_bases": self.called_ref_bases,
            "called_alt_snvs": self.called_alt_snvs,
            "called_del_bases": self.called_del_bases,
            "insertion_contigs": self.insertion_contigs,
            "conflicting_insertions": self.conflicting_insertions,
            "unread_bases": self.unread_bases,
            "het_sites_resolved": self.het_sites_resolved,
            "records_applied": self.records_applied,
            "records_filtered": self.records_filtered,
        }


def canonical_haploid_target(target: str) -> str:
    """Return canonical target key (``'mt'`` or ``'y'``)."""
    key = target.strip().lower()
    if key in ("mt", "chrm", "m", "mtdna"):
        return "mt"
    if key in ("y", "chry"):
        return "y"
    raise WGSExtractError(
        f"Unsupported haploid target {target!r}; expected 'mt' (chrM) or 'y' (chrY)."
    )


def target_display_name(target: str) -> str:
    """Canonical display contig label (``'chrM'`` or ``'chrY'``)."""
    return _HAPLOID_TARGETS[canonical_haploid_target(target)][0]


def resolve_haploid_target_contig(target: str, contigs: Iterable[str]) -> str | None:
    """Match ``target`` (``'mt'`` or ``'y'``) against available contig names."""
    contig_list = list(contigs)
    _, aliases = _HAPLOID_TARGETS[canonical_haploid_target(target)]
    for alias in aliases:
        matched = match_chromosome_name(alias, contig_list)
        if matched is not None:
            return matched
    return None


def default_hfasta_metadata(
    sample_label: str,
    target: str,
    reference_code: str | None = None,
    extra: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Assemble first-contig GenBank-style metadata tags for ``.hfna``."""
    meta: dict[str, str] = {}
    if sample_label:
        meta["name"] = sample_label
    if reference_code:
        meta["reference"] = reference_code
    meta["assembly_date"] = datetime.now(UTC).strftime("%Y-%m-%d")
    meta["assembly_type"] = "haploid"
    meta["target"] = target_display_name(target)
    meta["format"] = HAPLOID_FASTA_FORMAT_VERSION
    if extra:
        for key, value in extra.items():
            if value:
                meta[key] = value
    return meta


def _tally_haploid_stats(
    buf: bytearray,
    safe_ref: bytes | None,
    ins_count: int,
    stats: GvcfToHfastaStats,
) -> None:
    stats.contigs_written += 1
    length = len(buf)
    stats.total_ref_bases += length
    stats.insertion_contigs += ins_count
    if length == 0:
        return
    unread = buf.count(_N_ORD)
    dels = buf.count(_DASH_ORD)
    called = length - unread
    stats.unread_bases += unread
    stats.called_del_bases += dels
    stats.called_bases += called
    if safe_ref is not None and len(safe_ref) == length:
        ref_matches = 0
        alt_snvs = 0
        for b_ord, r_ord in zip(buf, safe_ref, strict=True):
            if b_ord == _N_ORD or b_ord == _DASH_ORD:
                continue
            bu = b_ord - 32 if 97 <= b_ord <= 122 else b_ord
            if bu == r_ord and r_ord != _N_ORD:
                ref_matches += 1
            else:
                alt_snvs += 1
        stats.called_ref_bases += ref_matches
        stats.called_alt_snvs += alt_snvs
    else:
        stats.called_ref_bases += called - dels


def _apply_haploid_records(
    ref_bytes: bytes,
    records: Iterable[
        tuple[str, int, int, str, str, str, str, int | None, int | None, int | None]
    ],
    *,
    uncalled: str,
    include_filtered: bool,
    min_dp: int,
    min_gq: int,
    het_policy: str,
    mask_intervals: list[tuple[int, int]] | None,
    stats: GvcfToHfastaStats,
) -> tuple[bytearray, dict[int, str]]:
    """Apply VCF/gVCF records to one guaranteed-haploid contig."""
    length = len(ref_bytes)
    safe_ref = _sanitize_ref_for_consensus(ref_bytes)
    buf = _init_contig_buffer(ref_bytes, uncalled)
    raw_insertions: dict[int, str] = {}
    conflicting_insertions: set[int] = set()
    variant_end0 = 0

    for _chrom, pos1, end1, ref_allele, alt_str, flt, gt, dp, min_dp_val, gq in records:
        rec_start0 = pos1 - 1
        rec_end0 = max(end1, pos1 + len(ref_allele) - 1)
        if rec_end0 <= 0 or rec_start0 >= length:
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
            _mask_span_unread(buf, max(rec_start0, variant_end0), rec_end0, 0, length)
            stats.records_filtered += 1
            continue

        tokens = _split_gt(gt)
        if tokens is None or any(tok == "." for tok in tokens):
            _mask_span_unread(buf, max(rec_start0, variant_end0), rec_end0, 0, length)
            stats.records_applied += 1
            continue

        if is_ref_block:
            _validate_ref_bases(
                _chrom, rec_start0, ref_allele.upper(), ref_bytes, 0, length
            )
            lo = max(rec_start0, variant_end0)
            hi = min(rec_end0, length)
            if lo < hi:
                buf[lo:hi] = safe_ref[lo:hi]
            stats.records_applied += 1
            continue

        if len(tokens) == 1:
            idx = int(tokens[0])
        elif len(tokens) == 2:
            idx1, idx2 = int(tokens[0]), int(tokens[1])
            if idx1 == idx2:
                idx = idx1
            else:
                stats.het_sites_resolved += 1
                if het_policy == "n":
                    _mask_span_unread(
                        buf, max(rec_start0, variant_end0), rec_end0, 0, length
                    )
                    stats.records_applied += 1
                    continue
                idx = idx1 if idx1 != 0 else idx2
        else:
            _mask_span_unread(buf, max(rec_start0, variant_end0), rec_end0, 0, length)
            stats.records_applied += 1
            continue

        allele = _resolve_allele(idx, ref_allele, alts)
        if allele is None or allele in _GVCF_SYMBOLIC_ALTS:
            _mask_span_unread(buf, max(rec_start0, variant_end0), rec_end0, 0, length)
            stats.records_applied += 1
            continue

        ref_u = ref_allele.upper()
        _validate_ref_bases(_chrom, rec_start0, ref_u, ref_bytes, 0, length)

        if allele == "<DEL>":
            span_end = min(max(end1, rec_start0 + len(ref_u)), length)
            for abs_i in range(max(rec_start0, 0), span_end):
                offset = abs_i - rec_start0
                if offset == 0:
                    ch = normalize_allele_char(ref_u[0])
                    buf[abs_i] = ord(ch) if ch in CANONICAL_BASES else _N_ORD
                else:
                    buf[abs_i] = _DASH_ORD
            variant_end0 = max(variant_end0, span_end)
            stats.records_applied += 1
            continue

        if allele.startswith("<") and allele.endswith(">"):
            _mask_span_unread(buf, max(rec_start0, variant_end0), rec_end0, 0, length)
            stats.records_filtered += 1
            continue

        slots, ins = align_allele_to_ref(ref_u, allele)
        pure_insertion = ins is not None and slots == list(ref_u)

        for offset, raw_base in enumerate(slots):
            abs_i = rec_start0 + offset
            if not (0 <= abs_i < length):
                continue
            ref_ch = chr(safe_ref[abs_i])
            base = normalize_allele_char(raw_base)
            code = base if base in ("A", "C", "G", "T", "-") else "N"
            if (
                pure_insertion
                and abs_i < variant_end0
                and chr(buf[abs_i]).upper() not in (ref_ch, "N")
            ):
                continue
            if abs_i < variant_end0 and buf[abs_i] == _DASH_ORD and code != "-":
                buf[abs_i] = _N_ORD
                continue
            buf[abs_i] = ord(code)

        if ins is not None:
            off, ins_seq = ins
            anchor_pos1 = pos1 + off
            if 1 <= anchor_pos1 <= length:
                ins_norm = ins_seq.upper().replace("U", "T")
                if anchor_pos1 in conflicting_insertions:
                    pass
                elif anchor_pos1 in raw_insertions:
                    if raw_insertions[anchor_pos1] != ins_norm:
                        del raw_insertions[anchor_pos1]
                        conflicting_insertions.add(anchor_pos1)
                else:
                    raw_insertions[anchor_pos1] = ins_norm

        variant_end0 = max(variant_end0, rec_start0 + len(ref_u))
        stats.records_applied += 1

    if mask_intervals:
        for start0, end0 in mask_intervals:
            _mask_span_unread(buf, start0, end0, 0, length)
        if raw_insertions or conflicting_insertions:
            merged = merge_intervals(mask_intervals)
            iv_idx = 0
            for anchor_pos1 in sorted(raw_insertions.keys() | conflicting_insertions):
                pos0 = anchor_pos1 - 1
                while iv_idx < len(merged) and merged[iv_idx][1] <= pos0:
                    iv_idx += 1
                if (
                    iv_idx < len(merged)
                    and merged[iv_idx][0] <= pos0 < merged[iv_idx][1]
                ):
                    raw_insertions.pop(anchor_pos1, None)
                    conflicting_insertions.discard(anchor_pos1)

    for anchor_pos1 in sorted(conflicting_insertions):
        buf[anchor_pos1 - 1] = _N_ORD
        stats.conflicting_insertions += 1
        warn(
            "conflicting_insertion_dropped",
            f"Conflicting insertions at position {anchor_pos1} could not be "
            "resolved on a haploid contig and were marked unread.",
        )
        stats.warnings.append(f"conflicting_insertion_dropped:{anchor_pos1}")

    encoded_insertions: dict[int, str] = {}
    for anchor_pos1 in sorted(raw_insertions):
        ins_seq = raw_insertions[anchor_pos1]
        if not ins_seq:
            continue
        local_idx = anchor_pos1 - 1
        if any(ch not in CANONICAL_BASES for ch in ins_seq):
            buf[local_idx] = _N_ORD
            warn(
                "undetermined_insertion_dropped",
                f"Insertion at position {anchor_pos1} contains undetermined bases and was marked unread.",
            )
            stats.warnings.append(f"undetermined_insertion_dropped:{anchor_pos1}")
            continue
        anchor_ch = chr(buf[local_idx])
        if anchor_ch.upper() in HAPLOID_INSERTION_FLAG_UPPER:
            buf[local_idx] = ord(anchor_ch.lower())
            encoded_insertions[anchor_pos1] = ins_seq
        else:
            warn(
                "unanchored_insertion_dropped",
                f"Insertion at position {anchor_pos1} could not be anchored on '{anchor_ch}' and was dropped.",
            )
            stats.warnings.append(f"unanchored_insertion_dropped:{anchor_pos1}")

    _tally_haploid_stats(buf, safe_ref, len(encoded_insertions), stats)
    return buf, encoded_insertions


def gvcf_to_haploid_fasta(
    vcf_path: str,
    ref_path: str,
    output_stream: IO[str],
    *,
    target: str,
    sample: str | None = None,
    sample_label: str = "sample",
    reference_code: str | None = None,
    uncalled: str = "n",
    include_filtered: bool = False,
    min_dp: int = 0,
    min_gq: int = 0,
    het_policy: str = "n",
    mask_bed: str | None = None,
    metadata: Mapping[str, str] | None = None,
) -> GvcfToHfastaStats:
    """Build a single-contig guaranteed-haploid ``.hfna`` for ``target`` (``mt`` or ``y``)."""
    canon_target = canonical_haploid_target(target)
    ref_lengths = reference_contig_lengths(ref_path)
    ref_contig = resolve_haploid_target_contig(canon_target, ref_lengths)
    if ref_contig is None:
        raise WGSExtractError(
            f"Target contig {target_display_name(canon_target)} was not found in "
            f"reference FASTA {Path(ref_path).name}."
        )

    stats = GvcfToHfastaStats(target=canon_target, contig=ref_contig)
    format_tags = detect_format_tags(vcf_path)
    vcf_contigs = vcf_index_chromosomes(vcf_path)
    vcf_contig = resolve_haploid_target_contig(canon_target, vcf_contigs)
    if vcf_contig is None:
        vcf_contig = match_chromosome_name(ref_contig, vcf_contigs)
    other = vcf_contig
    if other is None and canon_target == "mt":
        other = next((c for c in vcf_contigs if is_chm13_mitochondrion(c)), None)
    if other and (
        vcf_contig is None
        or different_assemblies(ref_contig, other)
        or of_another_assembly(other, ref_contig, ref_lengths)
        or (
            accession_chromosome(ref_contig)
            and not_the_accession(get_bam_header(vcf_path), other, ref_contig)
        )
    ):
        raise WGSExtractError(
            f"Reference mismatch: the VCF's {other} isn't known to be the "
            f"same sequence as {ref_contig} in reference FASTA {Path(ref_path).name}."
        )

    header_name, ref_bytes = fetch_reference_region(ref_path, ref_contig)
    records = (
        query_vcf_records(
            vcf_path,
            sample,
            format_tags,
            region=format_bcftools_region(vcf_contig),
        )
        if vcf_contig
        else iter(())
    )
    mask_map = read_mask_bed(mask_bed, ref_lengths) if mask_bed else {}
    mask_intervals: list[tuple[int, int]] = list(mask_map.get(ref_contig) or ())
    if canon_target == "y":
        mask_intervals.extend(
            _resolve_chry_par_masks(
                len(ref_bytes),
                contig_lengths=ref_lengths,
                reference_code=reference_code,
            )
        )
    buf, ins_map = _apply_haploid_records(
        ref_bytes,
        records,
        uncalled=uncalled,
        include_filtered=include_filtered,
        min_dp=min_dp,
        min_gq=min_gq,
        het_policy=het_policy,
        mask_intervals=mask_intervals or None,
        stats=stats,
    )

    md5 = hashlib.md5(ref_bytes).hexdigest()
    first_meta = default_hfasta_metadata(
        sample_label, canon_target, reference_code, metadata
    )
    output_stream.write(
        format_ref_header(header_name, len(ref_bytes), md5, metadata=first_meta) + "\n"
    )
    write_wrapped_sequence(output_stream, buf)
    for pos1, ins_seq in ins_map.items():
        output_stream.write(
            format_insertion_header(header_name, pos1, len(ins_seq)) + "\n"
        )
        write_wrapped_sequence(output_stream, ins_seq)

    if stats.het_sites_resolved > 0:
        action = "masked to 'N'" if het_policy == "n" else "resolved to ALT"
        warn(
            "haploid_het_calls_resolved",
            f"{stats.het_sites_resolved:,} diploid heterozygous call(s) on "
            f"guaranteed-haploid {header_name} were {action}.",
            count=stats.het_sites_resolved,
        )

    logging.info(
        "Wrote haploid consensus FASTA (%s): %d bp (%d called, %d unread, %d del, %d insertion contig(s)).",
        header_name,
        stats.total_ref_bases,
        stats.called_bases,
        stats.unread_bases,
        stats.called_del_bases,
        stats.insertion_contigs,
    )
    return stats


def cfasta_to_haploid_fasta(
    cfa_path: str | Path,
    output_stream: IO[str],
    *,
    target: str,
    ref_path: str | None = None,
    sample_label: str | None = None,
    reference_code: str | None = None,
    het_policy: str = "n",
    mask_bed: str | None = None,
    metadata: Mapping[str, str] | None = None,
) -> GvcfToHfastaStats:
    """Extract a single guaranteed-haploid contig from a ``.cfa`` into ``.hfna``."""
    canon_target = canonical_haploid_target(target)
    target_label = target_display_name(canon_target)

    contig_name: str | None = None
    seq_str: str | None = None
    ins_map_in: dict[int, InsertionContig] = {}
    md5_tag = ""
    src_sample = ""
    src_ref_code: str | None = None
    src_meta: dict[str, str] = {}
    src_lengths: dict[str, int] = {}

    with ConsensusFastaReader(cfa_path) as reader:
        src_sample = reader.sample
        src_ref_code = reader.reference_code
        src_meta = dict(reader.metadata)
        src_lengths = dict(reader.known_contig_lengths)
        if reader.indexed:
            matched = resolve_haploid_target_contig(canon_target, reader.main_contigs)
            if matched is not None:
                entry = reader.main_contigs[matched]
                sliced = reader.fetch_region(
                    matched, 1, entry.length, include_insertions=True
                )
                contig_name = matched
                seq_str = sliced.sequence
                ins_map_in = dict(sliced.insertions)
                hdr = reader.fetch_header_for_entry(entry)
                md5_tag = hdr.modifiers.get("M5", "")
        if contig_name is None:
            for hdr, seq, ins_dict in reader.iter_contigs():
                if resolve_haploid_target_contig(canon_target, [hdr.name]) is not None:
                    contig_name = hdr.name
                    seq_str = seq
                    ins_map_in = dict(ins_dict)
                    md5_tag = hdr.modifiers.get("M5", "")
                    break

    if contig_name is None or seq_str is None:
        raise WGSExtractError(
            f"{Path(cfa_path).name} has no contig matching {target_label}."
        )

    safe_ref: bytes | None = None
    ref_lengths: dict[str, int] | None = None
    if ref_path:
        ref_lengths = reference_contig_lengths(ref_path)
        ref_contig = resolve_haploid_target_contig(canon_target, ref_lengths)
        if ref_contig is not None:
            _, ref_bytes = fetch_reference_region(ref_path, ref_contig)
            if len(ref_bytes) == len(seq_str):
                ref_md5 = hashlib.md5(ref_bytes).hexdigest()
                if md5_tag and md5_tag.lower() != ref_md5:
                    raise WGSExtractError(
                        f"Contig '{contig_name}' M5 mismatch: header {md5_tag}, "
                        f"reference {ref_md5}."
                    )
                safe_ref = _sanitize_ref_for_consensus(ref_bytes)
                md5_tag = md5_tag or ref_md5

    stats = GvcfToHfastaStats(target=canon_target, contig=contig_name)
    length = len(seq_str)
    buf = bytearray(length)
    encoded_insertions: dict[int, str] = {}

    for idx, ch in enumerate(seq_str):
        pos1 = idx + 1
        has_ins = ch in INSERTION_FLAG_LOWER
        upper = ch.upper()
        if upper == "N":
            buf[idx] = _N_ORD
            continue
        if upper == "-":
            buf[idx] = _DASH_ORD
            continue

        ins_entry = ins_map_in.get(pos1) if has_ins else None
        if ins_entry is not None and ins_entry.anchor_alleles is not None:
            p1, p2 = ins_entry.anchor_alleles
            if encode_diploid_pair(p1[0], p2[0]) != upper:
                raise WGSExtractError(
                    f"Modifier [anchor_alleles={p1},{p2}] at {contig_name}:{pos1} "
                    f"conflicts with anchor base '{ch}'."
                )
            if p1 == p2:
                chosen_pair = p1
            else:
                stats.het_sites_resolved += 1
                if het_policy == "n" or safe_ref is None:
                    buf[idx] = _N_ORD
                    continue
                ref_ch = chr(safe_ref[idx])
                if p1 == ref_ch:
                    chosen_pair = p2
                elif p2 == ref_ch:
                    chosen_pair = p1
                else:
                    chosen_pair = p1
            chosen_base = chosen_pair[0]
            chosen_ins = chosen_pair[1:]
            if chosen_ins:
                if chosen_base in HAPLOID_INSERTION_FLAG_UPPER and all(
                    c in CANONICAL_BASES for c in chosen_ins
                ):
                    buf[idx] = ord(chosen_base.lower())
                    encoded_insertions[pos1] = chosen_ins
                else:
                    buf[idx] = _N_ORD
            elif chosen_base in _HAPLOID_ALLELE_CHARS:
                buf[idx] = ord(chosen_base)
            else:
                buf[idx] = _N_ORD
            continue

        anchor_was_het = False
        if upper in CANONICAL_BASES:
            base_ch = upper
        else:
            # Diploid IUPAC het SNV (RYSWKM) or het deletion (BDHV)
            a1, a2 = decode_diploid_base(upper)
            anchor_was_het = True
            stats.het_sites_resolved += 1
            if het_policy == "n":
                buf[idx] = _N_ORD
                continue
            if safe_ref is not None:
                ref_ch = chr(safe_ref[idx])
                if a1 == ref_ch and a2 in _HAPLOID_ALLELE_CHARS:
                    base_ch = a2
                elif a2 == ref_ch and a1 in _HAPLOID_ALLELE_CHARS:
                    base_ch = a1
                else:
                    base_ch = "N"
            else:
                base_ch = "N"

        if ins_entry is not None and base_ch in HAPLOID_INSERTION_FLAG_UPPER:
            if ins_entry.alleles is not None:
                ins1, ins2 = ins_entry.alleles
            else:
                ins1, ins2 = decode_insertion_seq(ins_entry.seq)
            if ins1 == ins2:
                chosen_ins = ins1
            else:
                if not anchor_was_het:
                    stats.het_sites_resolved += 1
                if het_policy == "n" or anchor_was_het:
                    buf[idx] = _N_ORD
                    continue
                chosen_ins = ins1 or ins2
            if chosen_ins and all(c in CANONICAL_BASES for c in chosen_ins):
                buf[idx] = ord(base_ch.lower())
                encoded_insertions[pos1] = chosen_ins
                continue
        buf[idx] = ord(base_ch)

    mask_intervals: list[tuple[int, int]] = []
    if mask_bed:
        mask_map = read_mask_bed(mask_bed, {contig_name: length})
        mask_intervals.extend(mask_map.get(contig_name) or ())
    if canon_target == "y":
        mask_intervals.extend(
            _resolve_chry_par_masks(
                length,
                contig_lengths=ref_lengths or src_lengths or {contig_name: length},
                reference_code=reference_code or src_ref_code,
            )
        )
    if mask_intervals:
        for start0, end0 in mask_intervals:
            _mask_span_unread(buf, start0, end0, 0, length)
        if encoded_insertions:
            merged = merge_intervals(mask_intervals)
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

    _tally_haploid_stats(buf, safe_ref, len(encoded_insertions), stats)

    extra_meta: dict[str, str] = {}
    for key in ("caller", "uncalled", "min_dp", "min_gq", "include_filtered"):
        if key in src_meta:
            extra_meta[key] = src_meta[key]
    if metadata:
        extra_meta.update({k: v for k, v in metadata.items() if v})

    first_meta = default_hfasta_metadata(
        sample_label or src_sample or "sample",
        canon_target,
        reference_code or src_ref_code,
        extra_meta,
    )
    output_stream.write(
        format_ref_header(contig_name, length, md5_tag, metadata=first_meta) + "\n"
    )
    write_wrapped_sequence(output_stream, buf)
    for pos1, ins_seq in encoded_insertions.items():
        output_stream.write(
            format_insertion_header(contig_name, pos1, len(ins_seq)) + "\n"
        )
        write_wrapped_sequence(output_stream, ins_seq)

    if stats.het_sites_resolved > 0:
        action = "masked to 'N'" if het_policy == "n" else "resolved to ALT"
        warn(
            "haploid_het_calls_resolved",
            f"{stats.het_sites_resolved:,} diploid heterozygous call(s) on "
            f"guaranteed-haploid {contig_name} were {action}.",
            count=stats.het_sites_resolved,
        )

    return stats
