"""Allele phasing tables, FASTA writers, and result models for ``cfasta_phase``."""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

import tempfile
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import IO, Any

import numpy as np

from wgsextract_cli.core.atomic_output import (
    output_publication_scope,
    publish_output_set,
)
from wgsextract_cli.core.fasta_index import build_fasta_indexes
from wgsextract_cli.core.paths import append_suffix
from wgsextract_cli.core.raw._io import InsertionContig, write_wrapped_sequence
from wgsextract_cli.core.raw.consensus_codes import (
    _CODE_TO_PAIR,
    INSERTION_FLAG_LOWER,
    INSERTION_FLAG_UPPER,
    _format_modifiers,
    decode_insertion_seq,
    format_insertion_header,
    insertion_needs_allele_metadata,
)
from wgsextract_cli.core.utils import run_command

CANONICAL_HOM_BYTES = frozenset(b"ACGT")


@dataclass
class ContigPhaseStats:
    """Per-contig Mendelian phasing counts."""

    contig: str
    length: int
    mode: str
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
        return (self.het_phased / self.het_total) if self.het_total else None

    def to_dict(self) -> dict[str, Any]:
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
            "phase_rate": round(self.phase_rate, 6)
            if self.phase_rate is not None
            else None,
            "mendelian_violations": self.mendelian_violations,
            "ins_phased": self.ins_phased,
            "ins_unphased": self.ins_unphased,
        }


@dataclass
class PhaseResult:
    """Summary returned by :func:`phase_cfasta_trio`."""

    proband_sample: str
    mother_sample: str | None
    father_sample: str | None
    build: str | None
    proband_male: bool
    maternal_path: str
    paternal_path: str
    unphased_mode: str
    region: str | None = None
    contigs: list[ContigPhaseStats] = field(default_factory=list)
    totals: ContigPhaseStats = field(
        default_factory=lambda: ContigPhaseStats(contig="TOTAL", length=0, mode="all")
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            "proband_sample": self.proband_sample,
            "mother_sample": self.mother_sample,
            "father_sample": self.father_sample,
            "build": self.build,
            "proband_male": self.proband_male,
            "maternal_path": self.maternal_path,
            "paternal_path": self.paternal_path,
            "unphased_mode": self.unphased_mode,
            "region": self.region,
            "totals": self.totals.to_dict(),
            "contigs": [c.to_dict() for c in self.contigs],
        }


def build_contig_header(
    chrom: str,
    length: int,
    *,
    first: bool,
    haplotype_label: str,
    proband_sample: str,
    format_version: str,
    mother_sample: str | None = None,
    father_sample: str | None = None,
    build: str | None = None,
) -> str:
    """Format a sanitized GenBank-style haploid ``.cfa`` reference contig header."""
    mods: dict[str, str] = {}
    if first:
        mods["format"] = format_version
        mods["assembly_type"] = "haploid"
        mods["haplotype"] = haplotype_label
        mods["name"] = f"{proband_sample}_{haplotype_label}"
        mods["proband"] = proband_sample
        if mother_sample:
            mods["mother"] = mother_sample
        if father_sample:
            mods["father"] = father_sample
        if build:
            mods["reference"] = build
    mods["LN"] = str(length)
    return f">{chrom}{_format_modifiers(mods)}\n"


