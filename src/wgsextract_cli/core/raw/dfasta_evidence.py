"""Shared diploid consensus FASTA (``.dfna``) helpers for Stage 6 tools.

Provides:
- ``DfastaReferenceEvidence``: duck-typed ``ReferenceEvidence`` for exon callability.
- ``load_dfasta_pgs_calls``: direct SQLite genotype loader for ``health pgs``.
- ``extract_dfasta_pgx_gvcf``: region-scoped GRCh38 VCF extraction for ``health pgx``.
- ``extract_dfasta_consensus_fasta``: consensus FASTA extraction for ``extract``.
- ``extract_dfasta_region_vcf``: normalized region VCF extraction for ``extract``.
"""

from __future__ import annotations

import sqlite3
import tempfile
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.chromosomes import match_chromosome_name, strip_chr_prefix
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.online_only import indexed_fasta_read
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.pgs_inputs import check_build
from wgsextract_cli.core.reference_evidence import Interval, Provenance, Span, State
from wgsextract_cli.core.results import warn
from wgsextract_cli.core.sample_context import known as known_sample_fact
from wgsextract_cli.core.sample_ploidy import (
    normalize_sex_label,
    ploidy_contig_kind,
    split_chrx_interval_by_par,
)
from wgsextract_cli.core.sample_types import is_sex
from wgsextract_cli.core.sex_inference import (
    coverage_windows,
    nonpar_interval,
    same_sex_assembly,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError, run_command
from wgsextract_cli.core.variant_confidence import Thresholds
from wgsextract_cli.core.variant_files import ensure_vcf_indexed

from ._io import (
    InsertionContig,
    fetch_ref_seq_str,
    parse_region_spec,
    reference_contig_lengths,
    sanitize_vcf_sample,
    write_gvcf_header,
)
from .diploid_codes import (
    HET_DELETION_CODES,
    INSERTION_FLAG_LOWER,
    FastaHeader,
    decode_diploid_base,
    decode_insertion_seq,
)
from .fasta_to_gvcf import diploid_fasta_to_gvcf
from .reader import DiploidFastaReader

if TYPE_CHECKING:
    from wgsextract_cli.core.pgs import IntervalIndex

_SNV_BASES = frozenset({"A", "C", "G", "T"})
_SNV_CODES = frozenset({"A", "C", "G", "T", "R", "Y", "S", "W", "K", "M"})
_DFNA_HET_CHARS = frozenset("RYSWKMBDHVryswkmbdhv")


class DfastaReferenceEvidence:
    """Reference-evidence adapter backed directly by a ``.dfna`` / ``.dfna.gz`` file."""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        self.quality_model = "dfasta"
        self.provenance: Provenance | None = None
        with DiploidFastaReader(path) as reader:
            self.sample = reader.sample
            self.build = reader.build
            if reader.indexed:
                self.lengths = dict(reader.contig_lengths)
            else:
                self.lengths = {
                    h.name: len(seq) for h, seq, _ins in reader.iter_contigs()
                }

    def spans(
        self, thresholds: Thresholds, intervals: Iterable[Interval]
    ) -> Iterator[Span]:
        """Yield contiguous ``CALLABLE_REFERENCE`` / ``NO_CALL`` spans over ``intervals``."""
        del thresholds  # dFASTA filtering was applied at creation time.
        grouped: dict[str, list[tuple[int, int]]] = {}
        for contig, start, end in intervals:
            if start <= end:
                grouped.setdefault(contig, []).append((start, end))
        if not grouped:
            return
        merged_by_contig: dict[str, list[tuple[int, int]]] = {}
        for contig, raw_ranges in grouped.items():
            merged: list[tuple[int, int]] = []
            for start, end in sorted(raw_ranges):
                if merged and start <= merged[-1][1] + 1:
                    prev_s, prev_e = merged[-1]
                    merged[-1] = (prev_s, max(prev_e, end))
                else:
                    merged.append((start, end))
            merged_by_contig[contig] = merged

        with DiploidFastaReader(self.path) as reader:
            if reader.indexed:
                for contig, ranges in merged_by_contig.items():
                    resolved = reader.resolve_contig(contig)
                    if resolved is None:
                        continue
                    entry = reader.main_contigs[resolved]
                    for start, end in ranges:
                        lo = max(1, start)
                        hi = min(entry.length, end)
                        if lo > hi:
                            continue
                        seq = reader.fetch_raw_slice(entry, lo - 1, hi)
                        yield from _rle_spans(contig, lo, seq)
            else:
                seq_map: dict[str, str] = {}
                wanted = set(merged_by_contig)
                for header, seq, _ins in reader.iter_contigs():
                    matched = match_chromosome_name(header.name, list(wanted))
                    if matched is not None:
                        seq_map[matched] = seq
                for contig, ranges in merged_by_contig.items():
                    seq_full = seq_map.get(contig)
                    if seq_full is None:
                        continue
                    for start, end in ranges:
                        lo = max(1, start)
                        hi = min(len(seq_full), end)
                        if lo > hi:
                            continue
                        yield from _rle_spans(contig, lo, seq_full[lo - 1 : hi])


def _rle_spans(contig: str, start1: int, seq: str) -> Iterator[Span]:
    """Run-length encode ``seq`` into ``CALLABLE_REFERENCE`` vs ``NO_CALL`` spans."""
    if not seq:
        return
    run_start = start1
    run_state = State.NO_CALL if seq[0] in ("N", "n") else State.CALLABLE_REFERENCE
    for idx in range(1, len(seq)):
        st = State.NO_CALL if seq[idx] in ("N", "n") else State.CALLABLE_REFERENCE
        if st is not run_state:
            yield Span(contig, run_start, start1 + idx - 1, run_state)
            run_start = start1 + idx
            run_state = st
    yield Span(contig, run_start, start1 + len(seq) - 1, run_state)


def load_dfasta_pgs_calls(
    dfna_path: Path,
    db: sqlite3.Connection,
    build: str,
    positions: Mapping[str, Sequence[int]],
) -> tuple[str, IntervalIndex, IntervalIndex]:
    """Populate PGS ``calls`` SQLite table directly from a ``.dfna`` / ``.dfna.gz``."""
    from wgsextract_cli.core.pgs import IntervalIndex

    with DiploidFastaReader(dfna_path) as reader:
        sample = reader.sample
        if reader.indexed:
            lengths = dict(reader.contig_lengths)
        else:
            lengths = {}
            seq_by_bare: dict[str, str] = {}
            for header, seq, _ins in reader.iter_contigs():
                lengths[header.name] = len(seq)
                seq_by_bare[strip_chr_prefix(header.name)] = seq
        check_build(lengths, build, "dFASTA")

        batch: list[tuple[str, int, str, str, str, str]] = []
        if reader.indexed:
            contig_names = list(lengths)
            for chrom_bare, pos_list in positions.items():
                resolved = match_chromosome_name(chrom_bare, contig_names)
                if resolved is None:
                    continue
                clen = lengths[resolved]
                site_keys = [(resolved, p) for p in pos_list if 1 <= p <= clen]
                if not site_keys:
                    continue
                fetched = reader.fetch_sites(site_keys, include_insertions=False)
                for (_, pos), site_call in fetched.items():
                    row = _pgs_call_row(chrom_bare, pos, site_call.code)
                    if row is not None:
                        batch.append(row)
                    if len(batch) >= 10_000:
                        db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?)", batch)
                        batch.clear()
                        checkpoint()
        else:
            for chrom_bare, pos_list in positions.items():
                seq_str = seq_by_bare.get(chrom_bare)
                if seq_str is None:
                    continue
                clen = len(seq_str)
                for pos in pos_list:
                    if 1 <= pos <= clen:
                        row = _pgs_call_row(chrom_bare, pos, seq_str[pos - 1])
                        if row is not None:
                            batch.append(row)
                    if len(batch) >= 10_000:
                        db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?)", batch)
                        batch.clear()
                        checkpoint()
        if batch:
            db.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?)", batch)
        db.commit()

    empty = IntervalIndex({})
    return sample, empty, empty


