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
from wgsextract_cli.core.utils import WGSExtractError, run_command
from wgsextract_cli.core.variant_confidence import Thresholds
from wgsextract_cli.core.variant_files import ensure_vcf_indexed

from ._io import InsertionContig, sanitize_vcf_sample
from .diploid_codes import (
    HET_DELETION_CODES,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
    decode_insertion_seq,
)
from .fasta_to_gvcf import diploid_fasta_to_gvcf
from .reader import DiploidFastaReader

if TYPE_CHECKING:
    from wgsextract_cli.core.pgs import IntervalIndex

_SNV_BASES = frozenset({"A", "C", "G", "T"})
_SNV_CODES = frozenset({"A", "C", "G", "T", "R", "Y", "S", "W", "K", "M"})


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


def extract_dfasta_pgx_gvcf(
    dfna_path: str | Path,
    ref_fasta: str | Path,
    regions_bed: str | Path,
    out_vcf_gz: str | Path,
) -> tuple[Path, str]:
    """Convert PharmCAT BED intervals of a ``.dfna`` into an indexed single-sample gVCF."""
    ref_p = Path(ref_fasta)
    if not Path(f"{ref_p}.fai").is_file() or (
        ref_p.name.lower().endswith((".gz", ".bgz"))
        and not Path(f"{ref_p}.gzi").is_file()
    ):
        with indexed_fasta_read(ref_p):
            build_fasta_indexes(ref_p)

    regions: list[str] = []
    with open(regions_bed, encoding="utf-8") as fh:
        for line in fh:
            if not line.strip() or line.startswith(("#", "track", "browser")):
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) < 3:
                continue
            chrom, start0, end1 = parts[0], int(parts[1]), int(parts[2])
            regions.append(f"{chrom}:{start0 + 1}-{end1}")
    if not regions:
        raise WGSExtractError(f"No regions found in {regions_bed}.")

    with DiploidFastaReader(dfna_path) as reader:
        sample_name = sanitize_vcf_sample(reader.sample)

    out_path = Path(out_vcf_gz)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_path.parent, prefix=".dfasta_pgx_") as tmp:
        work = Path(tmp)
        part_vcfs: list[Path] = []
        for idx, reg in enumerate(regions):
            raw_gvcf = work / f"reg_{idx}.g.vcf"
            with raw_gvcf.open("w", encoding="utf-8", newline="\n") as stream:
                diploid_fasta_to_gvcf(
                    str(dfna_path),
                    str(ref_p),
                    stream,
                    sample=sample_name,
                    region=reg,
                    verify_md5=False,
                )
            part_gz = work / f"reg_{idx}.g.vcf.gz"
            run_command(["bcftools", "view", "-Oz", "-o", str(part_gz), str(raw_gvcf)])
            ensure_vcf_indexed(str(part_gz))
            part_vcfs.append(part_gz)

        if len(part_vcfs) == 1:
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