class HaploidFastaWriter:
    """Buffered atomic writer for haploid ``.cfa`` / ``.cfa.gz`` staged in a temp directory."""

    def __init__(self, target: Path, *, compress: bool, threads: int | str = 1) -> None:
        self.target = target
        self.compress = compress
        self.threads = max(1, int(threads))
        self._tmpdir = tempfile.TemporaryDirectory(
            dir=target.parent, prefix=f".wgse_{target.stem}_"
        )
        self._plain_path = Path(self._tmpdir.name) / "out.cfa"
        self._handle: IO[str] = self._plain_path.open(
            "w", encoding="utf-8", newline="\n"
        )
        self._col = 0
        self._trailing_insertions: list[
            tuple[str, int, str, tuple[str, str] | None, tuple[str, str] | None]
        ] = []

    def write_raw(self, text: str) -> None:
        self._handle.write(text)
        self._col = 0

    def _write_text_chunk(self, text: str) -> None:
        idx = 0
        n = len(text)
        while idx < n:
            take = min(80 - self._col, n - idx)
            self._handle.write(text[idx : idx + take])
            idx += take
            self._col += take
            if self._col >= 80:
                self._handle.write("\n")
                self._col = 0

    def write_sequence_chunk(self, seq: bytes | bytearray | memoryview | str) -> None:
        n = len(seq)
        if n == 0:
            return
        if isinstance(seq, str):
            try:
                data: bytes | bytearray | memoryview = seq.encode("ascii")
            except UnicodeEncodeError:
                self._write_text_chunk(seq)
                return
        elif isinstance(seq, memoryview):
            data = seq if seq.c_contiguous else seq.tobytes()
            if int(np.frombuffer(data, dtype=np.uint8).max()) > 127:
                bytes(data).decode("ascii")
        else:
            if not seq.isascii():
                seq.decode("ascii")
            data = seq
        mv = memoryview(data)
        offset = 0
        if self._col > 0:
            take = min(80 - self._col, n)
            self._handle.write(bytes(mv[:take]).decode("ascii"))
            offset = take
            self._col += take
            if self._col >= 80:
                self._handle.write("\n")
                self._col = 0
        rem = n - offset
        n_lines = rem // 80
        if n_lines > 0:
            body_end = offset + n_lines * 80
            arr = np.frombuffer(mv[offset:body_end], dtype=np.uint8).reshape(
                n_lines, 80
            )
            wrapped = np.empty((n_lines, 81), dtype=np.uint8)
            wrapped[:, :80] = arr
            wrapped[:, 80] = 10  # '\n'
            self._handle.write(wrapped.tobytes().decode("ascii"))
            offset = body_end
        if offset < n:
            self._handle.write(bytes(mv[offset:]).decode("ascii"))
            self._col = n - offset

    def finish_contig(self) -> None:
        if self._col > 0:
            self._handle.write("\n")
            self._col = 0

    def queue_insertion(
        self,
        chrom: str,
        pos1: int,
        seq: str,
        *,
        alleles: tuple[str, str] | None = None,
        anchor_alleles: tuple[str, str] | None = None,
    ) -> None:
        self._trailing_insertions.append((chrom, pos1, seq, alleles, anchor_alleles))

    def flush_insertions(self) -> None:
        for chrom, pos1, seq, alleles, anchor_alleles in self._trailing_insertions:
            header = format_insertion_header(
                chrom,
                pos1,
                len(seq),
                alleles=alleles,
                anchor_alleles=anchor_alleles,
            )
            self._handle.write(header + "\n")
            write_wrapped_sequence(self._handle, seq)
        self._trailing_insertions.clear()

    def stage(self) -> dict[Path, Path]:
        """Finish the FASTA and its indexes without replacing any results."""
        self._handle.close()
        staged = self._plain_path
        if self.compress:
            staged = append_suffix(self._plain_path, ".gz")
            with staged.open("wb") as out_fh:
                run_command(
                    ["bgzip", "-@", str(self.threads), "-c", str(self._plain_path)],
                    stdout=out_fh,
                )
        # Only the final output locks belong to the invocation. Windows cannot
        # remove a staging directory while its index guard is still open.
        with output_publication_scope():
            build_fasta_indexes(staged, generated=True)
        outputs = {append_suffix(staged, ".fai"): append_suffix(self.target, ".fai")}
        if self.compress:
            outputs[append_suffix(staged, ".gzi")] = append_suffix(self.target, ".gzi")
        outputs[staged] = self.target
        return outputs

    def close(self, *, publish: bool) -> None:
        try:
            if publish:
                publish_output_set(self.stage())
            else:
                self._handle.close()
        finally:
            self._tmpdir.cleanup()


def decode_base_pair(ch: str) -> tuple[str, str] | None:
    """Decode one uppercased IUPAC/deletion character, normalizing ``U`` -> ``T``."""
    ch_u = ch.upper()
    if ch_u == "N" or ch_u not in _CODE_TO_PAIR:
        return None
    return _CODE_TO_PAIR[ch_u]


# Tuple returned by lookup: (mat_ord, pat_ord, called, unread, hom, het, phased, unphased, viol)
_PhaseTuple = tuple[int, int, int, int, int, int, int, int, int]
_SINGLE_BASE_CACHE: dict[tuple[int, int, int, bool], _PhaseTuple] = {}