def _pgs_call_row(
    chrom: str, pos: int, ch: str
) -> tuple[str, int, str, str, str, str] | None:
    """Convert one ``.dfna`` base code into a ``(chrom, pos, ref, alt, gt, filter)`` row."""
    u = ch.upper()
    if u == "N":
        return None
    if ch in INSERTION_FLAG_LOWER:
        return (chrom, pos, u, f"{u}N", "0/1", "PASS")
    if u == "-" or u in HET_DELETION_CODES:
        return (chrom, pos, "N", "*", "1/1", "PASS")
    if u in _SNV_BASES:
        return (chrom, pos, u, ".", "0/0", "PASS")
    if u in _SNV_CODES:
        a1, a2 = decode_diploid_base(u)
        return (chrom, pos, a1, a2, "0/1", "PASS")
    return None


def _apply_consensus_insertions(
    seq: str, insertions: dict[int, InsertionContig]
) -> str:
    """Reconstruct a biological consensus sequence from a ``.dfna`` contig.

    Applies homozygous insertions verbatim, skips ``-`` homozygous deletions,
    and uppercases bases while keeping IUPAC heterozygote/heteroplasmy codes.
    """
    out: list[str] = []
    for idx, ch in enumerate(seq):
        u = ch.upper()
        if u == "-":
            continue
        if u in HET_DELETION_CODES:
            base, _ = decode_diploid_base(u)
            out.append(base)
        else:
            out.append(u)
        if ch in INSERTION_FLAG_LOWER:
            ins = insertions.get(idx + 1)
            if ins is not None:
                if ins.alleles is not None:
                    s1, s2 = ins.alleles
                    ins_seq = s1 if s1 else s2
                else:
                    s1, s2 = decode_insertion_seq(ins.seq)
                    ins_seq = s1 if s1 else s2
                if ins_seq:
                    out.append(ins_seq.upper())
    return "".join(out)


