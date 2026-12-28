"""Mendelian trio and duo phasing of consensus FASTAs (``.cfa``).

Streams autosomal, X-PAR, X-non-PAR, Y, and mitochondrial contigs from a
proband ``.cfa`` alongside optional ``--mother`` and/or ``--father``
``.cfa`` inputs to emit maternal and paternal haploid FASTAs (``.hfna`` /
``.hfna.gz``) plus per-contig phasing statistics.
"""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

from bisect import bisect_left
from collections.abc import Sequence
from pathlib import Path

import numpy as np

from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.raw._cfasta_phase_alleles import (
    ContigPhaseStats,
    HaploidFastaWriter,
    PhaseResult,
    base_class_lut,
    build_contig_header,
    diploid_phase_tables,
    phase_autosomal_insertion,
    phase_uniparental_site,
    uniparental_phase_tables,
)
from wgsextract_cli.core.raw._io import InsertionContig, parse_region_spec
from wgsextract_cli.core.raw.consensus_codes import (
    CONSENSUS_FASTA_FORMAT_VERSION,
    INSERTION_FLAG_LOWER,
    INSERTION_FLAG_UPPER,
    FastaHeader,
)
from wgsextract_cli.core.raw.reader import ConsensusFastaReader, FaiEntry
from wgsextract_cli.core.roh_regions import bare
from wgsextract_cli.core.sex_inference import coverage_windows, nonpar_interval
from wgsextract_cli.core.utils import UsageError, WGSExtractError

__all__ = ["ContigPhaseStats", "PhaseResult", "phase_cfasta_trio"]

_CHUNK_BASES = 262_144
_N_ORD = ord("N")


def _norm_chrom_key(name: str) -> str:
    key = bare(name).upper()
    return "MT" if key == "M" else key


def _y_male_from_samples(seq_slices: list[str]) -> bool:
    called = 0
    total = 0
    for s in seq_slices:
        total += len(s)
        called += len(s) - s.upper().count("N")
    return total > 0 and called > 0 and (called / total) >= 0.05


def _y_sample_windows(length: int) -> list[tuple[int, int]]:
    interval = nonpar_interval("Y", length)
    if interval is None:
        return [(1, min(length, 50_000))]
    lo, hi = interval
    if hi - lo + 1 < 5:
        return [interval]
    return coverage_windows(lo, hi, count=5, width=10_000)


def _detect_proband_male_indexed(reader: ConsensusFastaReader) -> bool:
    y_entry: FaiEntry | None = None
    for name, entry in reader.main_contigs.items():
        if _norm_chrom_key(name) == "Y":
            y_entry = entry
            break
    if y_entry is None or y_entry.length <= 0:
        return False
    slices = [
        reader.fetch_raw_slice(y_entry, w0 - 1, w1)
        for w0, w1 in _y_sample_windows(y_entry.length)
        if 1 <= w0 <= w1
    ]
    return _y_male_from_samples(slices)


def _detect_proband_male_unindexed(
    all_contigs: Sequence[tuple[FastaHeader, str, dict[int, InsertionContig]]],
) -> bool:
    for hdr, seq, _ins in all_contigs:
        if _norm_chrom_key(hdr.name) != "Y":
            continue
        length = len(seq)
        if length <= 0:
            return False
        slices = [
            seq[w0 - 1 : w1] for w0, w1 in _y_sample_windows(length) if 1 <= w0 <= w1
        ]
        return _y_male_from_samples(slices)
    return False


def _validate_builds(
    proband_build: str | None,
    mother_build: str | None,
    father_build: str | None,
) -> None:
    present: list[tuple[str, str, str]] = []
    for label, raw in (
        ("proband", proband_build),
        ("mother", mother_build),
        ("father", father_build),
    ):
        if raw:
            canon = canonical_build(raw) or raw.lower()
            present.append((label, raw, canon))
    for idx, (l1, r1, c1) in enumerate(present):
        for l2, r2, c2 in present[idx + 1 :]:
            if c1 != c2:
                raise UsageError(f"Build mismatch: {l1} is {r1}, but {l2} is {r2}.")