def phase_single_base_ord(
    k_ord: int, m_ord: int, f_ord: int, *, iupac_unphased: bool
) -> _PhaseTuple:
    """Cached single-base Mendelian phasing operating on ASCII byte ordinals."""
    key = (k_ord, m_ord, f_ord, iupac_unphased)
    cached = _SINGLE_BASE_CACHE.get(key)
    if cached is not None:
        return cached

    ch_u = chr(k_ord).upper()
    pair = decode_base_pair(ch_u)
    if pair is None:
        n_ord = ord("N")
        res: _PhaseTuple = (n_ord, n_ord, 0, 1, 0, 0, 0, 0, 0)
        _SINGLE_BASE_CACHE[key] = res
        return res

    mom_pair = decode_base_pair(chr(m_ord)) if m_ord else None
    dad_pair = decode_base_pair(chr(f_ord)) if f_ord else None
    mom_set = frozenset(mom_pair) if mom_pair is not None else None
    dad_set = frozenset(dad_pair) if dad_pair is not None else None

    k1, k2 = pair
    if k1 == k2:
        viol = int(
            (mom_set is not None and k1 not in mom_set)
            or (dad_set is not None and k1 not in dad_set)
        )
        out_ord = ord(k1)
        res = (out_ord, out_ord, 1, 0, 1, 0, 0, 0, viol)
        _SINGLE_BASE_CACHE[key] = res
        return res

    cand1_ok = (mom_set is None or k1 in mom_set) and (dad_set is None or k2 in dad_set)
    cand2_ok = (mom_set is None or k2 in mom_set) and (dad_set is None or k1 in dad_set)

    if cand1_ok and not cand2_ok:
        res = (ord(k1), ord(k2), 1, 0, 0, 1, 1, 0, 0)
    elif cand2_ok and not cand1_ok:
        res = (ord(k2), ord(k1), 1, 0, 0, 1, 1, 0, 0)
    elif cand1_ok and cand2_ok:
        mask_ord = ord(ch_u) if iupac_unphased else ord("N")
        res = (mask_ord, mask_ord, 1, 0, 0, 1, 0, 1, 0)
    else:
        mask_ord = ord(ch_u) if iupac_unphased else ord("N")
        res = (mask_ord, mask_ord, 1, 0, 0, 1, 0, 1, 1)

    _SINGLE_BASE_CACHE[key] = res
    return res


# Compact 4-bit class encoding for all 16 distinct diploid/IUPAC base states.
# Every ASCII byte 0..255 maps to 0..15 so trio lookups fit in a 4096-entry
# L1-resident LUT and uniparental lookups fit in a 256-entry LUT.
_CLASS_REPRESENTATIVES: tuple[int, ...] = (
    ord("N"),  # 0: unread / missing / unknown
    ord("A"),  # 1
    ord("C"),  # 2
    ord("G"),  # 3
    ord("T"),  # 4 (also U/u)
    ord("R"),  # 5
    ord("Y"),  # 6
    ord("S"),  # 7
    ord("W"),  # 8
    ord("K"),  # 9
    ord("M"),  # 10
    ord("B"),  # 11
    ord("D"),  # 12
    ord("H"),  # 13
    ord("V"),  # 14
    ord("-"),  # 15
)


@lru_cache(maxsize=1)
def base_class_lut() -> np.ndarray:
    lut = np.zeros(256, dtype=np.uint8)
    for cls_idx, rep in enumerate(_CLASS_REPRESENTATIVES):
        if cls_idx == 0:
            continue
        ch = chr(rep)
        lut[ord(ch)] = cls_idx
        lut[ord(ch.lower())] = cls_idx
    lut[ord("U")] = 4
    lut[ord("u")] = 4
    return lut