def extract_dfasta_consensus_fasta(
    dfna_path: str | Path,
    contigs: Sequence[str],
    out_fasta: str | Path,
) -> list[str]:
    """Extract consensus FASTA sequences for ``contigs`` directly from a ``.dfna``."""
    extracted: list[str] = []
    with (
        DiploidFastaReader(dfna_path) as reader,
        safe_output(str(out_fasta)) as staged,
        open(staged, "w", encoding="utf-8", newline="\n") as fh,
    ):
        if reader.indexed:
            for requested in contigs:
                resolved = reader.resolve_contig(requested)
                if resolved is None:
                    continue
                region = reader.fetch_region(resolved, 1, include_insertions=True)
                cons = _apply_consensus_insertions(region.sequence, region.insertions)
                fh.write(f">{resolved}\n")
                for i in range(0, len(cons), 80):
                    fh.write(cons[i : i + 80] + "\n")
                extracted.append(resolved)
        else:
            wanted = list(contigs)
            for header, seq, ins_map in reader.iter_contigs():
                if match_chromosome_name(header.name, wanted) is None:
                    continue
                cons = _apply_consensus_insertions(seq, ins_map)
                fh.write(f">{header.name}\n")
                for i in range(0, len(cons), 80):
                    fh.write(cons[i : i + 80] + "\n")
                extracted.append(header.name)
    if not extracted:
        raise WGSExtractError(
            f"{dfna_path} contains none of the requested contigs: {', '.join(contigs)}."
        )
    return extracted


