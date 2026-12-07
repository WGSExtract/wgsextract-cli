"""Trio/duo Mendelian phasing of a diploid consensus FASTA (``.dfna``) into two haploid FASTAs.

Phases a child's ``.dfna`` / ``.dfna.gz`` into maternal (``<stem>_maternal.hfna.gz``)
and paternal (``<stem>_paternal.hfna.gz``) coordinate-preserving haploid consensus
FASTAs using one or both parent ``.dfna`` files, with full support for:
- Autosomal SNVs, deletions (``-`` / ``BDHV``), and anchored insertion contigs
- Uniparental inheritance on ``chrM`` (maternal) and ``chrY`` (paternal)
- PAR-aware maternal hemizygous ``chrX`` transmission when the proband is male
- Configurable unphased-site representation (``iupac`` default or ``n``)
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any

from wgsextract_cli.core.atomic_output import safe_output
from wgsextract_cli.core.chromosomes import match_chromosome_name, strip_chr_prefix
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.sex_inference import nonpar_interval
from wgsextract_cli.core.utils import UsageError, WGSExtractError, popen

from ._io import (
    InsertionContig,
    parse_region_spec,
)
from .diploid_codes import (
    DIPLOID_FASTA_FORMAT_VERSION,
    INSERTION_FLAG_LOWER,
    decode_diploid_base,
    decode_insertion_seq,
    encode_insertion_pair,
)
from .reader import DiploidFastaReader, is_dfasta_path

_CHUNK_SIZE = 250_000
_FAST_HOM_BYTES = frozenset(b"ACGT")
_HOM_UPPER = frozenset({"A", "C", "G", "T", "-"})
_FAST_HOM_SET = frozenset("ACGT")


@dataclass
class ContigPhaseStats:
    """Phasing counters for one reference contig."""

    contig: str
    length: int = 0
    mode: str = "diploid"  # diploid | maternal_only | paternal_only | male_x_par
    called: int = 0
    unread: int = 0
    homozygous: int = 0
    het_total: int = 0
    het_phased: int = 0
    het_unphased: int = 0
    mendelian_violations: int = 0
    ins_phased: int = 0
    ins_unphased: int = 0

    @property
    def phase_rate(self) -> float | None:
        if self.het_total == 0:
            return None
        return self.het_phased / self.het_total

    def to_dict(self) -> dict[str, Any]:
        rate = self.phase_rate
        return {
            "contig": self.contig,
            "length": self.length,
            "mode": self.mode,
            "called": self.called,
            "unread": self.unread,
            "homozygous": self.homozygous,
            "het_total": self.het_total,
            "het_phased": self.het_phased,
            "het_unphased": self.het_unphased,
            "phase_rate": round(rate, 6) if rate is not None else None,
            "mendelian_violations": self.mendelian_violations,
            "ins_phased": self.ins_phased,
            "ins_unphased": self.ins_unphased,
        }


@dataclass
class PhaseResult:
    """Complete summary of a ``raw phase`` run."""

    proband_path: str
    proband_sample: str
    mother_path: str | None
    mother_sample: str | None
    father_path: str | None
    father_sample: str | None
    build: str | None
    proband_male: bool
    unphased_mode: str
    region: str | None
    maternal_path: str
    paternal_path: str
    totals: ContigPhaseStats
    contigs: list[ContigPhaseStats] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "proband": {"path": self.proband_path, "sample": self.proband_sample},
            "mother": (
                {"path": self.mother_path, "sample": self.mother_sample}
                if self.mother_path
                else None
            ),
            "father": (
                {"path": self.father_path, "sample": self.father_sample}
                if self.father_path
                else None
            ),
            "build": self.build,
            "proband_male": self.proband_male,
            "unphased_mode": self.unphased_mode,
            "region": self.region,
            "maternal_fasta": self.maternal_path,
            "paternal_fasta": self.paternal_path,
            "totals": self.totals.to_dict(),
            "contigs": [c.to_dict() for c in self.contigs],
        }


@contextlib.contextmanager
def _fasta_writer(
    dest: Path, *, compress: bool, threads: str | None
) -> Iterator[IO[str]]:
    """Open an atomic plain or BGZF-compressed FASTA stream."""
    with safe_output(str(dest)) as staged:
        if not compress:
            with open(staged, "w", encoding="utf-8", newline="\n") as fh:
                yield fh
            return
        cmd = ["bgzip", "-c"]
        if threads:
            cmd = ["bgzip", "--threads", str(threads), "-c"]
        with open(staged, "wb") as raw_out, tempfile.TemporaryFile() as err:
            proc = popen(cmd, stdin=subprocess.PIPE, stdout=raw_out, stderr=err)
            assert proc.stdin is not None
            wrapper = io.TextIOWrapper(proc.stdin, encoding="utf-8", newline="\n")
            failed = False
            try:
                yield wrapper
            except BaseException:
                failed = True
                raise
            finally:
                try:
                    wrapper.close()
                except BrokenPipeError:
                    pass
                finally:
                    rc = proc.wait()
            if not failed and rc != 0:
                err.seek(0)
                raise WGSExtractError(
                    "bgzip compression failed: "
                    + err.read().decode(errors="replace").strip()[-1000:]
                )


def _norm_chrom_key(name: str) -> str:
    bare = strip_chr_prefix(name).upper()
    if bare in {"M", "MT"}:
        return "MT"
    return bare


def _detect_proband_male(reader: DiploidFastaReader) -> bool:
    """True when proband carries >=5% called bases on chrY."""
    if reader.indexed:
        chr_y = reader.resolve_contig("Y")
        if chr_y is None:
            return False
        entry = reader.main_contigs[chr_y]
        if entry.length == 0:
            return False
        # Sample up to 4 windows of 250 kb across chrY (or full contig if small).
        if entry.length <= 1_000_000:
            seq = reader.fetch_raw_slice(entry, 0, entry.length)
            called = len(seq) - seq.count("N") - seq.count("n")
            return called >= 20 and (called / len(seq)) >= 0.05
        step = entry.length // 5
        called = total = 0
        for idx in range(1, 5):
            lo = idx * step
            hi = min(entry.length, lo + 250_000)
            seg = reader.fetch_raw_slice(entry, lo, hi)
            called += len(seg) - seg.count("N") - seg.count("n")
            total += len(seg)
        return total > 0 and called >= 50 and (called / total) >= 0.05
    for header, seq, _ins in reader.iter_contigs():
        if _norm_chrom_key(header.name) == "Y" and len(seq) > 0:
            called = len(seq) - seq.count("N") - seq.count("n")
            return called >= 20 and (called / len(seq)) >= 0.05
    return False


def _decode_parent_alleles(ch: str | None) -> tuple[str, str] | None:
    """Return ``(a1, a2)`` for a called parent base, else None if absent/unread."""
    if not ch or ch in ("N", "n"):
        return None
    return decode_diploid_base(ch)


def _phase_diploid_base(
    child_u: str,
    m_ch: str | None,
    f_ch: str | None,
    *,
    unphased_char: str,
    stats: ContigPhaseStats,
) -> tuple[str, str]:
    """Phase one non-N diploid base ``child_u`` using optional parent bases."""
    stats.called += 1
    c1, c2 = decode_diploid_base(child_u)
    m_alleles = _decode_parent_alleles(m_ch)
    f_alleles = _decode_parent_alleles(f_ch)

    if c1 == c2:
        stats.homozygous += 1
        if (m_alleles is not None and c1 not in m_alleles) or (
            f_alleles is not None and c1 not in f_alleles
        ):
            stats.mendelian_violations += 1
        return c1, c1

    stats.het_total += 1
    opt1 = (m_alleles is None or c1 in m_alleles) and (
        f_alleles is None or c2 in f_alleles
    )
    opt2 = (m_alleles is None or c2 in m_alleles) and (
        f_alleles is None or c1 in f_alleles
    )
    if opt1 and not opt2:
        stats.het_phased += 1
        return c1, c2
    if opt2 and not opt1:
        stats.het_phased += 1
        return c2, c1
    if opt1 and opt2:
        stats.het_unphased += 1
        out = child_u if unphased_char == "iupac" else "N"
        return out, out
    stats.mendelian_violations += 1
    out = child_u if unphased_char == "iupac" else "N"
    return out, out


def _parent_insertion_alleles(
    parent_ch: str | None,
    parent_ins: InsertionContig | None,
) -> tuple[str, str] | None:
    """Return ``(ins1, ins2)`` insertion alleles at a parent position, or None if unread."""
    if not parent_ch or parent_ch in ("N", "n"):
        return None
    if parent_ch not in INSERTION_FLAG_LOWER or parent_ins is None:
        return ("", "")
    if parent_ins.alleles is not None:
        return parent_ins.alleles
    return decode_insertion_seq(parent_ins.seq)


def _phase_insertion_alleles(
    child_ins: InsertionContig,
    m_ch: str | None,
    m_ins: InsertionContig | None,
    f_ch: str | None,
    f_ins: InsertionContig | None,
    *,
    unphased_mode: str,
    stats: ContigPhaseStats,
) -> tuple[str | None, str | None]:
    """Resolve ``(mat_ins_seq, pat_ins_seq)`` for a child insertion contig."""
    if child_ins.alleles is not None:
        c1, c2 = child_ins.alleles
    else:
        c1, c2 = decode_insertion_seq(child_ins.seq)

    if c1 == c2:
        return (c1 or None), (c2 or None)

    m_pair = _parent_insertion_alleles(m_ch, m_ins)
    f_pair = _parent_insertion_alleles(f_ch, f_ins)
    opt1 = (m_pair is None or c1 in m_pair) and (f_pair is None or c2 in f_pair)
    opt2 = (m_pair is None or c2 in m_pair) and (f_pair is None or c1 in f_pair)

    if opt1 and not opt2:
        stats.ins_phased += 1
        return (c1 or None), (c2 or None)
    if opt2 and not opt1:
        stats.ins_phased += 1
        return (c2 or None), (c1 or None)

    stats.ins_unphased += 1
    if unphased_mode == "n":
        return None, None
    unphased_encoded = encode_insertion_pair(c1, c2) or child_ins.seq
    return unphased_encoded, unphased_encoded


def _write_wrapped(fh: IO[str], seq: str, col: int) -> int:
    """Write ``seq`` wrapped at 80 characters, returning updated column offset."""
    pos = 0
    n = len(seq)
    if col > 0 and n > 0:
        take = min(80 - col, n)
        fh.write(seq[:take])
        col += take
        pos = take
        if col == 80:
            fh.write("\n")
            col = 0
    while pos < n:
        end = pos + 80
        chunk = seq[pos:end]
        fh.write(chunk)
        if len(chunk) == 80:
            fh.write("\n")
            col = 0
        else:
            col = len(chunk)
        pos = end
    return col


def _load_unindexed_map(
    reader: DiploidFastaReader | None,
) -> dict[str, tuple[str, dict[int, InsertionContig]]]:
    """Load all contigs into memory for unindexed parent/child files."""
    if reader is None or reader.indexed:
        return {}
    out: dict[str, tuple[str, dict[int, InsertionContig]]] = {}
    for header, seq, ins_map in reader.iter_contigs():
        out[header.name] = (seq, ins_map)
    return out


def _fetch_parent_slice(
    reader: DiploidFastaReader | None,
    unindexed_map: dict[str, tuple[str, dict[int, InsertionContig]]],
    contig: str,
    start0: int,
    end0: int,
) -> tuple[str | None, dict[int, InsertionContig]]:
    """Fetch ``(raw_slice, insertions_in_slice)`` for a parent contig slice."""
    if reader is None:
        return None, {}
    if reader.indexed:
        resolved = reader.resolve_contig(contig)
        if resolved is None:
            return None, {}
        entry = reader.main_contigs[resolved]
        if end0 > entry.length:
            return None, {}
        seq = reader.fetch_raw_slice(entry, start0, end0)
        ins_map: dict[int, InsertionContig] = {}
        if not seq.isupper():
            for idx, ch in enumerate(seq):
                if ch in INSERTION_FLAG_LOWER:
                    pos1 = start0 + idx + 1
                    ins = reader.fetch_insertion(resolved, pos1)
                    if ins is not None:
                        ins_map[pos1] = ins
        return seq, ins_map
    matched = match_chromosome_name(contig, list(unindexed_map))
    if matched is None:
        return None, {}
    full_seq, full_ins = unindexed_map[matched]
    if end0 > len(full_seq):
        return None, {}
    sub_ins = {p: ins for p, ins in full_ins.items() if start0 + 1 <= p <= end0}
    return full_seq[start0:end0], sub_ins


def _phase_chunk(
    contig: str,
    start0: int,
    c_seq: str,
    c_ins: dict[int, InsertionContig],
    m_seq: str | None,
    m_ins: dict[int, InsertionContig],
    f_seq: str | None,
    f_ins: dict[int, InsertionContig],
    *,
    mode: str,
    x_nonpar: tuple[int, int] | None,
    unphased_mode: str,
    stats: ContigPhaseStats,
    mat_insertions: list[tuple[str, int, str]],
    pat_insertions: list[tuple[str, int, str]],
) -> tuple[str, str]:
    """Phase one slice ``[start0, start0 + len(c_seq))`` and return ``(mat_seq, pat_seq)``."""
    n = len(c_seq)

    # Fast path for diploid chunks where child == available parents and all bases are ACGT.
    if (
        mode == "diploid"
        and c_seq.isupper()
        and (m_seq is None or m_seq == c_seq)
        and (f_seq is None or f_seq == c_seq)
        and set(c_seq) <= _FAST_HOM_SET
    ):
        stats.called += n
        stats.homozygous += n
        return c_seq, c_seq

    mat_chars: list[str] = []
    pat_chars: list[str] = []

    for idx, ch in enumerate(c_seq):
        pos1 = start0 + idx + 1
        m_ch = m_seq[idx] if m_seq is not None else None
        f_ch = f_seq[idx] if f_seq is not None else None

        if ch in ("N", "n"):
            stats.unread += 1
            mat_chars.append("N")
            pat_chars.append("N")
            continue

        # Determine effective inheritance mode for this position.
        eff_mode = mode
        if mode == "male_x_par" and x_nonpar is not None:
            eff_mode = (
                "maternal_only" if x_nonpar[0] <= pos1 <= x_nonpar[1] else "diploid"
            )

        has_ins = ch in INSERTION_FLAG_LOWER
        ch_u = ch.upper()

        if eff_mode == "maternal_only":
            stats.called += 1
            stats.homozygous += 1
            m_alleles = _decode_parent_alleles(m_ch)
            c1, c2 = decode_diploid_base(ch_u)
            if c1 == c2 and m_alleles is not None and c1 not in m_alleles:
                stats.mendelian_violations += 1
            mat_out = ch
            pat_out = "N"
            if has_ins and (ins_obj := c_ins.get(pos1)) is not None:
                mat_insertions.append((contig, pos1, ins_obj.seq))
            mat_chars.append(mat_out)
            pat_chars.append(pat_out)
            continue

        if eff_mode == "paternal_only":
            stats.called += 1
            stats.homozygous += 1
            f_alleles = _decode_parent_alleles(f_ch)
            c1, c2 = decode_diploid_base(ch_u)
            if c1 == c2 and f_alleles is not None and c1 not in f_alleles:
                stats.mendelian_violations += 1
            mat_out = "N"
            pat_out = ch
            if has_ins and (ins_obj := c_ins.get(pos1)) is not None:
                pat_insertions.append((contig, pos1, ins_obj.seq))
            mat_chars.append(mat_out)
            pat_chars.append(pat_out)
            continue

        # Diploid Mendelian phasing
        mat_b, pat_b = _phase_diploid_base(
            ch_u, m_ch, f_ch, unphased_char=unphased_mode, stats=stats
        )
        if has_ins and (ins_obj := c_ins.get(pos1)) is not None:
            mat_ins_seq, pat_ins_seq = _phase_insertion_alleles(
                ins_obj,
                m_ch,
                m_ins.get(pos1),
                f_ch,
                f_ins.get(pos1),
                unphased_mode=unphased_mode,
                stats=stats,
            )
            if mat_ins_seq and mat_b.upper() not in ("N", "-"):
                mat_b = mat_b.lower()
                mat_insertions.append((contig, pos1, mat_ins_seq))
            if pat_ins_seq and pat_b.upper() not in ("N", "-"):
                pat_b = pat_b.lower()
                pat_insertions.append((contig, pos1, pat_ins_seq))

        mat_chars.append(mat_b)
        pat_chars.append(pat_b)

    return "".join(mat_chars), "".join(pat_chars)


def _build_haploid_header(
    contig: str,
    length: int,
    haplotype: str,
    *,
    is_first: bool,
    proband: str,
    mother: str | None,
    father: str | None,
    ref_code: str | None,
    m5: str | None,
) -> str:
    tags: list[str] = []
    if is_first:
        tags.append(f"[format={DIPLOID_FASTA_FORMAT_VERSION}]")
        tags.append("[assembly_type=haploid]")
        tags.append(f"[haplotype={haplotype}]")
        tags.append(f"[name={proband}_{haplotype}]")
        tags.append(f"[proband={proband}]")
        if mother:
            tags.append(f"[mother={mother}]")
        if father:
            tags.append(f"[father={father}]")
        if ref_code:
            tags.append(f"[reference={ref_code}]")
    else:
        tags.append(f"[haplotype={haplotype}]")
    tags.append(f"[LN={length}]")
    if m5:
        tags.append(f"[M5={m5}]")
    return f">{contig} {' '.join(tags)}\n"


def phase_dfasta_trio(
    proband_path: str | Path,
    *,
    mother_path: str | Path | None = None,
    father_path: str | Path | None = None,
    maternal_out: str | Path,
    paternal_out: str | Path,
    region: str | None = None,
    unphased: str = "iupac",
    compress: bool = True,
    threads: str | None = None,
) -> PhaseResult:
    """Phase ``proband_path`` into maternal and paternal haploid FASTAs."""
    if mother_path is None and father_path is None:
        raise UsageError(
            "raw phase requires at least one parent dFASTA (--mother and/or --father)."
        )
    if unphased not in ("iupac", "n"):
        raise UsageError("--unphased must be 'iupac' or 'n'.")
    for label, p in (
        ("--input", proband_path),
        ("--mother", mother_path),
        ("--father", father_path),
    ):
        if p is not None and not is_dfasta_path(p):
            raise UsageError(
                f"{label} ({p}) must be a diploid consensus FASTA (.dfna / .dfna.gz)."
            )

    mat_dest = Path(maternal_out)
    pat_dest = Path(paternal_out)
    mat_dest.parent.mkdir(parents=True, exist_ok=True)
    pat_dest.parent.mkdir(parents=True, exist_ok=True)

    with (
        DiploidFastaReader(proband_path) as proband_reader,
        DiploidFastaReader(mother_path)
        if mother_path is not None
        else contextlib.nullcontext(None) as mother_reader,
        DiploidFastaReader(father_path)
        if father_path is not None
        else contextlib.nullcontext(None) as father_reader,
    ):
        proband_sample = proband_reader.sample
        mother_sample = mother_reader.sample if mother_reader is not None else None
        father_sample = father_reader.sample if father_reader is not None else None
        build = proband_reader.build
        ref_code = proband_reader.reference_code
        proband_male = _detect_proband_male(proband_reader)

        # Validate parent builds don't blatantly conflict when both are known.
        for label, preader in (("mother", mother_reader), ("father", father_reader)):
            if (
                preader is not None
                and build
                and preader.build
                and build != preader.build
            ):
                raise UsageError(
                    f"Build mismatch: proband is {build}, but {label} is {preader.build}."
                )

        mother_unindexed = _load_unindexed_map(mother_reader)
        father_unindexed = _load_unindexed_map(father_reader)

        # Build list of (contig, start0, end0, m5, unindexed_seq_or_None, unindexed_ins)
        contigs_plan: list[
            tuple[str, int, int, str | None, str | None, dict[int, InsertionContig]]
        ] = []
        if proband_reader.indexed:
            known = set(proband_reader.main_contigs)
            filter_chrom: str | None = None
            filter_start1 = 1
            filter_end1: int | None = None
            if region:
                raw_c, filter_start1, filter_end1 = parse_region_spec(
                    region, known_contigs=known
                )
                filter_chrom = proband_reader.resolve_contig(raw_c)
                if filter_chrom is None:
                    raise UsageError(f"Region contig '{raw_c}' not found in proband.")
            for name, entry in proband_reader.main_contigs.items():
                if filter_chrom is not None and name != filter_chrom:
                    continue
                s0 = (filter_start1 - 1) if filter_chrom == name else 0
                e0 = (
                    min(entry.length, filter_end1)
                    if (filter_chrom == name and filter_end1 is not None)
                    else entry.length
                )
                if s0 >= e0:
                    continue
                hdr = proband_reader.fetch_header_for_entry(entry)
                contigs_plan.append((name, s0, e0, hdr.modifiers.get("M5"), None, {}))
        else:
            all_contigs = list(proband_reader.iter_contigs())
            known = {h.name for h, _, _ in all_contigs}
            filter_chrom = None
            filter_start1 = 1
            filter_end1 = None
            if region:
                raw_c, filter_start1, filter_end1 = parse_region_spec(
                    region, known_contigs=known
                )
                filter_chrom = match_chromosome_name(raw_c, list(known))
                if filter_chrom is None:
                    raise UsageError(f"Region contig '{raw_c}' not found in proband.")
            for hdr, seq, ins_map in all_contigs:
                if filter_chrom is not None and hdr.name != filter_chrom:
                    continue
                s0 = (filter_start1 - 1) if filter_chrom == hdr.name else 0
                e0 = (
                    min(len(seq), filter_end1)
                    if (filter_chrom == hdr.name and filter_end1 is not None)
                    else len(seq)
                )
                if s0 >= e0:
                    continue
                contigs_plan.append(
                    (hdr.name, s0, e0, hdr.modifiers.get("M5"), seq, ins_map)
                )

        if not contigs_plan:
            raise WGSExtractError(f"No contigs matched in {proband_path}.")

        contig_stats: list[ContigPhaseStats] = []
        mat_insertions: list[tuple[str, int, str]] = []
        pat_insertions: list[tuple[str, int, str]] = []

        with (
            _fasta_writer(mat_dest, compress=compress, threads=threads) as mat_fh,
            _fasta_writer(pat_dest, compress=compress, threads=threads) as pat_fh,
        ):
            for idx_c, (name, s0, e0, m5, u_seq, u_ins) in enumerate(contigs_plan):
                key = _norm_chrom_key(name)
                full_len = (
                    proband_reader.main_contigs[name].length
                    if proband_reader.indexed
                    else len(u_seq or "")
                )
                x_nonpar: tuple[int, int] | None = None
                if key == "MT":
                    mode = "maternal_only"
                elif key == "Y":
                    mode = "paternal_only"
                elif key == "X" and proband_male:
                    x_nonpar = nonpar_interval("X", full_len)
                    mode = "male_x_par" if x_nonpar is not None else "maternal_only"
                else:
                    mode = "diploid"

                out_name = (
                    name if (s0 == 0 and e0 == full_len) else f"{name}:{s0 + 1}-{e0}"
                )
                c_stats = ContigPhaseStats(contig=out_name, length=e0 - s0, mode=mode)
                mat_fh.write(
                    _build_haploid_header(
                        out_name,
                        e0 - s0,
                        "maternal",
                        is_first=idx_c == 0,
                        proband=proband_sample,
                        mother=mother_sample,
                        father=father_sample,
                        ref_code=ref_code,
                        m5=m5 if (s0 == 0 and e0 == full_len) else None,
                    )
                )
                pat_fh.write(
                    _build_haploid_header(
                        out_name,
                        e0 - s0,
                        "paternal",
                        is_first=idx_c == 0,
                        proband=proband_sample,
                        mother=mother_sample,
                        father=father_sample,
                        ref_code=ref_code,
                        m5=m5 if (s0 == 0 and e0 == full_len) else None,
                    )
                )

                mat_col = 0
                pat_col = 0
                for chunk_s0 in range(s0, e0, _CHUNK_SIZE):
                    chunk_e0 = min(e0, chunk_s0 + _CHUNK_SIZE)
                    if proband_reader.indexed:
                        entry = proband_reader.main_contigs[name]
                        c_seq = proband_reader.fetch_raw_slice(
                            entry, chunk_s0, chunk_e0
                        )
                        c_ins: dict[int, InsertionContig] = {}
                        if not c_seq.isupper():
                            for off, ch in enumerate(c_seq):
                                if ch in INSERTION_FLAG_LOWER:
                                    p1 = chunk_s0 + off + 1
                                    ins = proband_reader.fetch_insertion(name, p1)
                                    if ins is not None:
                                        c_ins[p1] = ins
                    else:
                        assert u_seq is not None
                        c_seq = u_seq[chunk_s0:chunk_e0]
                        c_ins = {
                            p: ins
                            for p, ins in u_ins.items()
                            if chunk_s0 + 1 <= p <= chunk_e0
                        }

                    m_seq, m_ins = _fetch_parent_slice(
                        mother_reader, mother_unindexed, name, chunk_s0, chunk_e0
                    )
                    f_seq, f_ins = _fetch_parent_slice(
                        father_reader, father_unindexed, name, chunk_s0, chunk_e0
                    )
                    mat_chunk, pat_chunk = _phase_chunk(
                        name,
                        chunk_s0,
                        c_seq,
                        c_ins,
                        m_seq,
                        m_ins,
                        f_seq,
                        f_ins,
                        mode=mode,
                        x_nonpar=x_nonpar,
                        unphased_mode=unphased,
                        stats=c_stats,
                        mat_insertions=mat_insertions,
                        pat_insertions=pat_insertions,
                    )
                    mat_col = _write_wrapped(mat_fh, mat_chunk, mat_col)
                    pat_col = _write_wrapped(pat_fh, pat_chunk, pat_col)
                if mat_col > 0:
                    mat_fh.write("\n")
                if pat_col > 0:
                    pat_fh.write("\n")
                contig_stats.append(c_stats)

            # Write phased insertion contigs for each haplotype.
            for chrom, pos1, seq in mat_insertions:
                mat_fh.write(
                    f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [haplotype=maternal] [LN={len(seq)}]\n"
                )
                for i in range(0, len(seq), 80):
                    mat_fh.write(seq[i : i + 80] + "\n")
            for chrom, pos1, seq in pat_insertions:
                pat_fh.write(
                    f">{chrom}_{pos1} [anchor={chrom}:{pos1}] [haplotype=paternal] [LN={len(seq)}]\n"
                )
                for i in range(0, len(seq), 80):
                    pat_fh.write(seq[i : i + 80] + "\n")

    build_fasta_indexes(mat_dest)
    build_fasta_indexes(pat_dest)

    totals = ContigPhaseStats(contig="TOTAL", mode="summary")
    for c in contig_stats:
        totals.length += c.length
        totals.called += c.called
        totals.unread += c.unread
        totals.homozygous += c.homozygous
        totals.het_total += c.het_total
        totals.het_phased += c.het_phased
        totals.het_unphased += c.het_unphased
        totals.mendelian_violations += c.mendelian_violations
        totals.ins_phased += c.ins_phased
        totals.ins_unphased += c.ins_unphased

    return PhaseResult(
        proband_path=str(proband_path),
        proband_sample=proband_sample,
        mother_path=str(mother_path) if mother_path is not None else None,
        mother_sample=mother_sample,
        father_path=str(father_path) if father_path is not None else None,
        father_sample=father_sample,
        build=build,
        proband_male=proband_male,
        unphased_mode=unphased,
        region=region,
        maternal_path=str(mat_dest),
        paternal_path=str(pat_dest),
        totals=totals,
        contigs=contig_stats,
    )