def _validate_parent_lengths(
    proband_lengths: dict[str, int],
    parent_lengths: dict[str, int],
    label: str,
) -> None:
    parent_names = list(parent_lengths)
    for p_name, p_len in proband_lengths.items():
        match = match_chromosome_name(p_name, parent_names)
        if match is not None and parent_lengths[match] != p_len:
            raise UsageError(
                f"Contig length mismatch for '{p_name}': proband has {p_len:,} bp, "
                f"{label} has {parent_lengths[match]:,} bp."
            )


def _index_unindexed_contigs(
    reader: ConsensusFastaReader,
) -> tuple[
    list[tuple[FastaHeader, str, dict[int, InsertionContig]]],
    dict[str, tuple[str, dict[int, InsertionContig]]],
    dict[str, int],
]:
    contigs = list(reader.iter_contigs())
    by_name = {hdr.name: (seq, ins) for hdr, seq, ins in contigs}
    lengths = {hdr.name: len(seq) for hdr, seq, _ in contigs}
    return contigs, by_name, lengths


def _fetch_slice_ascii(
    reader: ConsensusFastaReader | None,
    entry: FaiEntry | None,
    unindexed_seq: str | None,
    start0: int,
    end0: int,
) -> bytes | None:
    if reader is not None and entry is not None:
        return reader.fetch_raw_slice(entry, start0, end0).encode("ascii")
    if unindexed_seq is not None:
        return unindexed_seq[start0:end0].encode("ascii")
    return None


def _contig_mode(
    chrom: str, length: int, *, proband_male: bool
) -> tuple[str, tuple[int, int] | None]:
    key = _norm_chrom_key(chrom)
    if key == "MT":
        return "maternal_only", None
    if key == "Y":
        return "paternal_only", None
    if key == "X" and proband_male:
        x_nonpar = nonpar_interval("X", length)
        return ("male_x_par" if x_nonpar is not None else "maternal_only"), x_nonpar
    return "diploid", None


def _chunk_mode_spans(
    mode: str,
    x_nonpar: tuple[int, int] | None,
    chunk_start1: int,
    length: int,
) -> list[tuple[int, int, str]]:
    """Split ``[0, length)`` into 1–3 contiguous uniform-mode spans."""
    if length <= 0:
        return []
    if mode != "male_x_par" or x_nonpar is None:
        return [(0, length, "diploid" if mode == "male_x_par" else mode)]
    lo, hi = x_nonpar
    np_s = max(0, min(length, lo - chunk_start1))
    np_e = max(0, min(length, hi - chunk_start1 + 1))
    spans: list[tuple[int, int, str]] = []
    if np_s > 0:
        spans.append((0, np_s, "diploid"))
    if np_s < np_e:
        spans.append((np_s, np_e, "maternal_only"))
    if np_e < length:
        spans.append((np_e, length, "diploid"))
    return spans


