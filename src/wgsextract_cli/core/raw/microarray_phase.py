"""Mendelian trio and duo phasing of consumer microarray RAW files.

Phases a proband microarray RAW file into maternal and paternal microarray
files using one or both parent files (microarray RAW or ``.cfa``/``.cfa.gz``).
Retains the child's file format (header, delimiter, quoting, 4-col vs 5-col
layout) and always writes doubled-letter calls (e.g. ``AA``, ``CC``, ``II``)
for third-party compatibility (GEDMatch, DNA Painter, etc.).
"""

from __future__ import annotations

import csv
import io
import tempfile
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.atomic_output import publish_output_set
from wgsextract_cli.core.microarray.raw_parse import (
    INDEL_BASES,
    SNV_BASES,
    ParsedRawFile,
    build_key,
    infer_delimiter,
    is_x_par,
    normalize_chrom,
    normalize_genotype,
    parse_raw_file,
    raw_stem,
)
from wgsextract_cli.core.microarray.revisions import (
    _COLUMN_LABELS,
    decode_text,
    read_raw_bytes,
)
from wgsextract_cli.core.microarray.templates import (
    apply_provenance_to_header,
    format_provenance_line,
    sort_alleles,
)
from wgsextract_cli.core.raw._cfasta_phase_alleles import (
    ContigPhaseStats,
    PhaseResult,
)
from wgsextract_cli.core.raw._io import parse_region_spec
from wgsextract_cli.core.raw.consensus_codes import DELETION_CHARS
from wgsextract_cli.core.raw.reader import (
    ConsensusFastaReader,
    is_cfasta_path,
    is_hfasta_path,
)
from wgsextract_cli.core.utils import UsageError, WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

__all__ = ["microarray_output_suffix", "phase_microarray_trio"]

_VALID_BASES = SNV_BASES | INDEL_BASES
_SiteKey = tuple[str, int]
_AllelePair = tuple[str, str]


@dataclass(frozen=True)
class _ChildFormat:
    """Formatting conventions detected from the proband's microarray RAW file."""

    header_lines: list[str]
    eol: str
    delimiter: str
    quoted: bool
    five_col: bool
    nocall_4col: str
    nocall_5col: str
    inner_suffix: str


def _inner_suffix_from_name(name: str) -> str:
    lower = name.lower()
    for strip_ext in (".gz", ".zip"):
        if lower.endswith(strip_ext):
            name = name[: -len(strip_ext)]
            lower = name.lower()
    for ext in (".csv", ".tsv", ".txt"):
        if lower.endswith(ext):
            return ext
    return ".txt"


def _inner_member_name(path: Path) -> str:
    if path.suffix.lower() == ".zip":
        try:
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    if not info.is_dir() and not info.filename.startswith("__MACOSX"):
                        return Path(info.filename).name
        except (OSError, zipfile.BadZipFile):
            pass
    return path.name


def microarray_output_suffix(path: Path) -> str:
    """Return the plain text suffix (``.txt``, ``.csv``, or ``.tsv``) matching *path*."""
    return _inner_suffix_from_name(_inner_member_name(path))


