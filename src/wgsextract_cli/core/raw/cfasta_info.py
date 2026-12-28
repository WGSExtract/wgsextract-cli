"""Inspection and summary statistics for consensus FASTA (``.cfa``) files.

Fast mode reads only the first-contig header and ``.fai``/``.gzi`` indexes (when
present), returning provenance, build, contig counts, and index readiness in
milliseconds. Detailed mode streams the file once in O(1) memory to compute
per-contig base composition, heterozygosity, deletions, insertion anchors,
integrity checks, biological sex/ploidy inference, and optional reference MD5
verification.
"""

from __future__ import annotations

import gzip
import hashlib
import zlib
from pathlib import Path

from wgsextract_cli.core.bgzf import is_bgzf_stream
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.online_only import fasta_body_read
from wgsextract_cli.core.operation_signals import checkpoint
from wgsextract_cli.core.par_regions import x_par_intervals
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import (
    iter_reference_fasta,
    open_text_maybe_gz,
    parse_region_spec,
    resolve_ref_for_cfa,
)
from .cfasta_info_render import CfastaInfoSummary, ContigStats
from .consensus_codes import (
    HAPLOID_FASTA_FORMAT_VERSION,
    FastaHeader,
    parse_fasta_header,
    parse_insertion_anchor,
)
from .reader import ConsensusFastaReader, infer_cfasta_build, is_hfasta_path

_HOM_UPPER = ("A", "C", "G", "T")
_HOM_LOWER = ("a", "c", "g", "t")
_HET_SNV_UPPER = ("R", "Y", "S", "W", "K", "M")
_HET_SNV_LOWER = ("r", "y", "s", "w", "k", "m")
_HET_DEL_UPPER = ("B", "D", "H", "V")
_HET_DEL_LOWER = ("b", "d", "h", "v")
_HOM_DEL = ("-",)
_HOM_DEL_LOWER = ("=",)
_UNREAD = ("N",)
_CALLED_CHARS: tuple[str, ...] = (
    *_HOM_UPPER,
    *_HOM_LOWER,
    *_HET_SNV_UPPER,
    *_HET_SNV_LOWER,
    *_HET_DEL_UPPER,
    *_HET_DEL_LOWER,
    *_HOM_DEL,
    *_HOM_DEL_LOWER,
)
_ALL_KNOWN_CHARS: tuple[str, ...] = (*_CALLED_CHARS, *_UNREAD)
_CHUNK_BUFFER_BYTES = 1 << 20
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
_AUTOSOMES = frozenset(str(i) for i in range(1, 23))