def extract_dfasta_region_vcf(
    dfna_path: str | Path,
    ref_fasta: str | Path,
    contigs: Sequence[str],
    out_vcf_gz: str | Path,
    *,
    haploid: bool = False,
    verify_md5: bool = False,
) -> Path:
    """Convert selected contigs of a ``.dfna`` into a normalized, indexed variants VCF."""
    ref_p = Path(ref_fasta)
    if not Path(f"{ref_p}.fai").is_file() or (
        ref_p.name.lower().endswith((".gz", ".bgz"))
        and not Path(f"{ref_p}.gzi").is_file()
    ):
        with indexed_fasta_read(ref_p):
            build_fasta_indexes(ref_p)

    out_path = Path(out_vcf_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        dir=out_path.parent, prefix=".dfasta_region_vcf_"
    ) as tmp:
        work = Path(tmp)
        part_vcfs: list[Path] = []
        for idx, contig in enumerate(contigs):
            raw_gvcf = work / f"part_{idx}.g.vcf"
            with raw_gvcf.open("w", encoding="utf-8", newline="\n") as stream:
                diploid_fasta_to_gvcf(
                    str(dfna_path),
                    str(ref_p),
                    stream,
                    region=contig,
                    haploid_contigs=None,
                    verify_md5=verify_md5,
                )
            var_vcf = work / f"part_{idx}.vcf"
            with (
                raw_gvcf.open(encoding="utf-8") as src,
                var_vcf.open("w", encoding="utf-8", newline="\n") as dst,
            ):
                for line in src:
                    if line.startswith("#"):
                        dst.write(line)
                        continue
                    cols = line.rstrip("\n").split("\t")
                    alts = [a for a in cols[4].split(",") if a != "<NON_REF>"]
                    if not alts:
                        continue
                    cols[4] = ",".join(alts)
                    if haploid and cols[9] == "1/1":
                        cols[9] = "1"
                    dst.write("\t".join(cols) + "\n")
            part_gz = work / f"part_{idx}.vcf.gz"
            with indexed_fasta_read(ref_p):
                run_command(
                    [
                        "bcftools",
                        "norm",
                        "-f",
                        str(ref_p),
                        "-Oz",
                        "-o",
                        str(part_gz),
                        str(var_vcf),
                    ],
                    capture_output=True,
                )
            ensure_vcf_indexed(str(part_gz))
            part_vcfs.append(part_gz)

        with safe_output(str(out_path)) as staged:
            if len(part_vcfs) == 1:
                run_command(
                    ["bcftools", "view", "-Oz", "-o", staged, str(part_vcfs[0])]
                )
            else:
                run_command(
                    [
                        "bcftools",
                        "concat",
                        "-Oz",
                        "-o",
                        staged,
                        *(str(p) for p in part_vcfs),
                    ]
                )
        ensure_vcf_indexed(str(out_path))
    return out_path


def _ref_length_for(
    raw_chrom: str, ref_lengths: Mapping[str, int] | None
) -> int | None:
    if not ref_lengths:
        return None
    matched = match_chromosome_name(raw_chrom, list(ref_lengths))
    return ref_lengths[matched] if matched is not None else None


def _header_modifier_values(header: FastaHeader | None, key: str) -> list[str]:
    if header is None:
        return []
    key_lower = key.lower()
    if header.modifier_values:
        return [
            val
            for mod_key, vals in header.modifier_values.items()
            if mod_key.lower() == key_lower
            for val in vals
        ]
    return [
        val for mod_key, val in header.modifiers.items() if mod_key.lower() == key_lower
    ]


def _header_declared_sex(
    header: FastaHeader | None, dfna_path: str | Path
) -> str | None:
    raw_values = _header_modifier_values(header, "sex")
    if not raw_values:
        return None
    normalized = [normalize_sex_label(v) for v in raw_values]
    if len(raw_values) > 1 and len(set(normalized)) > 1:
        raise WGSExtractError(
            f"Conflicting [sex=...] declarations in dFASTA header of {dfna_path}: "
            f"{', '.join(raw_values)}. Fix the header or declare sex with "
            "`wgsextract sample set --input FILE --sex Male|Female`."
        )
    return normalized[0]


def _header_is_uncalled_ref(header: FastaHeader | None) -> bool:
    return any(
        val.strip().lower() == "ref"
        for val in _header_modifier_values(header, "uncalled")
    )


