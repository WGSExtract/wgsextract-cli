"""Inspection and summary statistics for diploid consensus FASTA (``.dfna``) files.

Fast mode reads only the first-contig header and ``.fai``/``.gzi`` indexes (when
present), returning provenance, build, contig counts, and index readiness in
milliseconds. Detailed mode streams the file once in O(1) memory to compute
per-contig base composition, heterozygosity, deletions, insertion anchors,
integrity checks, biological sex/ploidy inference, and optional reference MD5
verification.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from wgsextract_cli.core.bgzf import is_bgzf
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import (
    iter_reference_fasta,
    open_text_maybe_gz,
    parse_region_spec,
    resolve_ref_for_dfna,
)
from .diploid_codes import (
    FastaHeader,
    parse_fasta_header,
    parse_insertion_anchor,
)
from .reader import DiploidFastaReader, infer_dfasta_build

_HOM_UPPER = ("A", "C", "G", "T")
_HOM_LOWER = ("a", "c", "g", "t")
_HET_SNV_UPPER = ("R", "Y", "S", "W", "K", "M")
_HET_SNV_LOWER = ("r", "y", "s", "w", "k", "m")
_HET_DEL_UPPER = ("B", "D", "H", "V")
_HET_DEL_LOWER = ("b", "d", "h", "v")
_HOM_DEL = ("-",)
_UNREAD = ("N", "n")
_ALL_KNOWN_CHARS: tuple[str, ...] = (
    *_HOM_UPPER,
    *_HOM_LOWER,
    *_HET_SNV_UPPER,
    *_HET_SNV_LOWER,
    *_HET_DEL_UPPER,
    *_HET_DEL_LOWER,
    *_HOM_DEL,
    *_UNREAD,
)
_DISPLAY_CODE_ORDER: tuple[str, ...] = (
    "A",
    "C",
    "G",
    "T",
    "R",
    "Y",
    "S",
    "W",
    "K",
    "M",
    "B",
    "D",
    "H",
    "V",
    "-",
    "N",
)
# 1-based inclusive PAR1/PAR2 intervals on chrX by canonical build.
_X_PAR_INTERVALS: dict[str, tuple[tuple[int, int], tuple[int, int]]] = {
    "hg38": ((10_001, 2_781_479), (155_701_383, 156_030_895)),
    "hg19": ((60_001, 2_699_520), (154_931_044, 155_260_560)),
    "t2t": ((1, 2_394_410), (153_925_835, 154_259_566)),
}
_AUTOSOMES = frozenset(str(i) for i in range(1, 23))


@dataclass(frozen=True)
class ContigStats:
    """Per-contig (or genome-wide total) base and integrity statistics."""

    name: str
    length: int
    called: int
    unread: int
    hom_base: int
    het_snv: int
    het_del: int
    hom_del: int
    insertions: int
    insertion_contigs: int
    invalid_chars: int
    ln_declared: int | None
    ln_ok: bool | None
    md5_declared: str | None
    md5_ok: bool | None
    ploidy: float | None

    @property
    def called_pct(self) -> float | None:
        return (100.0 * self.called / self.length) if self.length > 0 else None

    @property
    def unread_pct(self) -> float | None:
        return (100.0 * self.unread / self.length) if self.length > 0 else None

    @property
    def het_pct(self) -> float | None:
        return (100.0 * self.het_snv / self.called) if self.called > 0 else None

    @property
    def hom_pct(self) -> float | None:
        return (100.0 * self.hom_base / self.called) if self.called > 0 else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "length": self.length,
            "called": self.called,
            "called_pct": round(self.called_pct, 4)
            if self.called_pct is not None
            else None,
            "unread": self.unread,
            "unread_pct": round(self.unread_pct, 4)
            if self.unread_pct is not None
            else None,
            "hom_base": self.hom_base,
            "het_snv": self.het_snv,
            "het_pct": round(self.het_pct, 4) if self.het_pct is not None else None,
            "het_del": self.het_del,
            "hom_del": self.hom_del,
            "insertions": self.insertions,
            "insertion_contigs": self.insertion_contigs,
            "invalid_chars": self.invalid_chars,
            "ln_declared": self.ln_declared,
            "ln_ok": self.ln_ok,
            "md5_declared": self.md5_declared,
            "md5_ok": self.md5_ok,
            "ploidy": self.ploidy,
        }


@dataclass(frozen=True)
class DfastaInfoSummary:
    """Summary returned by :func:`analyze_dfasta_file` (fast or detailed)."""

    filename: str
    path: str
    size_bytes: int
    compressed: bool
    is_bgzf_file: bool
    index_state: str
    sample: str
    format_version: str | None
    assembly_type: str | None
    assembly_date: str | None
    reference_code: str | None
    build: str | None
    caller: str | None
    uncalled: str | None
    min_dp: int | None
    min_gq: int | None
    include_filtered: bool | None
    region: str | None
    detailed: bool
    contig_count: int
    total_bases: int
    insertion_contig_count: int
    inferred_sex: str | None
    md5_verified: bool
    integrity_issues: tuple[str, ...]
    totals: ContigStats | None
    contigs: tuple[ContigStats, ...]
    code_counts: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.filename,
            "size_bytes": self.size_bytes,
            "compressed": self.compressed,
            "bgzf": self.is_bgzf_file,
            "index_state": self.index_state,
            "sample": self.sample,
            "format": self.format_version,
            "assembly_type": self.assembly_type,
            "assembly_date": self.assembly_date,
            "reference_code": self.reference_code,
            "build": self.build,
            "caller": self.caller,
            "uncalled": self.uncalled,
            "min_dp": self.min_dp,
            "min_gq": self.min_gq,
            "include_filtered": self.include_filtered,
            "region": self.region,
            "detailed": self.detailed,
            "contig_count": self.contig_count,
            "total_bases": self.total_bases,
            "insertion_contig_count": self.insertion_contig_count,
            "inferred_sex": self.inferred_sex,
            "md5_verified": self.md5_verified,
            "integrity_issues": list(self.integrity_issues),
            "totals": self.totals.to_dict() if self.totals is not None else None,
            "contigs": [contig.to_dict() for contig in self.contigs],
            "code_counts": dict(self.code_counts),
        }


class _ContigAccum:
    __slots__ = (
        "header",
        "base_chrom",
        "length",
        "hom_base",
        "het_snv",
        "het_del",
        "hom_del",
        "unread",
        "insertions",
        "invalid_chars",
        "non_par_called",
        "non_par_het",
    )

    def __init__(self, header: FastaHeader, base_chrom: str) -> None:
        self.header = header
        self.base_chrom = base_chrom
        self.length = 0
        self.hom_base = 0
        self.het_snv = 0
        self.het_del = 0
        self.hom_del = 0
        self.unread = 0
        self.insertions = 0
        self.invalid_chars = 0
        self.non_par_called = 0
        self.non_par_het = 0


def _index_state(path: Path, compressed: bool) -> str:
    mtime_ns = path.stat().st_mtime_ns
    fai = Path(f"{path}.fai")
    if not fai.is_file():
        return "missing"
    fai_mtime = fai.stat().st_mtime_ns
    if compressed:
        gzi = Path(f"{path}.gzi")
        if not gzi.is_file():
            return "missing"
        gzi_mtime = gzi.stat().st_mtime_ns
        return "stale" if min(fai_mtime, gzi_mtime) < mtime_ns else "present"
    return "stale" if fai_mtime < mtime_ns else "present"


def _parse_optional_int(value: str | None) -> int | None:
    if value is None or not value.strip():
        return None
    try:
        return int(value.strip())
    except ValueError:
        return None


def _norm_chrom_key(name: str) -> str:
    bare = strip_chr_prefix(name).upper()
    if bare in {"M", "MT"}:
        return "MT"
    return bare


def _outside_par(
    start1: int, end1: int, par: tuple[tuple[int, int], tuple[int, int]] | None
) -> list[tuple[int, int]]:
    """Return 0-based slice ranges within ``[start1, end1]`` outside PAR intervals."""
    if par is None:
        return [(0, end1 - start1 + 1)]
    spans = [(start1, end1)]
    for p_start, p_end in par:
        next_spans: list[tuple[int, int]] = []
        for lo, hi in spans:
            if hi < p_start or lo > p_end:
                next_spans.append((lo, hi))
            else:
                if lo < p_start:
                    next_spans.append((lo, p_start - 1))
                if hi > p_end:
                    next_spans.append((p_end + 1, hi))
        spans = next_spans
    return [(lo - start1, hi - start1 + 1) for lo, hi in spans if lo <= hi]


def _accumulate_line(
    acc: _ContigAccum,
    line: str,
    code_counts: dict[str, int],
    *,
    is_x: bool,
    par: tuple[tuple[int, int], tuple[int, int]] | None,
) -> None:
    line_len = len(line)
    if line_len == 0:
        return
    start1 = acc.length + 1
    end1 = acc.length + line_len
    acc.length = end1

    counts = {ch: line.count(ch) for ch in _ALL_KNOWN_CHARS}
    hom_u = sum(counts[c] for c in _HOM_UPPER)
    hom_l = sum(counts[c] for c in _HOM_LOWER)
    het_s_u = sum(counts[c] for c in _HET_SNV_UPPER)
    het_s_l = sum(counts[c] for c in _HET_SNV_LOWER)
    het_d_u = sum(counts[c] for c in _HET_DEL_UPPER)
    het_d_l = sum(counts[c] for c in _HET_DEL_LOWER)
    hom_d = counts["-"]
    unread = counts["N"] + counts["n"]
    known_total = hom_u + hom_l + het_s_u + het_s_l + het_d_u + het_d_l + hom_d + unread

    acc.hom_base += hom_u + hom_l
    acc.het_snv += het_s_u + het_s_l
    acc.het_del += het_d_u + het_d_l
    acc.hom_del += hom_d
    acc.unread += unread
    acc.insertions += hom_l + het_s_l + het_d_l
    acc.invalid_chars += line_len - known_total

    for ch in _HOM_UPPER:
        code_counts[ch] += counts[ch] + counts[ch.lower()]
    for ch in _HET_SNV_UPPER:
        code_counts[ch] += counts[ch] + counts[ch.lower()]
    for ch in _HET_DEL_UPPER:
        code_counts[ch] += counts[ch] + counts[ch.lower()]
    code_counts["-"] += hom_d
    code_counts["N"] += unread

    if is_x:
        for lo, hi in _outside_par(start1, end1, par):
            sub = line[lo:hi]
            sub_unread = sub.count("N") + sub.count("n")
            sub_called = len(sub) - sub_unread
            if sub_called > 0:
                acc.non_par_called += sub_called
                acc.non_par_het += sum(
                    sub.count(c) for c in (*_HET_SNV_UPPER, *_HET_SNV_LOWER)
                )


def _infer_sex(accums: list[_ContigAccum]) -> str | None:
    x_acc = next((a for a in accums if _norm_chrom_key(a.base_chrom) == "X"), None)
    y_acc = next((a for a in accums if _norm_chrom_key(a.base_chrom) == "Y"), None)

    x_called = x_acc.non_par_called if x_acc is not None else 0
    x_het_rate = (x_acc.non_par_het / x_called) if x_acc and x_called > 0 else None
    y_called = (y_acc.length - y_acc.unread) if y_acc is not None else 0
    y_call_frac = (y_called / y_acc.length) if y_acc and y_acc.length > 0 else 0.0

    if x_called >= 50 and x_het_rate is not None:
        if y_acc is not None and y_called >= 20 and y_call_frac >= 0.05:
            if x_het_rate < 0.0002:
                return "Male (XY)"
        if x_het_rate >= 0.0002 and y_call_frac < 0.05:
            return "Female (XX)"
    if y_acc is not None and y_called >= 50 and y_call_frac >= 0.10 and x_called == 0:
        return "Male (XY)"
    return None


def _contig_ploidy(
    base_chrom: str, called: int, inferred_sex: str | None
) -> float | None:
    if called == 0:
        return 0.0 if _norm_chrom_key(base_chrom) == "Y" else None
    key = _norm_chrom_key(base_chrom)
    if key in _AUTOSOMES:
        return 2.0
    if key == "MT":
        return 1.0
    if key == "X":
        if inferred_sex == "Male (XY)":
            return 1.0
        if inferred_sex == "Female (XX)":
            return 2.0
        return None
    if key == "Y":
        if inferred_sex == "Male (XY)":
            return 1.0
        if inferred_sex == "Female (XX)":
            return 0.0
        return None
    return None


def _reference_md5s(ref_path: str) -> dict[str, str]:
    return {
        name: hashlib.md5(seq_bytes).hexdigest()
        for name, seq_bytes in iter_reference_fasta(ref_path)
    }


def analyze_dfasta_file(
    path: str | Path,
    *,
    detailed: bool = False,
    ref: str | Path | None = None,
    verify_md5: bool = False,
) -> DfastaInfoSummary:
    """Inspect a ``.dfna`` / ``.dfna.gz`` file in fast or detailed mode."""
    target = Path(path)
    if not target.is_file():
        raise WGSExtractError(f"Diploid consensus FASTA not found: {target}")

    size_bytes = target.stat().st_size
    with DiploidFastaReader(target) as reader:
        compressed = reader.compressed
        meta = dict(reader.metadata)
        sample = reader.sample
        reference_code = reader.reference_code
        fai_main = dict(reader.main_contigs)
        fai_insertions = dict(reader.insertion_index)

    try:
        bgzf_ok = is_bgzf(str(target)) if compressed else False
    except WGSExtractError:
        bgzf_ok = False
    idx_state = _index_state(target, compressed)

    format_version = meta.get("format") or None
    assembly_type = meta.get("assembly_type") or None
    assembly_date = meta.get("assembly_date") or None
    caller = meta.get("caller") or None
    uncalled = meta.get("uncalled") or None
    min_dp = _parse_optional_int(meta.get("min_dp"))
    min_gq = _parse_optional_int(meta.get("min_gq"))
    raw_inc = meta.get("include_filtered")
    include_filtered = (
        raw_inc.strip().lower() == "true" if raw_inc is not None else None
    )
    region = meta.get("region") or None

    run_detailed = detailed or verify_md5
    if not run_detailed:
        if fai_main:
            contig_lengths = {n: e.length for n, e in fai_main.items()}
            contig_count = len(fai_main)
            total_bases = sum(contig_lengths.values())
            ins_count = len(fai_insertions)
            build = infer_dfasta_build(meta, contig_lengths)
        else:
            # Unindexed fast path: scan headers only to report contig count and LN totals.
            known: set[str] = set()
            contig_lengths = {}
            ins_count = 0
            with open_text_maybe_gz(target) as handle:
                for line in handle:
                    if not line.startswith(">"):
                        continue
                    hdr = parse_fasta_header(line)
                    if parse_insertion_anchor(hdr, known) is not None:
                        ins_count += 1
                    else:
                        base_chrom, _, _ = parse_region_spec(
                            hdr.name, known_contigs=known, strict=False
                        )
                        known.add(base_chrom)
                        known.add(hdr.name)
                        ln_val = _parse_optional_int(hdr.modifiers.get("LN"))
                        contig_lengths[hdr.name] = ln_val or 0
            contig_count = len(contig_lengths)
            total_bases = sum(contig_lengths.values())
            build = infer_dfasta_build(meta, contig_lengths or None)

        return DfastaInfoSummary(
            filename=target.name,
            path=str(target),
            size_bytes=size_bytes,
            compressed=compressed,
            is_bgzf_file=bgzf_ok,
            index_state=idx_state,
            sample=sample,
            format_version=format_version,
            assembly_type=assembly_type,
            assembly_date=assembly_date,
            reference_code=reference_code,
            build=build,
            caller=caller,
            uncalled=uncalled,
            min_dp=min_dp,
            min_gq=min_gq,
            include_filtered=include_filtered,
            region=region,
            detailed=False,
            contig_count=contig_count,
            total_bases=total_bases,
            insertion_contig_count=ins_count,
            inferred_sex=None,
            md5_verified=False,
            integrity_issues=(),
            totals=None,
            contigs=(),
            code_counts={},
        )

    # Detailed single-pass scan.
    initial_lengths = {n: e.length for n, e in fai_main.items()}
    provisional_build = infer_dfasta_build(meta, initial_lengths or None)
    par_intervals = _X_PAR_INTERVALS.get(provisional_build or "")

    code_counts: dict[str, int] = dict.fromkeys(_DISPLAY_CODE_ORDER, 0)
    accums: list[_ContigAccum] = []
    ins_per_chrom: dict[str, int] = {}
    issues: list[str] = []
    known_names: set[str] = set()
    active_main: _ContigAccum | None = None
    active_main_is_x = False
    active_ins: tuple[FastaHeader, str, int] | None = None  # (header, chrom, len)
    ins_total = 0

    def _finish_ins() -> None:
        nonlocal active_ins
        if active_ins is None:
            return
        hdr, _chrom, actual = active_ins
        declared = _parse_optional_int(hdr.modifiers.get("LN"))
        if declared is not None and declared != actual:
            issues.append(
                f"Insertion contig '{hdr.name}' length mismatch: LN={declared}, actual={actual}."
            )
        active_ins = None

    with open_text_maybe_gz(target) as handle:
        for raw_line in handle:
            if raw_line.startswith(">"):
                _finish_ins()
                active_main = None
                hdr = parse_fasta_header(raw_line)
                anchor = parse_insertion_anchor(hdr, known_names)
                if anchor is not None:
                    ins_chrom = anchor[0]
                    ins_total += 1
                    ins_per_chrom[ins_chrom] = ins_per_chrom.get(ins_chrom, 0) + 1
                    active_ins = (hdr, ins_chrom, 0)
                else:
                    base_chrom, _, _ = parse_region_spec(
                        hdr.name, known_contigs=known_names, strict=False
                    )
                    known_names.add(base_chrom)
                    known_names.add(hdr.name)
                    acc = _ContigAccum(hdr, base_chrom)
                    accums.append(acc)
                    active_main = acc
                    active_main_is_x = _norm_chrom_key(base_chrom) == "X"
            else:
                stripped = raw_line.strip()
                if not stripped:
                    continue
                if active_main is not None:
                    _accumulate_line(
                        active_main,
                        stripped,
                        code_counts,
                        is_x=active_main_is_x,
                        par=par_intervals,
                    )
                elif active_ins is not None:
                    hdr, ins_chrom, cur_len = active_ins
                    active_ins = (hdr, ins_chrom, cur_len + len(stripped))
        _finish_ins()

    actual_lengths = {acc.header.name: acc.length for acc in accums}
    build = infer_dfasta_build(meta, actual_lengths or None)
    inferred_sex = _infer_sex(accums)

    ref_md5s: dict[str, str] | None = None
    if verify_md5:
        ref_path = resolve_ref_for_dfna(Path(ref) if ref else None, str(target))
        if not ref_path or not Path(ref_path).is_file():
            raise WGSExtractError(
                "Reference FASTA required for --verify-md5; pass --ref or install "
                "the reference named in [reference=...]."
            )
        ref_md5s = _reference_md5s(ref_path)

    contig_stats: list[ContigStats] = []
    for acc in accums:
        declared_ln = _parse_optional_int(acc.header.modifiers.get("LN"))
        ln_ok = (declared_ln == acc.length) if declared_ln is not None else None
        if ln_ok is False:
            issues.append(
                f"Contig '{acc.header.name}' length mismatch: LN={declared_ln}, actual={acc.length}."
            )
        ins_here = ins_per_chrom.get(acc.base_chrom, 0)
        if acc.insertions != ins_here:
            issues.append(
                f"Contig '{acc.header.name}' insertion mismatch: "
                f"{acc.insertions:,} lowercase anchors vs {ins_here:,} insertion contigs."
            )
        if acc.invalid_chars > 0:
            issues.append(
                f"Contig '{acc.header.name}' has {acc.invalid_chars:,} invalid character(s)."
            )

        md5_decl = acc.header.modifiers.get("M5")
        md5_ok: bool | None = None
        if ref_md5s is not None and md5_decl:
            matched_ref = match_chromosome_name(acc.base_chrom, list(ref_md5s))
            if matched_ref is not None:
                md5_ok = ref_md5s[matched_ref].lower() == md5_decl.lower()
                if not md5_ok:
                    issues.append(
                        f"Contig '{acc.header.name}' M5 mismatch: header {md5_decl}, "
                        f"reference {ref_md5s[matched_ref]}."
                    )

        called = acc.length - acc.unread
        contig_stats.append(
            ContigStats(
                name=acc.header.name,
                length=acc.length,
                called=called,
                unread=acc.unread,
                hom_base=acc.hom_base,
                het_snv=acc.het_snv,
                het_del=acc.het_del,
                hom_del=acc.hom_del,
                insertions=acc.insertions,
                insertion_contigs=ins_here,
                invalid_chars=acc.invalid_chars,
                ln_declared=declared_ln,
                ln_ok=ln_ok,
                md5_declared=md5_decl,
                md5_ok=md5_ok,
                ploidy=_contig_ploidy(acc.base_chrom, called, inferred_sex),
            )
        )

    totals = ContigStats(
        name="all",
        length=sum(c.length for c in contig_stats),
        called=sum(c.called for c in contig_stats),
        unread=sum(c.unread for c in contig_stats),
        hom_base=sum(c.hom_base for c in contig_stats),
        het_snv=sum(c.het_snv for c in contig_stats),
        het_del=sum(c.het_del for c in contig_stats),
        hom_del=sum(c.hom_del for c in contig_stats),
        insertions=sum(c.insertions for c in contig_stats),
        insertion_contigs=ins_total,
        invalid_chars=sum(c.invalid_chars for c in contig_stats),
        ln_declared=None,
        ln_ok=all(c.ln_ok is not False for c in contig_stats),
        md5_declared=None,
        md5_ok=(
            all(c.md5_ok is not False for c in contig_stats)
            if ref_md5s is not None
            else None
        ),
        ploidy=None,
    )

    return DfastaInfoSummary(
        filename=target.name,
        path=str(target),
        size_bytes=size_bytes,
        compressed=compressed,
        is_bgzf_file=bgzf_ok,
        index_state=idx_state,
        sample=sample,
        format_version=format_version,
        assembly_type=assembly_type,
        assembly_date=assembly_date,
        reference_code=reference_code,
        build=build,
        caller=caller,
        uncalled=uncalled,
        min_dp=min_dp,
        min_gq=min_gq,
        include_filtered=include_filtered,
        region=region,
        detailed=True,
        contig_count=len(contig_stats),
        total_bases=totals.length,
        insertion_contig_count=ins_total,
        inferred_sex=inferred_sex,
        md5_verified=ref_md5s is not None,
        integrity_issues=tuple(issues),
        totals=totals,
        contigs=tuple(contig_stats),
        code_counts=code_counts,
    )