@lru_cache(maxsize=2)
def diploid_phase_tables(
    iupac_unphased: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Build ``(mat_lut, pat_lut, cat_lut)`` indexed by ``(k_cls << 8) | (m_cls << 4) | f_cls``.

    Categories in ``cat_lut``:
      0 = unread
      1 = homozygous, consistent
      2 = homozygous, Mendelian violation
      3 = heterozygous, phased
      4 = heterozygous, unphased (ambiguous)
      5 = heterozygous, unphased (Mendelian violation)
    """
    mat_lut = np.empty(4096, dtype=np.uint8)
    pat_lut = np.empty(4096, dtype=np.uint8)
    cat_lut = np.empty(4096, dtype=np.uint8)
    for k_cls, k_ord in enumerate(_CLASS_REPRESENTATIVES):
        for m_cls, m_ord in enumerate(_CLASS_REPRESENTATIVES):
            m_arg = 0 if m_cls == 0 else m_ord
            for f_cls, f_ord in enumerate(_CLASS_REPRESENTATIVES):
                f_arg = 0 if f_cls == 0 else f_ord
                (
                    mat_o,
                    pat_o,
                    _called,
                    unread,
                    hom,
                    _het,
                    ph,
                    _unph,
                    viol,
                ) = phase_single_base_ord(
                    k_ord, m_arg, f_arg, iupac_unphased=iupac_unphased
                )
                idx = (k_cls << 8) | (m_cls << 4) | f_cls
                mat_lut[idx] = mat_o
                pat_lut[idx] = pat_o
                if unread:
                    cat = 0
                elif hom:
                    cat = 2 if viol else 1
                elif ph:
                    cat = 3
                else:
                    cat = 5 if viol else 4
                cat_lut[idx] = cat
    return mat_lut, pat_lut, cat_lut


@lru_cache(maxsize=2)
def uniparental_phase_tables(
    unphased_mode: str,
) -> tuple[np.ndarray, np.ndarray]:
    """Build ``(active_lut, cat_lut)`` indexed by ``(k_cls << 4) | p_cls``.

    Categories in ``cat_lut``:
      0 = unread
      1 = homozygous, consistent
      2 = homozygous, Mendelian violation
      3 = heterozygous, unphased (consistent)
      4 = heterozygous, unphased (Mendelian violation)
    """
    active_lut = np.empty(256, dtype=np.uint8)
    cat_lut = np.empty(256, dtype=np.uint8)
    for k_cls, k_ord in enumerate(_CLASS_REPRESENTATIVES):
        k_ch = chr(k_ord)
        for p_cls, p_ord in enumerate(_CLASS_REPRESENTATIVES):
            p_ch = None if p_cls == 0 else chr(p_ord)
            uni = phase_uniparental_site(
                k_ch, None, p_ch, None, unphased_mode=unphased_mode
            )
            idx = (k_cls << 4) | p_cls
            active_lut[idx] = ord(uni.active_base)
            if uni.unread:
                cat = 0
            elif uni.homozygous:
                cat = 2 if uni.violations else 1
            else:
                cat = 4 if uni.violations else 3
            cat_lut[idx] = cat
    return active_lut, cat_lut


def decode_parent_insertions(
    parent_ch: str | None, parent_ins: InsertionContig | None
) -> frozenset[str] | None:
    """Return known insertion strings for a parent at one anchor, or ``None`` if unknown."""
    if parent_ch is None or parent_ch.upper() == "N":
        return None
    if parent_ch in INSERTION_FLAG_LOWER:
        if parent_ins is None:
            # Missing insertion contig for a lowercase flag must stay unknown, never "".
            return None
        if parent_ins.anchor_alleles is not None:
            return frozenset(
                (
                    parent_ins.anchor_alleles[0][1:].upper().replace("U", "T"),
                    parent_ins.anchor_alleles[1][1:].upper().replace("U", "T"),
                )
            )
        if parent_ins.alleles is not None:
            return frozenset(a.upper().replace("U", "T") for a in parent_ins.alleles)
        return frozenset(decode_insertion_seq(parent_ins.seq))
    return frozenset({""})


def decode_parent_composites(
    parent_ch: str | None, parent_ins: InsertionContig | None
) -> frozenset[str] | None:
    """Return known composite ``anchor+ins`` alleles for a parent, or ``None`` if unknown."""
    if parent_ch is None or parent_ch.upper() == "N":
        return None
    anchor_pair = decode_base_pair(parent_ch)
    if anchor_pair is None:
        return None
    if parent_ch in INSERTION_FLAG_LOWER:
        if parent_ins is None:
            return None
        if parent_ins.anchor_alleles is not None:
            return frozenset(
                a.upper().replace("U", "T") for a in parent_ins.anchor_alleles
            )
        ins_pair = (
            tuple(a.upper().replace("U", "T") for a in parent_ins.alleles)
            if parent_ins.alleles is not None
            else decode_insertion_seq(parent_ins.seq)
        )
        return frozenset(a + i for a in anchor_pair for i in ins_pair)
    return frozenset(anchor_pair)


def _norm_allele(text: str) -> str:
    return text.upper().replace("U", "T")


@dataclass
class _InsOutcome:
    mat_base: str | None = None
    pat_base: str | None = None
    mat_ins: str | None = None
    pat_ins: str | None = None
    mat_alleles: tuple[str, str] | None = None
    pat_alleles: tuple[str, str] | None = None
    mat_anchor: tuple[str, str] | None = None
    pat_anchor: tuple[str, str] | None = None
    het_phased_delta: int = 0
    is_het: bool = False
    violation: bool = False
    phased: bool = False


def phase_autosomal_insertion(
    k_ch: str,
    k_ins: InsertionContig,
    m_ch: str | None,
    m_ins: InsertionContig | None,
    f_ch: str | None,
    f_ins: InsertionContig | None,
    *,
    mat_cur_base: str,
    pat_cur_base: str,
    unphased_mode: str,
    has_mom: bool,
    has_dad: bool,
) -> _InsOutcome:
    """Resolve maternal/paternal insertion (and ``anchor_alleles``) at one site."""
    del has_mom, has_dad
    out = _InsOutcome()

    if k_ins.anchor_alleles is not None:
        c1 = _norm_allele(k_ins.anchor_alleles[0])
        c2 = _norm_allele(k_ins.anchor_alleles[1])
        mom_c = decode_parent_composites(m_ch, m_ins)
        dad_c = decode_parent_composites(f_ch, f_ins)
        if c1 == c2:
            viol = (mom_c is not None and c1 not in mom_c) or (
                dad_c is not None and c1 not in dad_c
            )
            b = c1[0]
            ins = c1[1:]
            out.violation = viol
            out.mat_base = b
            out.pat_base = b
            out.mat_ins = ins if (ins and b in INSERTION_FLAG_UPPER) else None
            out.pat_ins = ins if (ins and b in INSERTION_FLAG_UPPER) else None
            return out

        out.is_het = True
        ok1 = (mom_c is None or c1 in mom_c) and (dad_c is None or c2 in dad_c)
        ok2 = (mom_c is None or c2 in mom_c) and (dad_c is None or c1 in dad_c)
        if ok1 != ok2:
            mc, pc = (c1, c2) if ok1 else (c2, c1)
            mb, pb = mc[0], pc[0]
            mi, pi = mc[1:], pc[1:]
            m_can = mb in INSERTION_FLAG_UPPER
            p_can = pb in INSERTION_FLAG_UPPER
            out.mat_base = mb
            out.pat_base = pb
            out.mat_ins = mi if (mi and m_can) else None
            out.pat_ins = pi if (pi and p_can) else None
            out.phased = (not mi or m_can) and (not pi or p_can) and bool(mi or pi)
            if c1[0] != c2[0] and mat_cur_base == pat_cur_base:
                out.het_phased_delta = 1
            return out

        out.violation = not (ok1 or ok2)
        if unphased_mode == "iupac":
            # Composite phasing failed/ambiguous: keep consistent anchor IUPAC code so
            # preserved [anchor_alleles=...] stays valid on each emitted insertion contig.
            anchor_u = k_ch.upper()
            out.mat_base = anchor_u
            out.pat_base = anchor_u
            if c1[0] != c2[0] and mat_cur_base != pat_cur_base:
                out.het_phased_delta = -1
            if anchor_u in INSERTION_FLAG_UPPER:
                out.mat_ins = k_ins.seq
                out.mat_anchor = k_ins.anchor_alleles
                out.mat_alleles = k_ins.alleles
                out.pat_ins = k_ins.seq
                out.pat_anchor = k_ins.anchor_alleles
                out.pat_alleles = k_ins.alleles
        else:
            if c1[0] != c2[0]:
                out.mat_base = "N"
                out.pat_base = "N"
                if mat_cur_base != pat_cur_base:
                    out.het_phased_delta = -1
        return out

    ins1, ins2 = (
        (_norm_allele(k_ins.alleles[0]), _norm_allele(k_ins.alleles[1]))
        if k_ins.alleles is not None
        else decode_insertion_seq(k_ins.seq)
    )
    mom_i = decode_parent_insertions(m_ch, m_ins)
    dad_i = decode_parent_insertions(f_ch, f_ins)

    if ins1 == ins2:
        out.violation = (mom_i is not None and ins1 not in mom_i) or (
            dad_i is not None and ins1 not in dad_i
        )
        m_emit = ins1 if (ins1 and mat_cur_base in INSERTION_FLAG_UPPER) else None
        p_emit = ins1 if (ins1 and pat_cur_base in INSERTION_FLAG_UPPER) else None
        out.mat_ins = m_emit
        out.pat_ins = p_emit
        return out

    out.is_het = True
    ok1 = (mom_i is None or ins1 in mom_i) and (dad_i is None or ins2 in dad_i)
    ok2 = (mom_i is None or ins2 in mom_i) and (dad_i is None or ins1 in dad_i)
    if ok1 != ok2:
        mi, pi = (ins1, ins2) if ok1 else (ins2, ins1)
        m_can = mat_cur_base in INSERTION_FLAG_UPPER
        p_can = pat_cur_base in INSERTION_FLAG_UPPER
        out.mat_ins = mi if (mi and m_can) else None
        out.pat_ins = pi if (pi and p_can) else None
        out.phased = (not mi or m_can) and (not pi or p_can) and bool(mi or pi)
        return out

    out.violation = not (ok1 or ok2)
    if unphased_mode == "iupac":
        preserved_alleles = k_ins.alleles
        if preserved_alleles is None and insertion_needs_allele_metadata(
            ins1, ins2, k_ins.seq
        ):
            preserved_alleles = (ins1, ins2)
        if mat_cur_base in INSERTION_FLAG_UPPER:
            out.mat_ins = k_ins.seq
            out.mat_alleles = preserved_alleles
        if pat_cur_base in INSERTION_FLAG_UPPER:
            out.pat_ins = k_ins.seq
            out.pat_alleles = preserved_alleles
    return out


def encode_haploid_ins_or_keep(ins_text: str) -> str:
    """Normalize a single haplotype insertion sequence."""
    return _norm_allele(ins_text)


@dataclass
class UniparentalSiteResult:
    """Phased active/inactive base, optional insertion, and stat deltas."""

    active_base: str
    inactive_base: str
    active_ins: str | None = None
    active_alleles: tuple[str, str] | None = None
    active_anchor: tuple[str, str] | None = None
    called: int = 0
    unread: int = 0
    homozygous: int = 0
    het_total: int = 0
    het_unphased: int = 0
    ins_unphased: int = 0
    violations: int = 0


def phase_uniparental_site(
    k_ch: str,
    k_ins: InsertionContig | None,
    parent_ch: str | None,
    parent_ins: InsertionContig | None,
    *,
    unphased_mode: str,
) -> UniparentalSiteResult:
    """Phase one base (and optional insertion) on a ``maternal_only`` / ``paternal_only`` contig."""
    ch_u = k_ch.upper()
    pair = decode_base_pair(ch_u)
    if pair is None:
        return UniparentalSiteResult(active_base="N", inactive_base="N", unread=1)

    c1, c2 = pair
    p_pair = decode_base_pair(parent_ch) if parent_ch is not None else None
    p_set = frozenset(p_pair) if p_pair is not None else None
    res = UniparentalSiteResult(active_base=c1, inactive_base="N", called=1)

    if c1 == c2:
        res.homozygous = 1
        if p_set is not None and c1 not in p_set:
            res.violations += 1
    else:
        res.het_total = 1
        res.het_unphased = 1
        if p_set is not None and c1 not in p_set and c2 not in p_set:
            res.violations += 1
        res.active_base = ch_u if unphased_mode == "iupac" else "N"

    if k_ins is None:
        return res

    if k_ins.anchor_alleles is not None:
        ca1 = _norm_allele(k_ins.anchor_alleles[0])
        ca2 = _norm_allele(k_ins.anchor_alleles[1])
        is_het_ins = ca1 != ca2
        ins1, ins2 = ca1[1:], ca2[1:]
    elif k_ins.alleles is not None:
        ins1 = _norm_allele(k_ins.alleles[0])
        ins2 = _norm_allele(k_ins.alleles[1])
        is_het_ins = ins1 != ins2
    else:
        ins1, ins2 = decode_insertion_seq(k_ins.seq)
        is_het_ins = ins1 != ins2

    parent_ins_set = decode_parent_insertions(parent_ch, parent_ins)
    if not is_het_ins:
        if parent_ins_set is not None and ins1 not in parent_ins_set:
            res.violations += 1
        if ins1 and res.active_base in INSERTION_FLAG_UPPER:
            res.active_base = res.active_base.lower()
            res.active_ins = ins1
        return res

    res.ins_unphased = 1
    if (
        parent_ins_set is not None
        and ins1 not in parent_ins_set
        and ins2 not in parent_ins_set
    ):
        res.violations += 1
    if unphased_mode == "iupac" and res.active_base in INSERTION_FLAG_UPPER:
        preserved = k_ins.alleles
        if (
            k_ins.anchor_alleles is None
            and preserved is None
            and insertion_needs_allele_metadata(ins1, ins2, k_ins.seq)
        ):
            preserved = (ins1, ins2)
        res.active_base = res.active_base.lower()
        res.active_ins = k_ins.seq
        res.active_alleles = preserved
        res.active_anchor = k_ins.anchor_alleles
    return res