def _dfasta_window_stats(seq: str) -> tuple[int, int, int]:
    """Return ``(called_bases, het_bases, total_bases)`` for a ``.dfna`` window."""
    total = len(seq)
    called = total - seq.count("N") - seq.count("n")
    if called <= 0:
        return 0, 0, total
    hets = sum(seq.count(ch) for ch in _DFNA_HET_CHARS)
    return called, hets, total


def _infer_dfasta_distributed_sex(reader: DiploidFastaReader) -> str | None:
    """Infer sex only from recognized full-length chrX/chrY distributed non-PAR windows.

    Requires both X and Y contigs matching one supported assembly (GRCh37, GRCh38,
    or T2T-CHM13v2.0) and consistent evidence across at least two distributed
    non-PAR windows on both chromosomes. Never treats an unknown Y length as
    non-PAR or an unassayed (missing) Y contig as Female.
    """
    x_stats: list[tuple[int, int, int]] = []
    y_stats: list[tuple[int, int, int]] = []
    if reader.indexed:
        x_name: str | None = None
        y_name: str | None = None
        for name in reader.main_contigs:
            raw_chrom, _start1, end1 = parse_region_spec(name, strict=False)
            if end1 is not None:
                continue
            kind = ploidy_contig_kind(raw_chrom)
            if kind == "X" and x_name is None:
                x_name = name
            elif kind == "Y" and y_name is None:
                y_name = name
        if x_name is None or y_name is None:
            return None
        x_entry = reader.main_contigs[x_name]
        y_entry = reader.main_contigs[y_name]
        if not same_sex_assembly(x_entry.length, y_entry.length):
            return None
        x_bounds = nonpar_interval("X", x_entry.length)
        y_bounds = nonpar_interval("Y", y_entry.length)
        if x_bounds is None or y_bounds is None:
            return None
        for start, end in coverage_windows(*x_bounds, count=4, width=500_000):
            x_stats.append(
                _dfasta_window_stats(reader.fetch_raw_slice(x_entry, start - 1, end))
            )
        for start, end in coverage_windows(*y_bounds, count=4, width=500_000):
            y_stats.append(
                _dfasta_window_stats(reader.fetch_raw_slice(y_entry, start - 1, end))
            )
    else:
        x_seq: str | None = None
        y_seq: str | None = None
        for header, seq, _ins in reader.iter_contigs():
            raw_chrom, _start1, end1 = parse_region_spec(header.name, strict=False)
            if end1 is not None:
                continue
            kind = ploidy_contig_kind(raw_chrom)
            if kind == "X" and x_seq is None:
                x_seq = seq
            elif kind == "Y" and y_seq is None:
                y_seq = seq
        if x_seq is None or y_seq is None:
            return None
        if not same_sex_assembly(len(x_seq), len(y_seq)):
            return None
        x_bounds = nonpar_interval("X", len(x_seq))
        y_bounds = nonpar_interval("Y", len(y_seq))
        if x_bounds is None or y_bounds is None:
            return None
        for start, end in coverage_windows(*x_bounds, count=4, width=500_000):
            x_stats.append(_dfasta_window_stats(x_seq[start - 1 : end]))
        for start, end in coverage_windows(*y_bounds, count=4, width=500_000):
            y_stats.append(_dfasta_window_stats(y_seq[start - 1 : end]))

    x_called = sum(c for c, _, _ in x_stats)
    x_het = sum(h for _, h, _ in x_stats)
    x_called_windows = sum(1 for c, _, _ in x_stats if c >= 50)
    x_het_windows = sum(1 for c, h, _ in x_stats if c >= 50 and h >= 1)
    y_called = sum(c for c, _, _ in y_stats)
    y_total = sum(t for _, _, t in y_stats)
    y_called_windows = sum(
        1 for c, _, t in y_stats if c >= 50 and t > 0 and (c / t) >= 0.05
    )
    y_assayed_uncalled_windows = sum(
        1 for c, _, t in y_stats if t >= 50 and (c / t) < 0.01
    )
    y_call_frac = (y_called / y_total) if y_total > 0 else 0.0
    x_het_rate = (x_het / x_called) if x_called > 0 else None

    if (
        x_called_windows >= 2
        and x_het_rate is not None
        and x_het_rate < 0.0002
        and y_called_windows >= 2
        and y_call_frac >= 0.05
    ):
        return "Male"
    if (
        x_called_windows >= 2
        and x_het_windows >= 2
        and x_het >= 2
        and x_het_rate is not None
        and x_het_rate >= 0.0002
        and y_assayed_uncalled_windows >= 2
        and y_total >= 100
        and y_call_frac < 0.01
    ):
        return "Female"
    return None


