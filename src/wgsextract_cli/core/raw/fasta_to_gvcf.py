"""Stream a diploid consensus multi-FASTA back into a standard gVCF."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO

from wgsextract_cli.core.results import warn
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import open_text_maybe_gz
from .diploid_codes import (
    CANONICAL_BASES,
    DELETION_CHARS,
    DIPLOID_FASTA_FORMAT_VERSION,
    INSERTION_FLAG_LOWER,
    INSERTION_FLAG_UPPER,
    MICROARRAY_INDEL_CODES,
    FastaHeader,
    align_allele_to_ref,
    decode_diploid_base,
    decode_insertion_seq,
    encode_diploid_pair,
    encode_insertion_pair,
    parse_fasta_header,
    parse_insertion_anchor,
)

_MAX_SPAN_HET_SEARCH = 10


@dataclass(frozen=True)
class _InsertionContig:
    """Validated insertion contig sequence and optional explicit allele pair."""

    seq: str
    alleles: tuple[str, str] | None = None


@dataclass
class FastaToGvcfStats:
    """Summary counters collected during diploid consensus FASTA -> gVCF conversion."""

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


def _reference_contig_lengths(ref_path: str) -> dict[str, int]:
    fai = Path(ref_path + ".fai")
    if not fai.is_file():
        run_command(["samtools", "faidx", ref_path], capture_output=True)
    lengths: dict[str, int] = {}
    for line in fai.read_text(encoding="utf-8").splitlines():
        if line.strip():
            parts = line.split("\t")
            lengths[parts[0]] = int(parts[1])
    return lengths


def _fetch_ref_seq(ref_path: str, target: str) -> str:
    proc = run_command(["samtools", "faidx", ref_path, target], capture_output=True)
    lines = proc.stdout.splitlines()
    if not lines or not lines[0].startswith(">"):
        raise WGSExtractError(f"Could not fetch '{target}' from reference {ref_path}.")
    return "".join(line.strip() for line in lines[1:]).upper()


def _parse_region_header(name: str) -> tuple[str, int, int | None]:
    """Split ``chr1:100-500`` -> ``('chr1', 100, 500)``, or ``chr1`` -> ``('chr1', 1, None)``."""
    chrom, sep, span = name.partition(":")
    if not sep:
        return chrom, 1, None
    start_s, _, end_s = span.replace(",", "").partition("-")
    return chrom, int(start_s or "1"), int(end_s) if end_s else None


def _parse_declared_ln(header: FastaHeader, actual_len: int, *, kind: str) -> None:
    declared = header.modifiers.get("LN")
    if declared is None:
        return
    try:
        expected = int(declared)
    except ValueError as exc:
        raise WGSExtractError(
            f"Invalid LN modifier {declared!r} on {kind} '{header.name}'."
        ) from exc
    if expected != actual_len:
        raise WGSExtractError(
            f"Length mismatch on {kind} '{header.name}': "
            f"header declares LN={expected}, sequence has {actual_len} bp."
        )


def _finalize_insertion(
    anchor: tuple[str, int],
    header: FastaHeader,
    chunks: list[str],
    insertions: dict[tuple[str, int], _InsertionContig],
) -> None:
    seq = "".join(chunks)
    _parse_declared_ln(header, len(seq), kind="insertion contig")
    alleles: tuple[str, str] | None = None
    if raw_alleles := header.modifiers.get("alleles"):
        parts = raw_alleles.split(",")
        if len(parts) != 2:
            raise WGSExtractError(
                f"Malformed [alleles={raw_alleles}] on insertion contig '{header.name}'."
            )
        a1, a2 = parts[0].strip().upper(), parts[1].strip().upper()
        if encode_insertion_pair(a1, a2) != seq:
            raise WGSExtractError(
                f"Modifier [alleles={raw_alleles}] on insertion contig '{header.name}' "
                f"does not match sequence '{seq}'."
            )
        # Keep the longer allele first so haplotype assembly aligns consistently.
        alleles = (a1, a2) if len(a1) >= len(a2) else (a2, a1)
    insertions[anchor] = _InsertionContig(seq=seq, alleles=alleles)


def _scan_insertions_and_metadata(
    fasta_path: str, ref_contig_names: set[str]
) -> tuple[dict[tuple[str, int], _InsertionContig], dict[str, str], list[FastaHeader]]:
    """Pass 1: collect insertion contigs and headers without storing chromosome bases."""
    insertions: dict[tuple[str, int], _InsertionContig] = {}
    first_metadata: dict[str, str] = {}
    main_headers: list[FastaHeader] = []
    known_names = set(ref_contig_names)
    active_ins: tuple[tuple[str, int], FastaHeader] | None = None
    chunks: list[str] = []

    with open_text_maybe_gz(fasta_path) as handle:
        for line in handle:
            if line.startswith(">"):
                if active_ins is not None:
                    _finalize_insertion(
                        active_ins[0], active_ins[1], chunks, insertions
                    )
                    active_ins = None
                    chunks = []
                header = parse_fasta_header(line)
                if not first_metadata and not main_headers:
                    first_metadata = dict(header.modifiers)
                anchor = parse_insertion_anchor(header, known_names)
                if anchor is not None:
                    active_ins = (anchor, header)
                    chunks = []
                else:
                    base_chrom, _, _ = _parse_region_header(header.name)
                    known_names.add(base_chrom)
                    known_names.add(header.name)
                    main_headers.append(header)
            elif active_ins is not None:
                stripped = line.strip()
                if stripped:
                    chunks.append(stripped)
        if active_ins is not None:
            _finalize_insertion(active_ins[0], active_ins[1], chunks, insertions)

    return insertions, first_metadata, main_headers


def _iter_main_sequences(
    fasta_path: str, ref_contig_names: set[str]
) -> Iterator[tuple[FastaHeader, str]]:
    """Pass 2: yield ``(header, sequence)`` for each non-insertion contig."""
    known_names = set(ref_contig_names)
    current_header: FastaHeader | None = None
    chunks: list[str] = []

    with open_text_maybe_gz(fasta_path) as handle:
        for line in handle:
            if line.startswith(">"):
                if current_header is not None:
                    yield current_header, "".join(chunks)
                    current_header = None
                    chunks = []
                header = parse_fasta_header(line)
                if parse_insertion_anchor(header, known_names) is None:
                    base_chrom, _, _ = _parse_region_header(header.name)
                    known_names.add(base_chrom)
                    known_names.add(header.name)
                    current_header = header
                    chunks = []
            elif current_header is not None:
                stripped = line.strip()
                if stripped:
                    chunks.append(stripped)
        if current_header is not None:
            yield current_header, "".join(chunks)


def _format_variant_record(
    chrom: str,
    pos1: int,
    ref_allele: str,
    hap1: str,
    hap2: str,
    *,
    haploid: bool,
    stats: FastaToGvcfStats,
) -> str | None:
    """Format one VCF variant record from reconstructed diploid haplotypes."""
    ref_u = ref_allele.upper()
    h1 = hap1.upper()
    h2 = hap2.upper()
    if h1 == ref_u and h2 == ref_u:
        return None

    if haploid:
        alt = h1 if h1 != ref_u else h2
        if alt == ref_u:
            return None
        alts = [alt, "<NON_REF>"]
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
        encode_diploid_pair(slots1[k], slots2[k], ref_base=ref_slice[k])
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
        if code and chars[offset].upper() in INSERTION_FLAG_UPPER:
            chars[offset] = chars[offset].lower()
            ins_map[span_start_pos1 + offset] = code
    return "".join(chars), ins_map


def _reconstruct_span(
    chrom: str,
    ref_seq: str,
    cons_seq: str,
    span_start: int,
    span_end: int,
    region_start1: int,
    insertions: dict[tuple[str, int], _InsertionContig],
    consumed: set[tuple[str, int]],
    stats: FastaToGvcfStats,
) -> tuple[str, str]:
    """Reconstruct ``(hap1, hap2)`` across 0-based inclusive ``[span_start, span_end]``.

    Verifies that the reconstructed alleles re-encode identically to the input
    consensus slice and insertion contigs; when heterozygous allele ordering
    affects indel alignment (e.g. ``GARBT`` over ``GACGT``), searches valid
    pairings so genotypes never shift between reference positions.
    """
    ref_slice = ref_seq[span_start : span_end + 1]
    span_start_pos1 = region_start1 + span_start
    slots: list[tuple[str, str, str, str]] = []
    expected_cons: list[str] = []
    expected_ins: dict[int, str] = {}

    for idx in range(span_start, span_end + 1):
        ch = cons_seq[idx]
        pos1 = region_start1 + idx
        ref_b = ref_seq[idx]
        if ch in (".", "N", "n"):
            raise WGSExtractError(
                f"Cannot anchor deletion across unread position {chrom}:{pos1} "
                "without fabricating a reference call."
            )
        a1, a2 = decode_diploid_base(ch)
        has_ins = ch in INSERTION_FLAG_LOWER
        ins1 = ins2 = ""
        if has_ins:
            key = (chrom, pos1)
            ins_entry = insertions.get(key)
            if ins_entry is None:
                warn(
                    "missing_insertion_contig",
                    f"Lowercase insertion flag at {chrom}:{pos1} has no matching insertion contig.",
                )
                stats.warnings.append(f"missing_insertion_contig:{chrom}:{pos1}")
                expected_cons.append(ch.upper())
            else:
                consumed.add(key)
                stats.insertions_consumed += 1
                expected_cons.append(ch)
                expected_ins[pos1] = ins_entry.seq
                if ins_entry.alleles is not None:
                    ins1, ins2 = ins_entry.alleles
                else:
                    ins1, ins2 = decode_insertion_seq(ins_entry.seq)
        else:
            expected_cons.append(ch)

        if ins1 and not ins2 and a1 != a2 and a1 == ref_b and a2 != "-":
            a1, a2 = a2, a1
        slots.append((a1, a2, ins1, ins2))

    def _assemble(flip_mask: int, het_indices: list[int]) -> tuple[str, str]:
        h1_parts: list[str] = []
        h2_parts: list[str] = []
        flipped = {
            het_indices[bit]
            for bit in range(len(het_indices))
            if flip_mask & (1 << bit)
        }
        for pos_idx, (a1, a2, ins1, ins2) in enumerate(slots):
            if pos_idx in flipped:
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
    het_indices = [idx for idx, (a1, a2, _, _) in enumerate(slots) if a1 != a2]
    hap1, hap2 = _assemble(0, het_indices)
    if _reencode_span(ref_slice, hap1, hap2, span_start_pos1) == (
        target_cons,
        expected_ins,
    ):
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
                return cand1, cand2

    raise WGSExtractError(
        f"Compound indel span at {chrom}:{span_start_pos1}-{region_start1 + span_end} "
        f"('{target_cons}') cannot be represented losslessly as an unphased gVCF record."
    )


def _emit_contig_gvcf(
    chrom: str,
    ref_seq: str,
    cons_seq: str,
    *,
    region_start1: int,
    insertions: dict[tuple[str, int], _InsertionContig],
    consumed: set[tuple[str, int]],
    haploid: bool,
    emit_nocall_blocks: bool,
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
        return index < length and cons_seq[index].upper() in DELETION_CHARS

    def is_uncalled_at(index: int) -> bool:
        return index < length and cons_seq[index] in (".", "N", "n")

    def is_hom_ref_at(index: int) -> bool:
        return (
            index < length
            and cons_seq[index] == ref_seq[index]
            and ref_seq[index] in CANONICAL_BASES
        )

    def compound_deletion_end(anchor_idx: int) -> int | None:
        """If ``anchor_idx`` precedes a contiguous variant run containing a deletion,
        return the inclusive end index of that run so the deletion stays left-anchored."""
        k = anchor_idx + 1
        has_del = False
        while k < length and not is_uncalled_at(k) and not is_hom_ref_at(k):
            if is_deletion_at(k):
                has_del = True
            elif has_del:
                break
            k += 1
        return (k - 1) if has_del else None

    i = 0
    while i < length:
        ch = cons_seq[i]
        ch_u = ch.upper()
        ref_b = ref_seq[i]

        if ch_u in MICROARRAY_INDEL_CODES:
            raise WGSExtractError(
                f"Microarray shorthand code {ch!r} at {chrom}:{region_start1 + i} "
                "cannot be converted to a sequence-defined gVCF allele."
            )

        # Uncalled / unread / ref-N positions
        if ch in (".", "N", "n"):
            flush_ref_block(i - 1)
            if emit_nocall_blocks and ch == ".":
                if nocall_start is None:
                    nocall_start = i
            else:
                flush_nocall_block(i - 1)
            i += 1
            continue

        flush_nocall_block(i - 1)

        # Deletion starting directly at i (pos 1 or immediately after unread '.'/'N')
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
            hap1, hap2 = _reconstruct_span(
                chrom,
                ref_seq,
                cons_seq,
                span_start,
                span_end,
                region_start1,
                insertions,
                consumed,
                stats,
            )
            rec = _format_variant_record(
                chrom,
                region_start1 + span_start,
                ref_seq[span_start : span_end + 1],
                hap1,
                hap2,
                haploid=haploid,
                stats=stats,
            )
            if rec:
                out_stream.write(rec)
            i = span_end + 1
            continue

        # Called base at i preceding a deletion (directly or via an adjacent variant run)
        if (span_end_del := compound_deletion_end(i)) is not None:
            flush_ref_block(i - 1)
            span_start = i
            span_end = span_end_del
            hap1, hap2 = _reconstruct_span(
                chrom,
                ref_seq,
                cons_seq,
                span_start,
                span_end,
                region_start1,
                insertions,
                consumed,
                stats,
            )
            rec = _format_variant_record(
                chrom,
                region_start1 + span_start,
                ref_seq[span_start : span_end + 1],
                hap1,
                hap2,
                haploid=haploid,
                stats=stats,
            )
            if rec:
                out_stream.write(rec)
            i = span_end + 1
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
        a1, a2 = decode_diploid_base(ch)
        rec = _format_variant_record(
            chrom, region_start1 + i, ref_b, a1, a2, haploid=haploid, stats=stats
        )
        if rec:
            out_stream.write(rec)
        i += 1

    flush_ref_block(length - 1)
    flush_nocall_block(length - 1)
    stats.contigs_processed += 1


def diploid_fasta_to_gvcf(
    fasta_path: str,
    ref_path: str,
    out_stream: IO[str],
    *,
    sample: str | None = None,
    region: str | None = None,
    haploid_contigs: set[str] | None = None,
    emit_nocall_blocks: bool = False,
    verify_md5: bool = True,
) -> FastaToGvcfStats:
    """Transform a diploid consensus multi-FASTA back into a VCFv4.2 gVCF stream."""
    stats = FastaToGvcfStats()
    ref_lengths = _reference_contig_lengths(ref_path)
    ref_contig_list = list(ref_lengths)
    ref_contig_set = set(ref_contig_list)

    insertions, first_meta, main_headers = _scan_insertions_and_metadata(
        fasta_path, ref_contig_set
    )
    if not main_headers:
        raise WGSExtractError(f"No reference sequences found in {fasta_path}.")

    sample_name = (
        sample or first_meta.get("name") or Path(fasta_path).name.split(".")[0]
    )
    assembly_is_haploid = first_meta.get("assembly_type", "").lower() == "haploid"
    haploid_set: set[str] = set()
    if haploid_contigs:
        for name in haploid_contigs:
            matched = match_chromosome_name(name, ref_contig_list)
            haploid_set.add(matched or name)

    # Resolve optional --region filter.
    filter_chrom: str | None = None
    filter_start1 = 1
    filter_end1: int | None = None
    if region:
        raw_c, filter_start1, filter_end1 = _parse_region_header(region)
        filter_chrom = match_chromosome_name(raw_c, ref_contig_list)
        if not filter_chrom:
            raise WGSExtractError(f"Region contig '{raw_c}' is not in the reference.")

    # Write VCFv4.2 gVCF header.
    out_stream.write("##fileformat=VCFv4.2\n")
    out_stream.write("##source=wgsextract-raw-from-fasta\n")
    out_stream.write(
        f"##wgseDiploidConsensusFasta=<version={DIPLOID_FASTA_FORMAT_VERSION},"
        f"source={Path(fasta_path).name}>\n"
    )
    out_stream.write("##GVCFBlock0-99=minGQ=0(inclusive),maxGQ=99(exclusive)\n")
    out_stream.write(
        '##ALT=<ID=NON_REF,Description="Represents any possible alternative allele at this location">\n'
    )
    out_stream.write('##FILTER=<ID=PASS,Description="All filters passed">\n')
    out_stream.write(
        '##INFO=<ID=END,Number=1,Type=Integer,Description="Stop position of the interval">\n'
    )
    out_stream.write('##FORMAT=<ID=GT,Number=1,Type=String,Description="Genotype">\n')
    for contig_name, contig_len in ref_lengths.items():
        out_stream.write(f"##contig=<ID={contig_name},length={contig_len}>\n")
    out_stream.write(
        f"#CHROM\tPOS\tID\tREF\tALT\tQUAL\tFILTER\tINFO\tFORMAT\t{sample_name}\n"
    )

    # Normalize insertion contig keys to reference contig names.
    norm_insertions: dict[tuple[str, int], _InsertionContig] = {}
    for (raw_chrom, pos1), ins_entry in insertions.items():
        matched = match_chromosome_name(raw_chrom, ref_contig_list) or raw_chrom
        norm_insertions[(matched, pos1)] = ins_entry

    consumed: set[tuple[str, int]] = set()
    for header, cons_seq in _iter_main_sequences(fasta_path, ref_contig_set):
        raw_chrom, seq_start1, seq_end1 = _parse_region_header(header.name)
        ref_chrom = match_chromosome_name(raw_chrom, ref_contig_list)
        if not ref_chrom:
            warn(
                "contigs_skipped",
                f"Skipping FASTA contig '{header.name}' not found in reference.",
            )
            stats.warnings.append(f"contigs_skipped:{header.name}")
            continue
        if filter_chrom and ref_chrom != filter_chrom:
            continue

        target = (
            f"{ref_chrom}:{seq_start1}-{seq_end1}"
            if seq_end1 is not None
            else ref_chrom
        )
        ref_seq = _fetch_ref_seq(ref_path, target)

        _parse_declared_ln(header, len(cons_seq), kind="contig")
        if len(cons_seq) != len(ref_seq):
            raise WGSExtractError(
                f"Length mismatch on '{header.name}': consensus has {len(cons_seq)} bp, "
                f"reference '{target}' has {len(ref_seq)} bp. Diploid consensus FASTA "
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
        "Wrote gVCF from diploid consensus FASTA: %d contig(s), %d ref block(s), %d variant(s).",
        stats.contigs_processed,
        stats.ref_blocks_written,
        stats.variant_records_written,
    )
    return stats