def _detect_child_format(path: Path) -> _ChildFormat:
    raw_bytes = read_raw_bytes(path)
    text = decode_text(raw_bytes)
    eol = "\r\n" if "\r\n" in text else "\n"
    raw_lines = text.splitlines()

    header_lines: list[str] = []
    body_lines: list[str] = []
    seen_body = False
    for line in raw_lines:
        if not seen_body and line.startswith("#"):
            header_lines.append(line)
        elif line.strip():
            seen_body = True
            body_lines.append(line)

    delimiter = infer_delimiter(body_lines)
    quoted = False
    five_col = False
    nocall_4col = "--"
    nocall_5col = "0"

    if body_lines:
        first_line = body_lines[0]
        first_fields = (
            next(csv.reader([first_line], delimiter=delimiter))
            if '"' in first_line
            else first_line.split(delimiter)
        )
        if first_fields and first_fields[0].strip().lower() in _COLUMN_LABELS:
            header_lines.append(first_line)
            data_sample = body_lines[1:201]
        else:
            data_sample = body_lines[:200]

        for line in data_sample:
            if not quoted and line.lstrip().startswith('"'):
                quoted = True
            fields = (
                next(csv.reader([line], delimiter=delimiter))
                if '"' in line
                else line.split(delimiter)
            )
            if len(fields) >= 5:
                five_col = True
                a1 = fields[3].strip()
                a2 = fields[4].strip()
                if a1 == "-" or a2 == "-":
                    nocall_5col = "-"
                elif a1 == "0" or a2 == "0":
                    nocall_5col = "0"
            elif len(fields) >= 4:
                gt = fields[3].strip()
                if gt == "00":
                    nocall_4col = "00"
                elif gt == "--":
                    nocall_4col = "--"

    return _ChildFormat(
        header_lines=header_lines,
        eol=eol,
        delimiter=delimiter,
        quoted=quoted,
        five_col=five_col,
        nocall_4col=nocall_4col,
        nocall_5col=nocall_5col,
        inner_suffix=_inner_suffix_from_name(_inner_member_name(path)),
    )


def _decode_raw_pair(raw_gt: str) -> _AllelePair | None:
    canon, is_nocall = normalize_genotype(raw_gt)
    if is_nocall:
        return None
    if len(canon) == 1 and canon in _VALID_BASES:
        return (canon, canon)
    if len(canon) == 2 and canon[0] in _VALID_BASES and canon[1] in _VALID_BASES:
        return (canon[0], canon[1])
    return None


def _load_parent_microarray(
    path: Path,
) -> tuple[str, str | None, dict[_SiteKey, _AllelePair]]:
    parsed = parse_raw_file(path)
    calls: dict[_SiteKey, _AllelePair] = {}
    for _rsid, _raw_chrom, norm_chrom, pos, raw_gt in parsed.rows:
        pair = _decode_raw_pair(raw_gt)
        if pair is not None:
            calls[(norm_chrom, pos)] = pair
    return raw_stem(path), parsed.build, calls


def _load_parent_cfasta(
    path: Path,
    child_sites_by_chrom: dict[str, set[int]],
) -> tuple[str, str | None, dict[_SiteKey, _AllelePair]]:
    calls: dict[_SiteKey, _AllelePair] = {}
    with ConsensusFastaReader(path) as reader:
        sample = reader.sample or raw_stem(path)
        build = reader.build
        contig_names = list(reader.main_contigs.keys())
        query_sites: list[tuple[str, int]] = []
        norm_by_query: dict[tuple[str, int], _SiteKey] = {}
        for norm_chrom, positions in child_sites_by_chrom.items():
            if not positions:
                continue
            matched = match_chromosome_name(norm_chrom, contig_names)
            if matched is None:
                continue
            for pos in sorted(positions):
                q = (matched, pos)
                query_sites.append(q)
                norm_by_query[q] = (norm_chrom, pos)
        if not query_sites:
            return sample, build, calls
        site_calls = reader.fetch_sites(query_sites)
        for q, site_call in site_calls.items():
            if site_call.is_unread:
                continue
            norm_key = norm_by_query[q]
            upper = site_call.upper_code
            if upper == "I":
                calls[norm_key] = ("I", "I")
            elif upper == "E":
                calls[norm_key] = ("D", "D")
            elif upper == "L":
                calls[norm_key] = ("D", "I")
            elif upper in DELETION_CHARS:
                calls[norm_key] = ("D", "D")
            else:
                a1, a2 = site_call.alleles
                if a1 in SNV_BASES and a2 in SNV_BASES:
                    calls[norm_key] = (a1, a2)
    return sample, build, calls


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
            canon = build_key(raw) or raw.lower()
            present.append((label, raw, canon))
    if len({canon for _, _, canon in present}) > 1:
        summary = ", ".join(f"{label}={raw}" for label, raw, _ in present)
        raise WGSExtractError(
            f"Build mismatch between trio/duo files ({summary}). "
            "Liftover files to a common reference build before phasing."
        )