def resolve_dfasta_sex(
    dfna_path: str | Path,
    *,
    sex: str | None = None,
    ref_lengths: Mapping[str, int] | None = None,
) -> str | None:
    """Resolve sample sex (``'Male'``, ``'Female'``, or ``None``) for a ``.dfna``.

    Checks, in order: explicit ``sex`` override, sample workspace override,
    ``[sex=...]`` header metadata (rejecting conflicting duplicates), distributed
    non-PAR chrX/chrY consensus windows (skipped when ``[uncalled=ref]`` is set),
    and finally workspace-detected sex.
    """
    del ref_lengths
    if sex is not None:
        normalized = normalize_sex_label(sex)
        if normalized is None:
            raise UsageError(
                f"Unsupported sex value: {sex!r}. Expected Male or Female."
            )
        return normalized

    fact = known_sample_fact("sex", dfna_path)
    if fact is not None and fact.source == "override" and is_sex(fact.value):
        return normalize_sex_label(fact.value)

    with DiploidFastaReader(dfna_path) as reader:
        header_sex = _header_declared_sex(reader.header, dfna_path)
        if header_sex is not None:
            return header_sex
        if not _header_is_uncalled_ref(reader.header):
            inferred = _infer_dfasta_distributed_sex(reader)
            if inferred is not None:
                return inferred

    if fact is not None and is_sex(fact.value):
        return normalize_sex_label(fact.value)
    return None


