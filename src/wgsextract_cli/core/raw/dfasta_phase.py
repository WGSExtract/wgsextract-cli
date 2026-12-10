"""Mendelian trio and duo phasing of diploid consensus FASTAs (``.dfna``).

Streams autosomal, X-PAR, X-non-PAR, Y, and mitochondrial contigs from a
proband ``.dfna`` alongside optional ``--mother`` and/or ``--father``
``.dfna`` inputs to emit maternal and paternal haploid FASTAs (``.hfna`` /
``.hfna.gz``) plus per-contig phasing statistics.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import match_chromosome_name
from wgsextract_cli.core.raw._dfasta_phase_alleles import (
    ContigPhaseStats,
    HaploidFastaWriter,
    PhaseResult,
    build_contig_header,
    phase_autosomal_insertion,
    phase_single_base_ord,
    phase_uniparental_site,
)
from wgsextract_cli.core.raw._io import InsertionContig, parse_region_spec
from wgsextract_cli.core.raw.diploid_codes import (
    DIPLOID_FASTA_FORMAT_VERSION,
    INSERTION_FLAG_LOWER,
    INSERTION_FLAG_UPPER,
    FastaHeader,
)
from wgsextract_cli.core.raw.reader import DiploidFastaReader, FaiEntry
from wgsextract_cli.core.roh_regions import bare
from wgsextract_cli.core.sex_inference import coverage_windows, nonpar_interval
from wgsextract_cli.core.utils import UsageError, WGSExtractError

__all__ = ["ContigPhaseStats", "PhaseResult", "phase_dfasta_trio"]

_CHUNK_BASES = 262_144
_SUBCHUNK = 256
_ACGT_BYTES = b"ACGT"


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


def _detect_proband_male_indexed(reader: DiploidFastaReader) -> bool:
    y_entry: FaiEntry | None = None
    for name, entry in reader.main_contigs.items():
        if _norm_chrom_key(name) == "Y":
            y_entry = entry
            break
    if y_entry is None or y_entry.length <= 0:
        return False
    interval = nonpar_interval("Y", y_entry.length)
    if interval is not None:
        lo, hi = interval
        span = hi - lo + 1
        windows = (
            coverage_windows(lo, hi, count=5, width=10_000) if span >= 5 else [(lo, hi)]
        )
    else:
        windows = [(1, min(y_entry.length, 50_000))]
    slices = [
        reader.fetch_raw_slice(y_entry, w0 - 1, w1)
        for w0, w1 in windows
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
        interval = nonpar_interval("Y", length)
        if interval is not None:
            lo, hi = interval
            span = hi - lo + 1
            windows = (
                coverage_windows(lo, hi, count=5, width=10_000)
                if span >= 5
                else [(lo, hi)]
            )
            slices = [seq[w0 - 1 : w1] for w0, w1 in windows if 1 <= w0 <= w1]
        else:
            slices = [seq]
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
    reader: DiploidFastaReader,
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
    reader: DiploidFastaReader | None,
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


def _subchunk_effective_mode(
    mode: str,
    x_nonpar: tuple[int, int] | None,
    sub_s1: int,
    sub_e1: int,
) -> str:
    if mode != "male_x_par" or x_nonpar is None:
        return mode
    lo, hi = x_nonpar
    if sub_e1 < lo or sub_s1 > hi:
        return "diploid"
    if lo <= sub_s1 and sub_e1 <= hi:
        return "maternal_only"
    return "mixed"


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
) -> None:
    n = len(k_bytes)
    mat_buf = bytearray()
    pat_buf = bytearray()
    iupac_unphased = unphased_mode == "iupac"
    all_n_sub = b"N" * _SUBCHUNK

    for sub_start in range(0, n, _SUBCHUNK):
        sub_end = min(n, sub_start + _SUBCHUNK)
        sub_len = sub_end - sub_start
        sub_s1 = chunk_start1 + sub_start
        sub_e1 = sub_s1 + sub_len - 1
        sub_k = k_bytes[sub_start:sub_end]
        sub_m = m_bytes[sub_start:sub_end] if m_bytes is not None else None
        sub_f = f_bytes[sub_start:sub_end] if f_bytes is not None else None

        has_ins = bool(k_ins) and any(sub_s1 <= pos <= sub_e1 for pos in k_ins)
        sub_mode = _subchunk_effective_mode(mode, x_nonpar, sub_s1, sub_e1)

        n_target = all_n_sub if sub_len == _SUBCHUNK else b"N" * sub_len
        if sub_mode != "mixed" and not has_ins and sub_k == n_target:
            stats.unread += sub_len
            mat_buf.extend(sub_k)
            pat_buf.extend(sub_k)
            continue

        if (
            sub_mode == "diploid"
            and not has_ins
            and not sub_k.translate(None, _ACGT_BYTES)
            and (sub_m is None or sub_k == sub_m)
            and (sub_f is None or sub_k == sub_f)
        ):
            stats.called += sub_len
            stats.homozygous += sub_len
            mat_buf.extend(sub_k)
            pat_buf.extend(sub_k)
            continue

        for offset in range(sub_len):
            idx = sub_start + offset
            pos1 = chunk_start1 + idx
            k_ord = k_bytes[idx]
            m_ord = m_bytes[idx] if m_bytes is not None else 0
            f_ord = f_bytes[idx] if f_bytes is not None else 0

            eff_mode = (
                "maternal_only"
                if mode == "male_x_par"
                and x_nonpar is not None
                and x_nonpar[0] <= pos1 <= x_nonpar[1]
                else ("diploid" if mode == "male_x_par" else mode)
            )

            if eff_mode in {"maternal_only", "paternal_only"}:
                is_mat = eff_mode == "maternal_only"
                p_ch = (
                    chr(m_ord)
                    if is_mat and m_ord
                    else (chr(f_ord) if (not is_mat and f_ord) else None)
                )
                p_ins = m_ins.get(pos1) if is_mat else f_ins.get(pos1)
                k_ch = chr(k_ord)
                uni = phase_uniparental_site(
                    k_ch,
                    k_ins.get(pos1) if k_ch in INSERTION_FLAG_LOWER else None,
                    p_ch,
                    p_ins,
                    unphased_mode=unphased_mode,
                )
                stats.called += uni.called
                stats.unread += uni.unread
                stats.homozygous += uni.homozygous
                stats.het_total += uni.het_total
                stats.het_unphased += uni.het_unphased
                stats.ins_unphased += uni.ins_unphased
                stats.mendelian_violations += uni.violations
                m_ch = uni.active_base if is_mat else uni.inactive_base
                pat_ch = uni.inactive_base if is_mat else uni.active_base
                if uni.active_ins is not None:
                    writer = mat_writer if is_mat else pat_writer
                    writer.queue_insertion(
                        chrom,
                        pos1,
                        uni.active_ins,
                        alleles=uni.active_alleles,
                        anchor_alleles=uni.active_anchor,
                    )
                mat_buf.append(ord(m_ch))
                pat_buf.append(ord(pat_ch))
                continue

            (
                mat_ord,
                pat_ord,
                inc_called,
                inc_unread,
                inc_hom,
                inc_het,
                inc_ph,
                inc_unph,
                inc_viol,
            ) = phase_single_base_ord(
                k_ord, m_ord, f_ord, iupac_unphased=iupac_unphased
            )
            stats.called += inc_called
            stats.unread += inc_unread
            stats.homozygous += inc_hom
            stats.het_total += inc_het
            stats.het_phased += inc_ph
            stats.het_unphased += inc_unph
            stats.mendelian_violations += inc_viol

            mat_ch = chr(mat_ord)
            pat_ch = chr(pat_ord)
            k_ch = chr(k_ord)
            k_ins_entry = k_ins.get(pos1) if k_ch in INSERTION_FLAG_LOWER else None
            if k_ins_entry is not None:
                out = phase_autosomal_insertion(
                    k_ch,
                    k_ins_entry,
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

            mat_buf.append(ord(mat_ch))
            pat_buf.append(ord(pat_ch))

    mat_writer.write_sequence_chunk(mat_buf)
    pat_writer.write_sequence_chunk(pat_buf)


def phase_dfasta_trio(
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
            "raw phase requires at least one parent dFASTA (--mother and/or --father)."
        )
    if unphased not in {"iupac", "n"}:
        raise UsageError("--unphased must be 'iupac' or 'n'.")

    proband_reader = DiploidFastaReader(proband_path)
    mom_reader = DiploidFastaReader(mother_path) if mother_path is not None else None
    dad_reader = DiploidFastaReader(father_path) if father_path is not None else None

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
        publish_outputs = False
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
                            format_version=DIPLOID_FASTA_FORMAT_VERSION,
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
                            format_version=DIPLOID_FASTA_FORMAT_VERSION,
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

                        if proband_reader.indexed:
                            k_ins_win: dict[int, InsertionContig] = {}
                            for p in k_ins_by_chrom.get(chrom, ()):
                                if win_start1 <= p <= win_end1:
                                    k_got = proband_reader.fetch_insertion(chrom, p)
                                    if k_got is not None:
                                        k_ins_win[p] = k_got
                        else:
                            assert k_unidx_ins is not None
                            k_ins_win = {
                                p: v
                                for p, v in k_unidx_ins.items()
                                if win_start1 <= p <= win_end1
                            }

                        m_ins_win: dict[int, InsertionContig] = {}
                        if k_ins_win and mom_reader is not None and m_match is not None:
                            if mom_reader.indexed:
                                for p in k_ins_win:
                                    if (
                                        mg := mom_reader.fetch_insertion(m_match, p)
                                    ) is not None:
                                        m_ins_win[p] = mg
                            else:
                                m_ins_win = {
                                    p: m_unidx_ins[p]
                                    for p in k_ins_win
                                    if p in m_unidx_ins
                                }

                        f_ins_win: dict[int, InsertionContig] = {}
                        if k_ins_win and dad_reader is not None and f_match is not None:
                            if dad_reader.indexed:
                                for p in k_ins_win:
                                    if (
                                        fg := dad_reader.fetch_insertion(f_match, p)
                                    ) is not None:
                                        f_ins_win[p] = fg
                            else:
                                f_ins_win = {
                                    p: f_unidx_ins[p]
                                    for p in k_ins_win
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
                publish_outputs = True
                return res
            finally:
                pat_writer.close(publish=publish_outputs)
        finally:
            mat_writer.close(publish=publish_outputs)
    finally:
        proband_reader.close()
        if mom_reader is not None:
            mom_reader.close()
        if dad_reader is not None:
            dad_reader.close()