def _infer_proband_male(parsed: ParsedRawFile) -> bool:
    y_total = 0
    y_called = 0
    x_nonpar_called = 0
    x_nonpar_het = 0
    for _rsid, raw_chrom, norm_chrom, pos, raw_gt in parsed.rows:
        pair = _decode_raw_pair(raw_gt)
        if norm_chrom == "Y":
            y_total += 1
            if pair is not None:
                y_called += 1
        elif norm_chrom == "X" and is_x_par(raw_chrom, pos, parsed.build) is False:
            if pair is not None:
                x_nonpar_called += 1
                if pair[0] != pair[1]:
                    x_nonpar_het += 1
    if x_nonpar_called >= 50:
        if x_nonpar_het / x_nonpar_called >= 0.05:
            return False
        if y_total == 0 or y_called >= 10 or (y_called / y_total) >= 0.05:
            return True
    return y_total > 0 and (y_called >= 10 or (y_called / y_total) >= 0.05)


def _phase_diploid_site(
    child: _AllelePair,
    mom: _AllelePair | None,
    dad: _AllelePair | None,
) -> tuple[str | None, str | None, bool, bool]:
    """Resolve one diploid site into ``(mat_allele, pat_allele, het_phased, violation)``."""
    a, b = child
    if a == b:
        violation = (mom is not None and a not in mom) or (
            dad is not None and a not in dad
        )
        return a, a, False, violation
    opt1 = (mom is None or a in mom) and (dad is None or b in dad)
    opt2 = (mom is None or b in mom) and (dad is None or a in dad)
    if opt1 and not opt2:
        return a, b, True, False
    if opt2 and not opt1:
        return b, a, True, False
    if not opt1 and not opt2:
        return None, None, False, True
    return None, None, False, False


def _format_row(
    fmt: _ChildFormat,
    rsid: str,
    raw_chrom: str,
    pos: int,
    alleles: _AllelePair | None,
) -> str:
    if fmt.five_col:
        if alleles is None:
            a1, a2 = fmt.nocall_5col, fmt.nocall_5col
        else:
            a1, a2 = alleles
        fields = [rsid, raw_chrom, str(pos), a1, a2]
    else:
        if alleles is None:
            gt = fmt.nocall_4col
        else:
            gt = sort_alleles(alleles[0] + alleles[1])
        fields = [rsid, raw_chrom, str(pos), gt]

    if fmt.quoted:
        buf = io.StringIO()
        writer = csv.writer(
            buf,
            delimiter=fmt.delimiter,
            quoting=csv.QUOTE_ALL,
            lineterminator="",
        )
        writer.writerow(fields)
        return buf.getvalue()
    return fmt.delimiter.join(fields)


def _format_header(
    fmt: _ChildFormat,
    provenance_line: str,
) -> str:
    if not fmt.header_lines:
        return ""
    head = fmt.eol.join(fmt.header_lines) + fmt.eol
    return apply_provenance_to_header(head, provenance_line)


def _chrom_mode(norm_chrom: str, proband_male: bool) -> str:
    if norm_chrom == "MT":
        return "maternal"
    if norm_chrom == "Y":
        return "paternal" if proband_male else "absent"
    if norm_chrom == "X":
        return "maternal" if proband_male else "diploid"
    return "diploid"