def extract_dfasta_pgx_gvcf(
    dfna_path: str | Path,
    ref_fasta: str | Path,
    regions_bed: str | Path,
    out_vcf_gz: str | Path,
    *,
    sex: str | None = None,
) -> tuple[Path, str]:
    """Convert PharmCAT BED intervals of a ``.dfna`` into an indexed single-sample gVCF."""
    ref_p = Path(ref_fasta)
    if not Path(f"{ref_p}.fai").is_file() or (
        ref_p.name.lower().endswith((".gz", ".bgz"))
        and not Path(f"{ref_p}.gzi").is_file()
    ):
        with indexed_fasta_read(ref_p):
            build_fasta_indexes(ref_p)

    ref_lengths = reference_contig_lengths(str(ref_p))
    ref_contig_list = list(ref_lengths)
    segments: list[tuple[str, int, int, bool | None]] = []
    with open(regions_bed, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom, start0, end1 = parts[0], int(parts[1]), int(parts[2])
            x_len = _ref_length_for(chrom, ref_lengths)
            for seg_start1, seg_end1, is_nonpar in split_chrx_interval_by_par(
                chrom, start0 + 1, end1, x_len
            ):
                segments.append((chrom, seg_start1, seg_end1, is_nonpar))
    if not segments:
        raise WGSExtractError(f"No regions found in {regions_bed}.")

    needs_sex = any(is_nonpar is not False for _, _, _, is_nonpar in segments)
    resolved_sex = (
        resolve_dfasta_sex(dfna_path, sex=sex, ref_lengths=ref_lengths)
        if needs_sex
        else None
    )

    with DiploidFastaReader(dfna_path) as reader:
        sample_name = sanitize_vcf_sample(reader.sample)

    out_path = Path(out_vcf_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    withheld_chrx = False
    withheld_haploid_hets: list[str] = []
    with tempfile.TemporaryDirectory(dir=out_path.parent, prefix=".dfasta_pgx_") as tmp:
        work = Path(tmp)
        part_vcfs: list[Path] = []
        for idx, (chrom, seg_start1, seg_end1, is_nonpar) in enumerate(segments):
            withhold_segment = False
            haploid_contigs: set[str] | None = None
            if is_nonpar is True:
                if resolved_sex == "Male":
                    haploid_contigs = {chrom}
                elif resolved_sex != "Female":
                    withhold_segment = True
            elif is_nonpar is None and resolved_sex != "Female":
                withhold_segment = True

            raw_gvcf = work / f"reg_{idx}.g.vcf"
            if withhold_segment:
                withheld_chrx = True
                ref_chrom = match_chromosome_name(chrom, ref_contig_list)
                if ref_chrom is None or seg_start1 > ref_lengths[ref_chrom]:
                    continue
                eff_end1 = min(seg_end1, ref_lengths[ref_chrom])
                ref_base = fetch_ref_seq_str(
                    str(ref_p), f"{ref_chrom}:{seg_start1}-{seg_start1}"
                )
                if ref_base not in _SNV_BASES:
                    ref_base = "N"
                with raw_gvcf.open("w", encoding="utf-8", newline="\n") as stream:
                    write_gvcf_header(stream, str(dfna_path), ref_lengths, sample_name)
                    stream.write(
                        f"{ref_chrom}\t{seg_start1}\t.\t{ref_base}\t<NON_REF>\t.\t.\t"
                        f"END={eff_end1}\tGT\t./.\n"
                    )
            else:
                reg = f"{chrom}:{seg_start1}-{seg_end1}"
                with raw_gvcf.open("w", encoding="utf-8", newline="\n") as stream:
                    conv_stats = diploid_fasta_to_gvcf(
                        str(dfna_path),
                        str(ref_p),
                        stream,
                        sample=sample_name,
                        region=reg,
                        haploid_contigs=haploid_contigs,
                        withhold_haploid_hets=bool(haploid_contigs),
                        verify_md5=False,
                    )
                for item in conv_stats.warnings:
                    if item.startswith("haploid_het_withheld:"):
                        withheld_haploid_hets.append(
                            item.removeprefix("haploid_het_withheld:")
                        )
            part_gz = work / f"reg_{idx}.g.vcf.gz"
            run_command(["bcftools", "view", "-Oz", "-o", str(part_gz), str(raw_gvcf)])
            ensure_vcf_indexed(str(part_gz))
            part_vcfs.append(part_gz)

        if withheld_chrx:
            warn(
                "pgx_chrx_sex_unknown",
                "Sample sex could not be determined for non-PAR chrX; withholding "
                "chrX calls as explicit no-calls rather than assuming diploid ploidy. "
                "Declare sex with `wgsextract sample set --input FILE --sex Male|Female`.",
            )
        if withheld_haploid_hets:
            sample_sites = ", ".join(withheld_haploid_hets[:5])
            more = " ..." if len(withheld_haploid_hets) > 5 else ""
            warn(
                "pgx_chrx_haploid_het_withheld",
                f"Withheld {len(withheld_haploid_hets)} discordant heterozygous "
                f"dFASTA call(s) on haploid non-PAR chrX ({sample_sites}{more}) as "
                "explicit no-calls; verify the declared sample sex.",
                count=len(withheld_haploid_hets),
            )

        if not part_vcfs:
            empty_gvcf = work / "empty.g.vcf"
            with empty_gvcf.open("w", encoding="utf-8", newline="\n") as stream:
                write_gvcf_header(stream, str(dfna_path), ref_lengths, sample_name)
            run_command(
                ["bcftools", "view", "-Oz", "-o", str(out_path), str(empty_gvcf)]
            )
        elif len(part_vcfs) == 1:
            run_command(
                ["bcftools", "view", "-Oz", "-o", str(out_path), str(part_vcfs[0])]
            )
        else:
            run_command(
                [
                    "bcftools",
                    "concat",
                    "-a",
                    "-D",
                    "-Oz",
                    "-o",
                    str(out_path),
                    *(str(p) for p in part_vcfs),
                ]
            )
        ensure_vcf_indexed(str(out_path))
    return out_path, sample_name