def _phase_chunk(
    chrom: str,
    chunk_start1: int,
    k_bytes: bytes,
    m_bytes: bytes | None,
    f_bytes: bytes | None,
    *,
    k_ins: dict[int, InsertionContig],
    m_ins: dict[int, InsertionContig],
    f_ins: dict[int, InsertionContig],
    mode: str,
    x_nonpar: tuple[int, int] | None,
    unphased_mode: str,
    has_mom: bool,
    has_dad: bool,
    stats: ContigPhaseStats,
    mat_writer: HaploidFastaWriter,
    pat_writer: HaploidFastaWriter,
    k_ins_positions: Sequence[int] | None = None,
) -> None:
    n = len(k_bytes)
    if n == 0:
        return
    iupac_unphased = unphased_mode == "iupac"
    ins_positions: Sequence[int] = (
        k_ins_positions
        if k_ins_positions is not None
        else (sorted(k_ins) if k_ins else ())
    )
    n_ins = len(ins_positions)
    ins_cursor = bisect_left(ins_positions, chunk_start1) if n_ins else 0

    for span_s, span_e, eff_mode in _chunk_mode_spans(mode, x_nonpar, chunk_start1, n):
        span_len = span_e - span_s
        span_start1 = chunk_start1 + span_s
        span_end1 = chunk_start1 + span_e - 1

        span_ins_start = ins_cursor
        while ins_cursor < n_ins and ins_positions[ins_cursor] <= span_end1:
            ins_cursor += 1
        span_ins_pos = ins_positions[span_ins_start:ins_cursor]

        k_arr = np.frombuffer(k_bytes, dtype=np.uint8, count=span_len, offset=span_s)
        k_cls = base_class_lut()[k_arr]

        if eff_mode in {"maternal_only", "paternal_only"}:
            is_mat = eff_mode == "maternal_only"
            p_bytes = m_bytes if is_mat else f_bytes
            p_ins_map = m_ins if is_mat else f_ins
            active_lut, uni_cat_lut = uniparental_phase_tables(unphased_mode)
            u_key = k_cls << 4
            if p_bytes is not None:
                p_arr = np.frombuffer(
                    p_bytes, dtype=np.uint8, count=span_len, offset=span_s
                )
                u_key = u_key | base_class_lut()[p_arr]
            active_arr = active_lut[u_key]
            u_cats = uni_cat_lut[u_key]
            u_counts = np.bincount(u_cats, minlength=5)

            inactive_arr: np.ndarray | None = None
            for pos1 in span_ins_pos:
                local = pos1 - span_start1
                k_ch = chr(k_bytes[span_s + local])
                if k_ch not in INSERTION_FLAG_LOWER:
                    continue
                u_counts[int(u_cats[local])] -= 1
                p_ord = p_bytes[span_s + local] if p_bytes is not None else 0
                uni = phase_uniparental_site(
                    k_ch,
                    k_ins[pos1],
                    chr(p_ord) if p_ord else None,
                    p_ins_map.get(pos1),
                    unphased_mode=unphased_mode,
                )
                stats.called += uni.called
                stats.unread += uni.unread
                stats.homozygous += uni.homozygous
                stats.het_total += uni.het_total
                stats.het_unphased += uni.het_unphased
                stats.ins_unphased += uni.ins_unphased
                stats.mendelian_violations += uni.violations
                active_arr[local] = ord(uni.active_base)
                if uni.inactive_base != "N":
                    if inactive_arr is None:
                        inactive_arr = np.full(span_len, _N_ORD, dtype=np.uint8)
                    inactive_arr[local] = ord(uni.inactive_base)
                if uni.active_ins is not None:
                    writer = mat_writer if is_mat else pat_writer
                    writer.queue_insertion(
                        chrom,
                        pos1,
                        uni.active_ins,
                        alleles=uni.active_alleles,
                        anchor_alleles=uni.active_anchor,
                    )

            u_hom = int(u_counts[1] + u_counts[2])
            u_het = int(u_counts[3] + u_counts[4])
            stats.unread += int(u_counts[0])
            stats.homozygous += u_hom
            stats.het_total += u_het
            stats.het_unphased += u_het
            stats.called += u_hom + u_het
            stats.mendelian_violations += int(u_counts[2] + u_counts[4])

            active_bytes = active_arr.tobytes()
            inactive_bytes = (
                inactive_arr.tobytes() if inactive_arr is not None else b"N" * span_len
            )
            if is_mat:
                mat_writer.write_sequence_chunk(active_bytes)
                pat_writer.write_sequence_chunk(inactive_bytes)
            else:
                mat_writer.write_sequence_chunk(inactive_bytes)
                pat_writer.write_sequence_chunk(active_bytes)
            continue

        mat_lut, pat_lut, cat_lut = diploid_phase_tables(iupac_unphased)
        key = k_cls.astype(np.uint16) << 8
        if m_bytes is not None:
            m_arr = np.frombuffer(
                m_bytes, dtype=np.uint8, count=span_len, offset=span_s
            )
            key |= base_class_lut()[m_arr].astype(np.uint16) << 4
        if f_bytes is not None:
            f_arr = np.frombuffer(
                f_bytes, dtype=np.uint8, count=span_len, offset=span_s
            )
            key |= base_class_lut()[f_arr]
        mat_arr = mat_lut[key]
        pat_arr = pat_lut[key]
        cats = cat_lut[key]

        counts = np.bincount(cats, minlength=6)
        c_hom = int(counts[1] + counts[2])
        c_het_ph = int(counts[3])
        c_het_unph = int(counts[4] + counts[5])
        stats.unread += int(counts[0])
        stats.homozygous += c_hom
        stats.het_phased += c_het_ph
        stats.het_unphased += c_het_unph
        stats.het_total += c_het_ph + c_het_unph
        stats.called += c_hom + c_het_ph + c_het_unph
        stats.mendelian_violations += int(counts[2] + counts[5])

        for pos1 in span_ins_pos:
            local = pos1 - span_start1
            k_ch = chr(k_bytes[span_s + local])
            if k_ch not in INSERTION_FLAG_LOWER:
                continue
            m_ord = m_bytes[span_s + local] if m_bytes is not None else 0
            f_ord = f_bytes[span_s + local] if f_bytes is not None else 0
            mat_ch = chr(int(mat_arr[local]))
            pat_ch = chr(int(pat_arr[local]))
            out = phase_autosomal_insertion(
                k_ch,
                k_ins[pos1],
                chr(m_ord) if m_ord else None,
                m_ins.get(pos1),
                chr(f_ord) if f_ord else None,
                f_ins.get(pos1),
                mat_cur_base=mat_ch,
                pat_cur_base=pat_ch,
                unphased_mode=unphased_mode,
                has_mom=has_mom,
                has_dad=has_dad,
            )
            if out.mat_base is not None:
                mat_ch = out.mat_base
            if out.pat_base is not None:
                pat_ch = out.pat_base
            if out.het_phased_delta:
                stats.het_phased += out.het_phased_delta
                stats.het_unphased -= out.het_phased_delta
            if out.violation:
                stats.mendelian_violations += 1
            if out.is_het:
                if out.phased:
                    stats.ins_phased += 1
                else:
                    stats.ins_unphased += 1
            if out.mat_ins is not None and mat_ch in INSERTION_FLAG_UPPER:
                mat_ch = mat_ch.lower()
                mat_writer.queue_insertion(
                    chrom,
                    pos1,
                    out.mat_ins,
                    alleles=out.mat_alleles,
                    anchor_alleles=out.mat_anchor,
                )
            if out.pat_ins is not None and pat_ch in INSERTION_FLAG_UPPER:
                pat_ch = pat_ch.lower()
                pat_writer.queue_insertion(
                    chrom,
                    pos1,
                    out.pat_ins,
                    alleles=out.pat_alleles,
                    anchor_alleles=out.pat_anchor,
                )
            mat_arr[local] = ord(mat_ch)
            pat_arr[local] = ord(pat_ch)

        mat_writer.write_sequence_chunk(mat_arr.tobytes())
        pat_writer.write_sequence_chunk(pat_arr.tobytes())