def phase_microarray_trio(
    proband_path: str | Path,
    *,
    mother_path: str | Path | None = None,
    father_path: str | Path | None = None,
    maternal_out: str | Path,
    paternal_out: str | Path,
    region: str | None = None,
    unphased: str = "iupac",
) -> PhaseResult:
    """Phase a proband microarray RAW file using one or both parent files."""
    if mother_path is None and father_path is None:
        raise UsageError(
            "consensus phase requires at least one parent file (--mother and/or --father)."
        )
    if unphased not in ("iupac", "n"):
        raise UsageError(
            f"Invalid --unphased mode {unphased!r}; expected 'iupac' or 'n'."
        )

    proband = Path(proband_path)
    mother = Path(mother_path) if mother_path is not None else None
    father = Path(father_path) if father_path is not None else None
    mat_dest = Path(maternal_out)
    pat_dest = Path(paternal_out)

    child_fmt = _detect_child_format(proband)
    parsed_child = parse_raw_file(proband)
    proband_sample = raw_stem(proband)
    proband_male = _infer_proband_male(parsed_child)

    region_filter: tuple[str, int | None, int | None] | None = None
    if region:
        r_chrom, r_start, r_end = parse_region_spec(region)
        region_filter = (normalize_chrom(r_chrom), r_start, r_end)

    filtered_rows = []
    child_sites_by_chrom: dict[str, set[int]] = {}
    for row in parsed_child.rows:
        _rsid, _raw_chrom, norm_chrom, pos, _raw_gt = row
        if region_filter is not None:
            f_chrom, f_start, f_end = region_filter
            if norm_chrom != f_chrom:
                continue
            if f_start is not None and pos < f_start:
                continue
            if f_end is not None and pos > f_end:
                continue
        filtered_rows.append(row)
        child_sites_by_chrom.setdefault(norm_chrom, set()).add(pos)

    def _load_parent(
        p: Path | None,
    ) -> tuple[str | None, str | None, dict[_SiteKey, _AllelePair]]:
        if p is None:
            return None, None, {}
        if is_cfasta_path(p) or is_hfasta_path(p):
            return _load_parent_cfasta(p, child_sites_by_chrom)
        return _load_parent_microarray(p)

    mother_sample, mother_build, mom_calls = _load_parent(mother)
    father_sample, father_build, dad_calls = _load_parent(father)
    _validate_builds(parsed_child.build, mother_build, father_build)

    stats_by_chrom: dict[str, ContigPhaseStats] = {}
    chrom_order: list[str] = []

    def _get_stats(norm_chrom: str) -> ContigPhaseStats:
        st = stats_by_chrom.get(norm_chrom)
        if st is None:
            st = ContigPhaseStats(
                contig=norm_chrom,
                length=0,
                mode=_chrom_mode(norm_chrom, proband_male),
            )
            stats_by_chrom[norm_chrom] = st
            chrom_order.append(norm_chrom)
        return st

    mat_out_rows: list[str] = []
    pat_out_rows: list[str] = []

    for rsid, raw_chrom, norm_chrom, pos, raw_gt in filtered_rows:
        st = _get_stats(norm_chrom)
        st.length += 1
        child_pair = _decode_raw_pair(raw_gt)
        if child_pair is None:
            st.unread += 1
            mat_out_rows.append(_format_row(child_fmt, rsid, raw_chrom, pos, None))
            pat_out_rows.append(_format_row(child_fmt, rsid, raw_chrom, pos, None))
            continue

        st.called += 1
        site: _SiteKey = (norm_chrom, pos)
        mom_pair = mom_calls.get(site)
        dad_pair = dad_calls.get(site)

        mat_pair: _AllelePair | None = None
        pat_pair: _AllelePair | None = None

        if norm_chrom == "MT":
            if child_pair[0] == child_pair[1]:
                a = child_pair[0]
                st.homozygous += 1
                if mom_pair is not None and a not in mom_pair:
                    st.mendelian_violations += 1
                mat_pair = (a, a)
                pat_pair = None
            else:
                st.het_total += 1
                st.het_unphased += 1
                mat_pair = child_pair if unphased == "iupac" else None
                pat_pair = None
        elif norm_chrom == "Y":
            if not proband_male:
                mat_pair = None
                pat_pair = None
            elif child_pair[0] == child_pair[1]:
                a = child_pair[0]
                st.homozygous += 1
                if dad_pair is not None and a not in dad_pair:
                    st.mendelian_violations += 1
                mat_pair = None
                pat_pair = (a, a)
            else:
                st.het_total += 1
                st.het_unphased += 1
                mat_pair = None
                pat_pair = child_pair if unphased == "iupac" else None
        elif (
            norm_chrom == "X"
            and proband_male
            and is_x_par(raw_chrom, pos, parsed_child.build) is False
        ):
            if child_pair[0] == child_pair[1]:
                a = child_pair[0]
                st.homozygous += 1
                if mom_pair is not None and a not in mom_pair:
                    st.mendelian_violations += 1
                mat_pair = (a, a)
                pat_pair = None
            else:
                st.het_total += 1
                st.het_unphased += 1
                mat_pair = child_pair if unphased == "iupac" else None
                pat_pair = None
        else:
            mat_a, pat_a, het_phased, violation = _phase_diploid_site(
                child_pair, mom_pair, dad_pair
            )
            if violation:
                st.mendelian_violations += 1
            if child_pair[0] == child_pair[1]:
                st.homozygous += 1
                mat_pair = (child_pair[0], child_pair[0])
                pat_pair = (child_pair[0], child_pair[0])
            else:
                st.het_total += 1
                if het_phased and mat_a is not None and pat_a is not None:
                    st.het_phased += 1
                    mat_pair = (mat_a, mat_a)
                    pat_pair = (pat_a, pat_a)
                else:
                    st.het_unphased += 1
                    if unphased == "iupac":
                        mat_pair = child_pair
                        pat_pair = child_pair
                    else:
                        mat_pair = None
                        pat_pair = None

        mat_out_rows.append(_format_row(child_fmt, rsid, raw_chrom, pos, mat_pair))
        pat_out_rows.append(_format_row(child_fmt, rsid, raw_chrom, pos, pat_pair))

    provenance_line = format_provenance_line(proband.name)
    header_text = _format_header(child_fmt, provenance_line)

    mat_dest.parent.mkdir(parents=True, exist_ok=True)
    pat_dest.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(
        dir=mat_dest.parent, prefix=".raw_phase_"
    ) as tmpdir:
        tmp_mat = Path(tmpdir) / mat_dest.name
        tmp_pat = Path(tmpdir) / pat_dest.name
        _write_lines(tmp_mat, header_text, mat_out_rows, child_fmt.eol)
        _write_lines(tmp_pat, header_text, pat_out_rows, child_fmt.eol)
        publish_output_set({tmp_mat: mat_dest, tmp_pat: pat_dest})

    contigs = [stats_by_chrom[c] for c in chrom_order]
    totals = ContigPhaseStats(contig="TOTAL", length=0, mode="all")
    for c in contigs:
        totals.length += c.length
        totals.called += c.called
        totals.unread += c.unread
        totals.homozygous += c.homozygous
        totals.het_total += c.het_total
        totals.het_phased += c.het_phased
        totals.het_unphased += c.het_unphased
        totals.mendelian_violations += c.mendelian_violations

    return PhaseResult(
        proband_sample=proband_sample,
        mother_sample=mother_sample,
        father_sample=father_sample,
        build=parsed_child.build,
        proband_male=proband_male,
        maternal_path=str(mat_dest),
        paternal_path=str(pat_dest),
        unphased_mode=unphased,
        region=region,
        contigs=contigs,
        totals=totals,
    )


def _write_lines(dest: Path, header_text: str, rows: Iterable[str], eol: str) -> None:
    with dest.open("w", encoding="utf-8", newline="") as fh:
        if header_text:
            fh.write(header_text)
        for row in rows:
            fh.write(row)
            fh.write(eol)