class _ContigAccum:
    __slots__ = (
        "header",
        "base_chrom",
        "start1",
        "end1",
        "offset0",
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

    def __init__(
        self,
        header: FastaHeader,
        base_chrom: str,
        start1: int | None = None,
        end1: int | None = None,
    ) -> None:
        self.header = header
        self.base_chrom = base_chrom
        self.start1 = start1 if start1 is not None else 1
        self.end1 = end1
        self.offset0 = self.start1 - 1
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

    @property
    def called(self) -> int:
        return self.hom_base + self.het_snv + self.het_del + self.hom_del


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


def _accumulate_chunk(
    acc: _ContigAccum,
    chunk: str,
    code_counts: dict[str, int],
    *,
    is_x: bool,
    par: tuple[tuple[int, int], tuple[int, int]] | None,
) -> None:
    chunk_len = len(chunk)
    if chunk_len == 0:
        return
    start1 = acc.offset0 + acc.length + 1
    end1 = acc.offset0 + acc.length + chunk_len
    acc.length += chunk_len

    counts = {ch: chunk.count(ch) for ch in _ALL_KNOWN_CHARS}
    hom_u = sum(counts[c] for c in _HOM_UPPER)
    hom_l = sum(counts[c] for c in _HOM_LOWER)
    het_s_u = sum(counts[c] for c in _HET_SNV_UPPER)
    het_s_l = sum(counts[c] for c in _HET_SNV_LOWER)
    het_d_u = sum(counts[c] for c in _HET_DEL_UPPER)
    het_d_l = sum(counts[c] for c in _HET_DEL_LOWER)
    hom_d_u = counts["-"]
    hom_d_l = counts["="]
    hom_d = hom_d_u + hom_d_l
    unread = counts["N"]
    known_total = hom_u + hom_l + het_s_u + het_s_l + het_d_u + het_d_l + hom_d + unread

    acc.hom_base += hom_u + hom_l
    acc.het_snv += het_s_u + het_s_l
    acc.het_del += het_d_u + het_d_l
    acc.hom_del += hom_d
    acc.unread += unread
    acc.insertions += hom_l + het_s_l + het_d_l + hom_d_l
    acc.invalid_chars += chunk_len - known_total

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
            sub = chunk[lo:hi]
            sub_called = sum(sub.count(c) for c in _CALLED_CHARS)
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
    y_called = y_acc.called if y_acc is not None else 0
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
    key = _norm_chrom_key(base_chrom)
    if called == 0:
        return 0.0 if (key == "Y" and inferred_sex == "Female (XX)") else None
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


def _compute_reference_md5s(
    ref_path: str, accums: list[_ContigAccum]
) -> dict[tuple[str, int, int | None], str]:
    """Compute reference MD5s for full contigs or exact ``(start1, end1)`` slices."""
    needed_by_acc: list[tuple[str, int, int | None]] = [
        (acc.base_chrom, acc.start1, acc.end1)
        for acc in accums
        if acc.header.modifiers.get("M5")
    ]
    if not needed_by_acc:
        return {}
    results: dict[tuple[str, int, int | None], str] = {}
    for ref_name, seq_bytes in iter_reference_fasta(ref_path):
        checkpoint()
        ref_names = [ref_name]
        for base_chrom, start1, end1 in needed_by_acc:
            key = (base_chrom, start1, end1)
            if key in results:
                continue
            if match_chromosome_name(base_chrom, ref_names) is not None:
                if start1 == 1 and end1 is None:
                    slice_bytes = seq_bytes
                else:
                    slice_bytes = seq_bytes[start1 - 1 : end1]
                results[key] = hashlib.md5(slice_bytes).hexdigest()
    return results


def analyze_cfasta_file(
    path: str | Path,
    *,
    detailed: bool = False,
    ref: str | Path | None = None,
    verify_md5: bool = False,
) -> CfastaInfoSummary:
    """Inspect a ``.cfa`` / ``.cfa.gz`` or ``.hfna`` / ``.hfna.gz`` file in fast or detailed mode."""
    target = Path(path)
    if not target.is_file():
        label = "Haploid consensus" if is_hfasta_path(target) else "Consensus"
        raise WGSExtractError(f"{label} FASTA not found: {target}")

    size_bytes = target.stat().st_size
    with ConsensusFastaReader(target) as reader:
        compressed = reader.compressed
        is_binary = reader.is_binary
        binary_indexed = reader.indexed
        meta = dict(reader.metadata)
        sample = reader.sample
        reference_code = reader.reference_code
        fai_main = dict(reader.main_contigs)
        fai_insertions = dict(reader.insertion_index)

    bgzf_ok = False
    if compressed:
        try:
            with fasta_body_read(target, sample=True), target.open("rb") as probe:
                bgzf_ok = is_bgzf_stream(probe)
        except OSError:
            pass
    if is_binary:
        idx_state = "present" if binary_indexed else "missing"
    else:
        idx_state = (
            _index_state(target, bgzf_ok) if not compressed or bgzf_ok else "missing"
        )

    format_version = meta.get("format") or None
    assembly_type = meta.get("assembly_type") or None
    is_haploid = (
        is_hfasta_path(target)
        or (assembly_type or "").lower() == "haploid"
        or (format_version or "").startswith("wgse-haploid-fasta/")
    )
    if is_haploid and not assembly_type:
        assembly_type = "haploid"
    strict_haploid = (format_version or "").startswith("wgse-haploid-fasta/")
    target_tag = meta.get("target") or None
    haplotype_tag = meta.get("haplotype") or None
    assembly_date = meta.get("assembly_date") or None
    caller = meta.get("caller") or None
    source_file = meta.get("source") or None
    source_ard = meta.get("ard") or None
    source_gbases = meta.get("gbases") or None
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
        if fai_main and idx_state == "present":
            contig_lengths = {n: e.length for n, e in fai_main.items()}
            contig_count = len(fai_main)
            total_bases = sum(contig_lengths.values())
            ins_count = len(fai_insertions)
            build = infer_cfasta_build(meta, contig_lengths)
        else:
            # Unindexed (or stale-index) fast path: stream headers and fallback lengths.
            known: set[str] = set()
            contig_lengths = {}
            actual_fast_lengths: dict[str, int] = {}
            ins_count = 0
            cur_main: str | None = None
            try:
                with open_text_maybe_gz(target, sample=True) as handle:
                    for lineno, line in enumerate(handle, start=1):
                        if lineno & 0xFFFF == 0:
                            checkpoint()
                        if line.startswith(">"):
                            cur_main = None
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
                                actual_fast_lengths[hdr.name] = 0
                                cur_main = hdr.name
                        elif cur_main is not None:
                            actual_fast_lengths[cur_main] += len(line.strip())
            except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
                raise WGSExtractError(
                    f"Could not read consensus FASTA {target.name}: {exc}"
                ) from exc
            for name, declared_len in list(contig_lengths.items()):
                if declared_len == 0 and actual_fast_lengths.get(name, 0) > 0:
                    contig_lengths[name] = actual_fast_lengths[name]
            contig_count = len(contig_lengths)
            if contig_count == 0:
                raise WGSExtractError(f"No reference sequences found in {target.name}.")
            total_bases = sum(contig_lengths.values())
            build = infer_cfasta_build(meta, contig_lengths or None)

        return CfastaInfoSummary(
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
            is_haploid=is_haploid,
            target=target_tag,
            haplotype=haplotype_tag,
            contig_names=tuple(contig_lengths),
            source_file=source_file,
            source_ard=source_ard,
            source_gbases=source_gbases,
        )

    # Detailed single-pass scan.
    initial_lengths = (
        {n: e.length for n, e in fai_main.items()} if idx_state == "present" else {}
    )
    provisional_build = infer_cfasta_build(meta, initial_lengths or None)
    par_intervals = x_par_intervals(provisional_build)

    code_counts: dict[str, int] = dict.fromkeys(_DISPLAY_CODE_ORDER, 0)
    accums: list[_ContigAccum] = []
    ins_anchors: list[tuple[str, int, str]] = []
    issues: list[str] = []
    known_names: set[str] = set()
    active_main: _ContigAccum | None = None
    active_main_is_x = False
    # Keep only counters for insertion bodies, not their sequences.
    active_ins: tuple[FastaHeader, str, int, int] | None = None
    ins_total = 0
    ins_ln_failed = False
    any_ln_checked = False
    seen_any_header = False
    leading_text_warned = False
    buf: list[str] = []
    buf_bytes = 0

    def _flush_buf() -> None:
        nonlocal buf_bytes
        if not buf or active_main is None:
            return
        chunk = "".join(buf)
        buf.clear()
        buf_bytes = 0
        _accumulate_chunk(
            active_main,
            chunk,
            code_counts,
            is_x=active_main_is_x,
            par=par_intervals,
        )

    def _finish_ins() -> None:
        nonlocal active_ins, ins_ln_failed, any_ln_checked
        if active_ins is None:
            return
        hdr, _chrom, actual, non_acgt = active_ins
        if non_acgt:
            issues.append(
                f"Insertion contig '{hdr.name}' has {non_acgt:,} character(s) other than "
                f"uppercase ACGT in a {HAPLOID_FASTA_FORMAT_VERSION} file."
            )
        declared = _parse_optional_int(hdr.modifiers.get("LN"))
        if declared is not None:
            any_ln_checked = True
            if declared != actual:
                ins_ln_failed = True
                issues.append(
                    f"Insertion contig '{hdr.name}' length mismatch: LN={declared}, actual={actual}."
                )
        active_ins = None

    try:
        if is_binary:
            from .bfa import decode_bfa_to_ascii, iter_bfa_file

            for hdr, seq_bytes in iter_bfa_file(target, sample=True):
                checkpoint()
                seen_any_header = True
                anchor = parse_insertion_anchor(hdr, known_names)
                if anchor is not None:
                    ins_chrom, ins_pos = anchor
                    ins_total += 1
                    ins_anchors.append((ins_chrom, ins_pos, hdr.name))
                    active_ins = (hdr, ins_chrom, len(seq_bytes), 0)
                    _finish_ins()
                else:
                    base_chrom, reg_start1, reg_end1 = parse_region_spec(
                        hdr.name, known_contigs=known_names, strict=False
                    )
                    known_names.add(base_chrom)
                    known_names.add(hdr.name)
                    acc = _ContigAccum(hdr, base_chrom, reg_start1, reg_end1)
                    accums.append(acc)
                    is_x = _norm_chrom_key(base_chrom) == "X"
                    if is_x and par_intervals is None:
                        so_far = {a.header.name: a.length for a in accums[:-1]}
                        if (
                            x_ln := _parse_optional_int(hdr.modifiers.get("LN"))
                        ) is not None:
                            so_far[hdr.name] = x_ln
                        inferred_now = infer_cfasta_build(meta, so_far or None)
                        par_intervals = x_par_intervals(inferred_now)
                    for off in range(0, len(seq_bytes), _CHUNK_BUFFER_BYTES):
                        chunk = decode_bfa_to_ascii(
                            seq_bytes[off : off + _CHUNK_BUFFER_BYTES]
                        ).decode("ascii")
                        _accumulate_chunk(
                            acc,
                            chunk,
                            code_counts,
                            is_x=is_x,
                            par=par_intervals,
                        )
        else:
            with open_text_maybe_gz(target, sample=True) as handle:
                for lineno, raw_line in enumerate(handle, start=1):
                    if lineno & 0xFFFF == 0:
                        checkpoint()
                    if raw_line.startswith(">"):
                        _flush_buf()
                        _finish_ins()
                        active_main = None
                        seen_any_header = True
                        hdr = parse_fasta_header(raw_line)
                        anchor = parse_insertion_anchor(hdr, known_names)
                        if anchor is not None:
                            ins_chrom, ins_pos = anchor
                            ins_total += 1
                            ins_anchors.append((ins_chrom, ins_pos, hdr.name))
                            active_ins = (hdr, ins_chrom, 0, 0)
                        else:
                            base_chrom, reg_start1, reg_end1 = parse_region_spec(
                                hdr.name, known_contigs=known_names, strict=False
                            )
                            known_names.add(base_chrom)
                            known_names.add(hdr.name)
                            acc = _ContigAccum(hdr, base_chrom, reg_start1, reg_end1)
                            accums.append(acc)
                            active_main = acc
                            active_main_is_x = _norm_chrom_key(base_chrom) == "X"
                            if active_main_is_x and par_intervals is None:
                                so_far = {a.header.name: a.length for a in accums[:-1]}
                                if (
                                    x_ln := _parse_optional_int(hdr.modifiers.get("LN"))
                                ) is not None:
                                    so_far[hdr.name] = x_ln
                                inferred_now = infer_cfasta_build(meta, so_far or None)
                                par_intervals = x_par_intervals(inferred_now)
                    else:
                        stripped = raw_line.strip()
                        if not stripped:
                            continue
                        if not seen_any_header:
                            if not leading_text_warned:
                                leading_text_warned = True
                                issues.append(
                                    "Unexpected sequence text before the first FASTA header."
                                )
                            continue
                        if active_main is not None:
                            buf.append(stripped)
                            buf_bytes += len(stripped)
                            if buf_bytes >= _CHUNK_BUFFER_BYTES:
                                _flush_buf()
                        elif active_ins is not None:
                            hdr, ins_chrom, cur_len, non_acgt = active_ins
                            if strict_haploid:
                                non_acgt += len(stripped) - sum(
                                    stripped.count(base) for base in _HOM_UPPER
                                )
                            active_ins = (
                                hdr,
                                ins_chrom,
                                cur_len + len(stripped),
                                non_acgt,
                            )
                _flush_buf()
                _finish_ins()
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as exc:
        raise WGSExtractError(
            f"Could not read consensus FASTA {target.name}: {exc}"
        ) from exc

    if not accums:
        raise WGSExtractError(f"No reference sequences found in {target.name}.")

    actual_lengths = {acc.header.name: acc.length for acc in accums}
    build = infer_cfasta_build(meta, actual_lengths or None)
    inferred_sex = None if is_haploid else _infer_sex(accums)

    # Match each insertion contig to its owning main contig accumulator by chrom + coordinate.
    ins_per_acc: dict[int, int] = {}
    acc_by_base: dict[str, list[int]] = {}
    for idx_a, acc in enumerate(accums):
        acc_by_base.setdefault(acc.base_chrom, []).append(idx_a)
    base_chrom_list = list(acc_by_base)
    for ins_chrom, ins_pos, ins_name in ins_anchors:
        matched_base = (
            ins_chrom
            if ins_chrom in acc_by_base
            else match_chromosome_name(ins_chrom, base_chrom_list)
        )
        owner_idx: int | None = None
        if matched_base is not None:
            for idx_a in acc_by_base[matched_base]:
                cand = accums[idx_a]
                if cand.start1 <= ins_pos <= cand.start1 + cand.length - 1:
                    owner_idx = idx_a
                    break
        if owner_idx is None:
            issues.append(
                f"Orphan or out-of-range insertion contig '{ins_name}' "
                f"(anchor {ins_chrom}:{ins_pos})."
            )
        else:
            ins_per_acc[owner_idx] = ins_per_acc.get(owner_idx, 0) + 1

    explicit_ref = Path(ref).expanduser() if ref else None
    ref_md5s: dict[tuple[str, int, int | None], str] | None = None
    resolved_ref_path: str | None = None
    if verify_md5:
        if explicit_ref is not None and not explicit_ref.exists():
            raise WGSExtractError(f"Reference FASTA not found: {explicit_ref}")
        resolved_ref_path = resolve_ref_for_cfa(explicit_ref, str(target))
        if not resolved_ref_path or not Path(resolved_ref_path).is_file():
            raise WGSExtractError(
                "Reference FASTA required for --verify-md5; pass --ref or install "
                "the reference named in [reference=...]."
            )
        ref_md5s = _compute_reference_md5s(resolved_ref_path, accums)

    # Compute reference N counts for whole-contig entries so called % adjusts
    # for uncallable reference N gaps (may exceed 100% near N boundaries).
    whole_contig_lens = {
        acc.base_chrom: acc.length
        for acc in accums
        if acc.start1 == 1 and acc.end1 is None and acc.length > 0
    }
    from wgsextract_cli.core.alignment.metrics import contig_key

    ref_n_lengths: dict[str, int] = {}
    if whole_contig_lens:
        n_ref_path: str | None = None
        if explicit_ref is not None and explicit_ref.is_file():
            n_ref_path = str(explicit_ref)
        else:
            header_ref_code = (meta.get("reference") or "").strip().lower()
            if header_ref_code:
                cand_ref = resolved_ref_path
                if cand_ref is None:
                    try:
                        cand_ref = resolve_ref_for_cfa(explicit_ref, str(target))
                    except (WGSExtractError, OSError):
                        cand_ref = None
                if cand_ref and Path(cand_ref).is_file():
                    from wgsextract_cli.core.ref_library.assets import input_stem

                    if input_stem(cand_ref).lower() == header_ref_code:
                        n_ref_path = cand_ref
        if n_ref_path:
            from wgsextract_cli.core.alignment.ncounts import reference_n_lengths

            ref_n_info = reference_n_lengths(
                whole_contig_lens,
                None,
                n_ref_path,
            )
            ref_n_lengths = dict(ref_n_info.n_lengths)

    contig_stats: list[ContigStats] = []
    any_md5_declared = False
    for idx_a, acc in enumerate(accums):
        declared_ln = _parse_optional_int(acc.header.modifiers.get("LN"))
        ln_ok = (declared_ln == acc.length) if declared_ln is not None else None
        if declared_ln is not None:
            any_ln_checked = True
        if ln_ok is False:
            issues.append(
                f"Contig '{acc.header.name}' length mismatch: LN={declared_ln}, actual={acc.length}."
            )
        ins_here = ins_per_acc.get(idx_a, 0)
        if acc.insertions != ins_here:
            issues.append(
                f"Contig '{acc.header.name}' insertion mismatch: "
                f"{acc.insertions:,} lowercase anchors vs {ins_here:,} insertion contigs."
            )
        if acc.invalid_chars > 0:
            issues.append(
                f"Contig '{acc.header.name}' has {acc.invalid_chars:,} invalid character(s)."
            )
        if is_haploid and strict_haploid and (acc.het_snv > 0 or acc.het_del > 0):
            issues.append(
                f"Contig '{acc.header.name}' has {acc.het_snv + acc.het_del:,} "
                f"diploid ambiguity code(s) in a {HAPLOID_FASTA_FORMAT_VERSION} file."
            )

        md5_decl = acc.header.modifiers.get("M5")
        md5_ok: bool | None = None
        if ref_md5s is not None and md5_decl:
            any_md5_declared = True
            expected_md5 = ref_md5s.get((acc.base_chrom, acc.start1, acc.end1))
            if expected_md5 is None:
                md5_ok = False
                issues.append(
                    f"Contig '{acc.header.name}' not found in reference for M5 verification."
                )
            else:
                md5_ok = expected_md5.lower() == md5_decl.lower()
                if not md5_ok:
                    issues.append(
                        f"Contig '{acc.header.name}' M5 mismatch: header {md5_decl}, "
                        f"reference {expected_md5}."
                    )

        called = acc.called
        ref_n_bases = (
            ref_n_lengths.get(contig_key(acc.base_chrom), 0)
            if acc.start1 == 1 and acc.end1 is None
            else 0
        )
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
                ploidy=(
                    (1.0 if called > 0 else 0.0)
                    if is_haploid
                    else _contig_ploidy(acc.base_chrom, called, inferred_sex)
                ),
                ref_n_bases=ref_n_bases,
            )
        )

    if ref_md5s is not None and not any_md5_declared:
        issues.append("No contigs declared [M5=...] tags for MD5 verification.")

    if ins_ln_failed or any(c.ln_ok is False for c in contig_stats):
        totals_ln_ok: bool | None = False
    elif any_ln_checked:
        totals_ln_ok = True
    else:
        totals_ln_ok = None

    if ref_md5s is None:
        totals_md5_ok: bool | None = None
    elif any(c.md5_ok is False for c in contig_stats):
        totals_md5_ok = False
    elif any(c.md5_ok is True for c in contig_stats):
        totals_md5_ok = True
    else:
        totals_md5_ok = None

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
        ln_ok=totals_ln_ok,
        md5_declared=None,
        md5_ok=totals_md5_ok,
        ploidy=None,
        ref_n_bases=sum(c.ref_n_bases for c in contig_stats),
    )

    return CfastaInfoSummary(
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
        md5_verified=totals_md5_ok is True,
        integrity_issues=tuple(issues),
        totals=totals,
        contigs=tuple(contig_stats),
        code_counts=code_counts,
        is_haploid=is_haploid,
        target=target_tag,
        haplotype=haplotype_tag,
        contig_names=tuple(c.name for c in contig_stats),
        source_file=source_file,
        source_ard=source_ard,
        source_gbases=source_gbases,
    )