def phase_cfasta_trio(
    proband_path: Path,
    *,
    mother_path: Path | None = None,
    father_path: Path | None = None,
    maternal_out: Path,
    paternal_out: Path,
    region: str | None = None,
    unphased: str = "iupac",
    compress: bool = True,
    threads: int | str = 1,
) -> PhaseResult:
    """Phase ``proband_path`` into maternal and paternal haploid FASTAs."""
    if mother_path is None and father_path is None:
        raise UsageError(
            "consensus phase requires at least one parent cFASTA (--mother and/or --father)."
        )
    if unphased not in {"iupac", "n"}:
        raise UsageError("--unphased must be 'iupac' or 'n'.")

    proband_reader = ConsensusFastaReader(proband_path)
    mom_reader = ConsensusFastaReader(mother_path) if mother_path is not None else None
    dad_reader = ConsensusFastaReader(father_path) if father_path is not None else None

    try:
        _validate_builds(
            proband_reader.build,
            mom_reader.build if mom_reader is not None else None,
            dad_reader.build if dad_reader is not None else None,
        )

        # Load unindexed readers once before sex detection to avoid double scans.
        k_unidx_list: list[tuple[FastaHeader, str, dict[int, InsertionContig]]] = []
        k_unidx_map: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
        if proband_reader.indexed:
            k_lengths = dict(proband_reader.contig_lengths)
            k_ins_by_chrom: dict[str, list[int]] = {}
            for ic_chrom, ic_pos in sorted(proband_reader.insertion_index):
                k_ins_by_chrom.setdefault(ic_chrom, []).append(ic_pos)
            proband_male = _detect_proband_male_indexed(proband_reader)
            proband_order = list(proband_reader.main_contigs)
        else:
            k_unidx_list, k_unidx_map, k_lengths = _index_unindexed_contigs(
                proband_reader
            )
            k_ins_by_chrom = {}
            proband_male = _detect_proband_male_unindexed(k_unidx_list)
            proband_order = [hdr.name for hdr, _, _ in k_unidx_list]

        m_unidx_map: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
        if mom_reader is not None:
            if mom_reader.indexed:
                m_lengths = dict(mom_reader.contig_lengths)
            else:
                _, m_unidx_map, m_lengths = _index_unindexed_contigs(mom_reader)
            _validate_parent_lengths(k_lengths, m_lengths, "mother")
            m_contig_names = list(m_lengths)
        else:
            m_contig_names = []

        f_unidx_map: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
        if dad_reader is not None:
            if dad_reader.indexed:
                f_lengths = dict(dad_reader.contig_lengths)
            else:
                _, f_unidx_map, f_lengths = _index_unindexed_contigs(dad_reader)
            _validate_parent_lengths(k_lengths, f_lengths, "father")
            f_contig_names = list(f_lengths)
        else:
            f_contig_names = []

        filter_chrom: str | None = None
        filter_start1 = 1
        filter_end1: int | None = None
        if region:
            known = set(proband_order)
            raw_c, filter_start1, filter_end1 = parse_region_spec(
                region, known_contigs=known
            )
            matched = match_chromosome_name(raw_c, proband_order)
            if matched is None:
                raise UsageError(f"Region contig '{raw_c}' not found in proband.")
            filter_chrom = matched
            selected_contigs = [matched]
        else:
            selected_contigs = proband_order

        if not selected_contigs:
            raise WGSExtractError(f"No contigs matched in {proband_path}.")

        proband_sample = proband_reader.sample
        mom_sample = mom_reader.sample if mom_reader is not None else None
        dad_sample = dad_reader.sample if dad_reader is not None else None
        build = proband_reader.build
        header_build = proband_reader.reference_code or build

        mat_writer = HaploidFastaWriter(
            maternal_out, compress=compress, threads=threads
        )
        try:
            pat_writer = HaploidFastaWriter(
                paternal_out, compress=compress, threads=threads
            )
            try:
                res = PhaseResult(
                    proband_sample=proband_sample,
                    mother_sample=mom_sample,
                    father_sample=dad_sample,
                    build=build,
                    proband_male=proband_male,
                    maternal_path=str(maternal_out),
                    paternal_path=str(paternal_out),
                    unphased_mode=unphased,
                    region=region,
                )

                for idx, chrom in enumerate(selected_contigs):
                    full_len = k_lengths[chrom]
                    seg_start1 = filter_start1 if filter_chrom == chrom else 1
                    seg_end1 = (
                        min(full_len, filter_end1)
                        if (filter_chrom == chrom and filter_end1 is not None)
                        else full_len
                    )
                    if seg_end1 < seg_start1 or full_len <= 0:
                        raise UsageError(
                            f"Region {region!r} is outside contig '{chrom}' (length {full_len})."
                        )
                    seg_len = seg_end1 - seg_start1 + 1
                    out_contig = (
                        chrom
                        if (seg_start1 == 1 and seg_end1 == full_len)
                        else f"{chrom}:{seg_start1}-{seg_end1}"
                    )
                    mode, x_nonpar = _contig_mode(
                        chrom, full_len, proband_male=proband_male
                    )
                    cstats = ContigPhaseStats(
                        contig=out_contig, length=seg_len, mode=mode
                    )

                    is_first = idx == 0
                    mat_writer.write_raw(
                        build_contig_header(
                            out_contig,
                            seg_len,
                            first=is_first,
                            haplotype_label="maternal",
                            proband_sample=proband_sample,
                            format_version=CONSENSUS_FASTA_FORMAT_VERSION,
                            mother_sample=mom_sample,
                            father_sample=dad_sample,
                            build=header_build,
                        )
                    )
                    pat_writer.write_raw(
                        build_contig_header(
                            out_contig,
                            seg_len,
                            first=is_first,
                            haplotype_label="paternal",
                            proband_sample=proband_sample,
                            format_version=CONSENSUS_FASTA_FORMAT_VERSION,
                            mother_sample=mom_sample,
                            father_sample=dad_sample,
                            build=header_build,
                        )
                    )

                    k_entry = (
                        proband_reader.main_contigs[chrom]
                        if proband_reader.indexed
                        else None
                    )
                    k_unidx_seq, k_unidx_ins = (
                        (None, None) if proband_reader.indexed else k_unidx_map[chrom]
                    )

                    m_match = (
                        match_chromosome_name(chrom, m_contig_names)
                        if m_contig_names
                        else None
                    )
                    m_entry = (
                        mom_reader.main_contigs[m_match]
                        if (mom_reader is not None and mom_reader.indexed and m_match)
                        else None
                    )
                    m_unidx_seq, m_unidx_ins = (
                        m_unidx_map[m_match]
                        if (m_match is not None and m_match in m_unidx_map)
                        else (None, {})
                    )

                    f_match = (
                        match_chromosome_name(chrom, f_contig_names)
                        if f_contig_names
                        else None
                    )
                    f_entry = (
                        dad_reader.main_contigs[f_match]
                        if (dad_reader is not None and dad_reader.indexed and f_match)
                        else None
                    )
                    f_unidx_seq, f_unidx_ins = (
                        f_unidx_map[f_match]
                        if (f_match is not None and f_match in f_unidx_map)
                        else (None, {})
                    )

                    if proband_reader.indexed:
                        k_ins_all = k_ins_by_chrom.get(chrom, [])
                    else:
                        assert k_unidx_ins is not None
                        k_ins_all = sorted(k_unidx_ins)
                    k_ins_cursor = bisect_left(k_ins_all, seg_start1)
                    k_ins_total = len(k_ins_all)

                    for win_start1 in range(seg_start1, seg_end1 + 1, _CHUNK_BASES):
                        win_end1 = min(seg_end1, win_start1 + _CHUNK_BASES - 1)
                        k_bytes = _fetch_slice_ascii(
                            proband_reader if proband_reader.indexed else None,
                            k_entry,
                            k_unidx_seq,
                            win_start1 - 1,
                            win_end1,
                        )
                        assert k_bytes is not None
                        m_bytes = _fetch_slice_ascii(
                            mom_reader
                            if (mom_reader is not None and mom_reader.indexed)
                            else None,
                            m_entry,
                            m_unidx_seq,
                            win_start1 - 1,
                            win_end1,
                        )
                        f_bytes = _fetch_slice_ascii(
                            dad_reader
                            if (dad_reader is not None and dad_reader.indexed)
                            else None,
                            f_entry,
                            f_unidx_seq,
                            win_start1 - 1,
                            win_end1,
                        )

                        k_ins_win: dict[int, InsertionContig] = {}
                        k_ins_win_pos: list[int] = []
                        if proband_reader.indexed:
                            while (
                                k_ins_cursor < k_ins_total
                                and k_ins_all[k_ins_cursor] <= win_end1
                            ):
                                p = k_ins_all[k_ins_cursor]
                                k_ins_cursor += 1
                                k_got = proband_reader.fetch_insertion(chrom, p)
                                if k_got is not None:
                                    k_ins_win[p] = k_got
                                    k_ins_win_pos.append(p)
                        else:
                            assert k_unidx_ins is not None
                            while (
                                k_ins_cursor < k_ins_total
                                and k_ins_all[k_ins_cursor] <= win_end1
                            ):
                                p = k_ins_all[k_ins_cursor]
                                k_ins_cursor += 1
                                k_ins_win[p] = k_unidx_ins[p]
                                k_ins_win_pos.append(p)

                        m_ins_win: dict[int, InsertionContig] = {}
                        if k_ins_win and mom_reader is not None and m_match is not None:
                            if mom_reader.indexed:
                                for p in k_ins_win_pos:
                                    if (
                                        mg := mom_reader.fetch_insertion(m_match, p)
                                    ) is not None:
                                        m_ins_win[p] = mg
                            else:
                                m_ins_win = {
                                    p: m_unidx_ins[p]
                                    for p in k_ins_win_pos
                                    if p in m_unidx_ins
                                }

                        f_ins_win: dict[int, InsertionContig] = {}
                        if k_ins_win and dad_reader is not None and f_match is not None:
                            if dad_reader.indexed:
                                for p in k_ins_win_pos:
                                    if (
                                        fg := dad_reader.fetch_insertion(f_match, p)
                                    ) is not None:
                                        f_ins_win[p] = fg
                            else:
                                f_ins_win = {
                                    p: f_unidx_ins[p]
                                    for p in k_ins_win_pos
                                    if p in f_unidx_ins
                                }

                        _phase_chunk(
                            chrom,
                            win_start1,
                            k_bytes,
                            m_bytes,
                            f_bytes,
                            k_ins=k_ins_win,
                            m_ins=m_ins_win,
                            f_ins=f_ins_win,
                            mode=mode,
                            x_nonpar=x_nonpar,
                            unphased_mode=unphased,
                            has_mom=mom_reader is not None,
                            has_dad=dad_reader is not None,
                            stats=cstats,
                            mat_writer=mat_writer,
                            pat_writer=pat_writer,
                            k_ins_positions=k_ins_win_pos,
                        )

                    mat_writer.finish_contig()
                    pat_writer.finish_contig()
                    res.contigs.append(cstats)
                    res.totals.length += cstats.length
                    res.totals.called += cstats.called
                    res.totals.unread += cstats.unread
                    res.totals.homozygous += cstats.homozygous
                    res.totals.het_total += cstats.het_total
                    res.totals.het_phased += cstats.het_phased
                    res.totals.het_unphased += cstats.het_unphased
                    res.totals.mendelian_violations += cstats.mendelian_violations
                    res.totals.ins_phased += cstats.ins_phased
                    res.totals.ins_unphased += cstats.ins_unphased

                mat_writer.flush_insertions()
                pat_writer.flush_insertions()
                paternal = pat_writer.stage()
                maternal = mat_writer.stage()
                if maternal_out.parent == paternal_out.parent:
                    publish_output_set(paternal | maternal)
                else:
                    publish_output_set(
                        paternal, finalize=lambda: publish_output_set(maternal)
                    )
                return res
            finally:
                pat_writer.close(publish=False)
        finally:
            mat_writer.close(publish=False)
    finally:
        proband_reader.close()
        if mom_reader is not None:
            mom_reader.close()
        if dad_reader is not None:
            dad_reader.close()
