"""Shared parsing and metadata helpers for consumer microarray RAW genotype files.

Used by both ``raw_info`` (single-file detailed analysis) and ``raw_compare``
(pairwise RAW comparison) so both handle plain/gzip/ZIP exports, 4-column and
5-column layouts, PAR regions, strand quirks, build detection, and sex
inference identically.
"""

from __future__ import annotations

import csv
import hashlib
import re
import zipfile
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import chain
from pathlib import Path

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.chromosomes import chromosome_name, strip_chr_prefix
from wgsextract_cli.core.microarray.quirks import load_strand_quirks
from wgsextract_cli.core.microarray.revisions import (
    _BUILD_CUES,
    _CHIP_CUES,
    _COLUMN_LABELS,
    _HEADER_LIMIT,
    _VENDOR_CUES,
    Detection,
    RawExport,
    _first,
    _header_month,
    decode_text,
    detect,
    fingerprint,
    read_raw_bytes,
)
from wgsextract_cli.core.microarray.templates import sort_alleles, vendor_chrom
from wgsextract_cli.core.par_regions import PAR_REGIONS, is_par_x
from wgsextract_cli.core.utils import WGSExtractError

NOCALL_CHARS = frozenset("-0?N.")
SNV_BASES = frozenset("ACGT")
INDEL_BASES = frozenset("ID")
COMPLEMENT = str.maketrans("ACGT", "TGCA")
PAR_RAW_CHROMS = frozenset({"25", "XY", "PAR", "PAR1", "PAR2"})
FORWARD_STRAND_VENDORS = frozenset(
    {
        "23andMe",
        "AncestryDNA",
        "FamilyTreeDNA",
        "Genera",
        "Living DNA",
        "MTHFR Genetics",
        "MyHeritage",
        "Nucleus",
        "SelfDecode",
        "meuDNA",
        "tellmeGen",
    }
)
_FORWARD_STRAND_CUE = re.compile(r"\b(?:plus|forward(?:\s*\(\+\))?)\s+strand\b", re.I)
_NON_FORWARD_STRAND_CUE = re.compile(
    r"\b(?:minus|negative|bottom|reverse(?:\s*\(-\))?)[-\s]+strand\b"
    r"|\b(?:not|non)[-\s]+(?:on\s+(?:the\s+)?)?(?:plus|forward)\b",
    re.I,
)
_STRAND_DIRECTIVE = re.compile(
    r"^#+\s*(?:genotype\s+)?strand(?:\s+orientation)?\s*[:=](.*)$", re.I
)
_FORWARD_STRAND_VALUES = frozenset({"forward", "plus", "+", "forward (+)", "plus (+)"})
X_PAR_RANGES: dict[str, tuple[tuple[int, int], ...]] = {
    "hg18": PAR_REGIONS["NCBI36"].x_pars,
    "hg19": PAR_REGIONS["GRCh37"].x_pars,
    "hg38": PAR_REGIONS["GRCh38"].x_pars,
    "t2t": PAR_REGIONS["T2T-CHM13v2.0"].x_pars,
}


def build_key(build: str | None) -> str | None:
    """Normalize a build string to a canonical key (including ``hg18`` for NCBI36)."""
    if not build:
        return None
    canon = canonical_build(build)
    if canon is not None:
        return canon
    cleaned = build.strip().lower().replace("-", "").replace("_", "").replace(" ", "")
    if cleaned in {"36", "b36", "build36", "hg18", "ncbi36"}:
        return "hg18"
    return cleaned


RawRow = tuple[str, str, str, int, str]
StrandQuirkMap = dict[tuple[str, str, int], tuple[frozenset[str], frozenset[str]]]


@dataclass(frozen=True)
class ParsedRawFile:
    """Parsed markers and detected metadata for one consumer microarray RAW file."""

    filename: str
    md5: str
    header: list[str]
    layout: str
    skipped_lines: int
    rows: list[RawRow]
    export: RawExport
    detection: Detection
    vendor_version: str
    build: str | None
    build_source: str
    strand_quirks: StrandQuirkMap


def file_md5(path: Path) -> str:
    digest = hashlib.md5(usedforsecurity=False)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def raw_stem(path: Path) -> str:
    """File stem stripping common archive/text extensions so outputs read cleanly."""
    name = path.name
    for suffix in (".gz", ".zip", ".txt", ".csv", ".tsv"):
        if name.lower().endswith(suffix):
            name = name[: -len(suffix)]
    return name or path.stem


def normalize_chrom(raw: str) -> str:
    cleaned = strip_chr_prefix(raw.strip().upper(), ignore_case=True)
    return chromosome_name(vendor_chrom(cleaned), prefixed=False)


def is_par_raw_chrom(raw_chrom: str) -> bool:
    return (
        strip_chr_prefix(raw_chrom.strip().upper(), ignore_case=True) in PAR_RAW_CHROMS
    )


def is_x_par(raw_chrom: str, pos: int, build: str | None) -> bool | None:
    """Return whether a probe lies in a pseudoautosomal region (PAR1/PAR2).

    Returns ``True`` for explicit PAR chromosomes or coordinates inside the
    build's chrX PAR1/PAR2 intervals, ``False`` for non-X chromosomes or
    confirmed non-PAR chrX coordinates, and ``None`` (unclassified) when
    ``raw_chrom`` is chrX and ``build`` is unknown.
    """
    if is_par_raw_chrom(raw_chrom):
        return True
    if normalize_chrom(raw_chrom) != "X":
        return False
    return is_par_x(pos, build)


def normalize_genotype(raw: str) -> tuple[str, bool]:
    """Return ``(canonical_allele, is_nocall)`` for a raw genotype string."""
    cleaned = raw.strip().upper()
    if not cleaned or any(ch in NOCALL_CHARS for ch in cleaned):
        return "--", True
    if len(cleaned) == 2:
        return sort_alleles(cleaned), False
    return cleaned, False


def is_valid_genotype(raw_gt: str) -> bool:
    """Validate that a genotype field uses only supported SNP, indel, or no-call symbols."""
    cleaned = raw_gt.strip().upper()
    if not cleaned:
        return True
    if len(cleaned) > 2:
        return False
    chars = set(cleaned)
    if chars <= SNV_BASES or chars <= INDEL_BASES or chars <= NOCALL_CHARS:
        return True
    # Allow partial no-calls such as "A-" or "-I", normalized to no-call.
    valid_alleles = SNV_BASES | INDEL_BASES
    return (
        len(cleaned) == 2
        and bool(chars & NOCALL_CHARS)
        and chars <= (valid_alleles | NOCALL_CHARS)
    )


def infer_delimiter(body: Sequence[str]) -> str:
    """Infer TSV vs CSV from column headers or structurally valid data rows."""
    sample = body[:50]
    for line in sample:
        for delim in ("\t", ","):
            if delim not in line:
                continue
            parts = (
                next(csv.reader([line], delimiter=delim))
                if '"' in line
                else line.split(delim)
            )
            if len(parts) >= 4 and parts[0].strip().lower() in _COLUMN_LABELS:
                return delim
    for line in sample:
        for delim in ("\t", ","):
            if delim not in line:
                continue
            parts = (
                next(csv.reader([line], delimiter=delim))
                if '"' in line
                else line.split(delim)
            )
            if (
                len(parts) >= 4
                and parts[0].strip()
                and parts[1].strip()
                and parts[2].strip().isdigit()
            ):
                return delim
    return "\t" if any("\t" in line for line in sample) else ","


def parse_rows(
    lines: list[str], name: str, *, sex_chromosomes_only: bool = False
) -> tuple[list[str], str, int, list[RawRow]]:
    """Parse raw microarray lines into ``(header, layout, skipped, rows)``.

    Each parsed row is ``(rsid, raw_chrom, norm_chrom, pos, raw_genotype)``.
    Badly formatted data lines are counted in ``skipped`` rather than aborting.
    """
    header = [line.strip() for line in lines[:_HEADER_LIMIT] if line[:1] == "#"]
    body = [line for line in lines if line[:1] != "#" and line.strip()]
    if not body:
        raise WGSExtractError(f"{name} contains no markers.")
    delimiter = infer_delimiter(body)
    has_quotes = any('"' in line for line in body)
    parsed_fields = (
        csv.reader(body, delimiter=delimiter)
        if has_quotes
        else (line.split(delimiter) for line in body)
    )
    first = next(parsed_fields)
    if first and first[0].strip().lower() in _COLUMN_LABELS:
        header.append(delimiter.join(first))

    skipped = 0
    rows: list[RawRow] = []
    first_col_count = 0

    for fields in chain((first,), parsed_fields):
        if not fields:
            continue
        first_cell = fields[0].strip().lower()
        if first_cell in _COLUMN_LABELS:
            continue
        if len(fields) < 4:
            skipped += 1
            continue
        if sex_chromosomes_only and fields[1].strip().lower() not in {
            "x",
            "y",
            "chrx",
            "chry",
            "23",
            "24",
            "chr23",
            "chr24",
        }:
            continue
        rsid = fields[0].strip()
        raw_chrom = fields[1].strip()
        pos_text = fields[2].strip()
        if not rsid or not raw_chrom or not pos_text.isdigit():
            skipped += 1
            continue
        try:
            pos = int(pos_text)
        except ValueError:
            skipped += 1
            continue
        if len(fields) >= 5:
            a1 = fields[3].strip()
            a2 = fields[4].strip()
            raw_gt = f"{a1}{a2}" if (a1 or a2) else "--"
            cols = 5
        else:
            raw_gt = fields[3].strip()
            cols = 4
        if not is_valid_genotype(raw_gt):
            skipped += 1
            continue
        if first_col_count == 0:
            first_col_count = cols
        rows.append((rsid, raw_chrom, normalize_chrom(raw_chrom), pos, raw_gt))

    if not rows and not sex_chromosomes_only:
        raise WGSExtractError(f"{name} contains no valid markers.")
    layout = ("tsv" if delimiter == "\t" else "csv") + str(first_col_count or 4)
    return header, layout, skipped, rows


def vendor_version_text(detection: Detection) -> str:
    export = detection.export
    best = detection.best
    if best is not None and (best.match in {"exact", "markers"} or best.score >= 0.5):
        rev = best.revision
        variant = f" ({rev.variant})" if rev.variant else ""
        return f"{rev.vendor} {rev.chip}{variant} — {rev.revision} [{rev.id}]"
    parts = [p for p in (export.vendor, export.declared_chip) if p]
    return ", ".join(parts) if parts else "Unknown"


def select_build(detection: Detection) -> tuple[str | None, str]:
    best = detection.best
    if best is not None and best.match == "exact":
        return best.revision.build, "detected revision"
    if detection.export.declared_build:
        return detection.export.declared_build, "file header"
    if best is not None and best.score >= 0.5:
        return best.revision.build, "closest detected revision"
    return "GRCh37", "assumed default (no build detected or declared)"


def known_build_for_par(parsed: ParsedRawFile) -> str | None:
    """Return the parsed file's build for PAR classification, or ``None`` if only assumed."""
    if not parsed.build or parsed.build_source.startswith("assumed default"):
        return None
    return parsed.build


def strand_quirk_map(detection: Detection) -> StrandQuirkMap:
    """Map ``(rsid, norm_chrom, pos) -> (reported_bases, forward_bases)`` for known
    reverse-strand markers of the detected chip revision."""
    best = detection.best
    if best is None or (best.match not in {"exact", "markers"} and best.score < 0.5):
        return {}
    rev_id = best.revision.id
    template = best.revision.template
    mapping: StrandQuirkMap = {}
    for quirk in load_strand_quirks():
        if quirk.revision == rev_id or (template and template in quirk.templates):
            key = (quirk.marker, normalize_chrom(quirk.chrom), int(quirk.position))
            mapping[key] = (frozenset(quirk.reported), frozenset(quirk.forward))
    return mapping


def normalize_strand_for_ref(
    allele: str,
    quirk_alleles: tuple[frozenset[str], frozenset[str]] | None,
) -> str:
    """Complement a reverse-strand vendor call to forward strand when unambiguous.

    Leaves already-forward calls (e.g. WGS Extract corrected exports) untouched.
    """
    if quirk_alleles is None:
        return allele
    reported_set, forward_set = quirk_alleles
    allele_chars = set(allele)
    if allele_chars <= reported_set and not (allele_chars <= forward_set):
        complemented = allele.translate(COMPLEMENT)
        return sort_alleles(complemented) if len(complemented) == 2 else complemented
    return allele


def is_forward_strand_raw(parsed: ParsedRawFile) -> bool:
    """Return True when a parsed microarray file reports forward-strand calls.

    Any header statement of another strand disqualifies the file, even beside a
    forward one: a ``# strand:`` directive, however it is spaced, or comment
    text. Otherwise a forward directive, a recognized forward-strand commercial
    vendor (from header cues or a confident chip-revision match) or a
    forward/plus strand comment confirms forward-strand orientation.
    """
    comments = "\n".join(line for line in parsed.header if line.startswith("#"))
    if _NON_FORWARD_STRAND_CUE.search(comments):
        return False
    explicit = {
        " ".join(match[1].lower().split()).rstrip(".")
        for line in parsed.header
        if (match := _STRAND_DIRECTIVE.match(line))
    }
    if explicit:
        return explicit <= _FORWARD_STRAND_VALUES
    if parsed.export.vendor in FORWARD_STRAND_VENDORS:
        return True
    best = parsed.detection.best
    if (
        best is not None
        and (best.match in {"exact", "markers"} or best.score >= 0.5)
        and best.revision.vendor in FORWARD_STRAND_VENDORS
    ):
        return True
    return bool(_FORWARD_STRAND_CUE.search(comments))


def parse_raw_file(
    path: str | Path, *, template_roots: Sequence[str] = ()
) -> ParsedRawFile:
    """Read, parse, and detect metadata for a consumer microarray RAW export."""
    file_path = Path(path).expanduser()
    try:
        md5_hex = file_md5(file_path)
        text = decode_text(read_raw_bytes(file_path))
        lines = text.splitlines()
        del text
        header, layout, skipped_lines, rows = parse_rows(lines, file_path.name)
        del lines
    except (
        OSError,
        EOFError,
        UnicodeDecodeError,
        csv.Error,
        zlib.error,
        zipfile.BadZipFile,
    ) as error:
        raise WGSExtractError(
            f"Cannot read microarray file {file_path}: {error}"
        ) from error

    header_text = "\n".join(header)
    declared_chip = next(
        (m.group(1) for pattern in _CHIP_CUES if (m := pattern.search(header_text))),
        None,
    )
    build_header_text = "\n".join(
        line
        for line in header_text.splitlines()
        if not line.lstrip("# ")
        .lower()
        .startswith(("source:", "generated from", "generated by", "provenance:"))
    )
    export = RawExport(
        vendor=_first(_VENDOR_CUES, header_text),
        declared_chip=declared_chip,
        declared_build=_first(_BUILD_CUES, build_header_text),
        export_month=_header_month(header_text),
        layout=layout,
        fingerprint=fingerprint(
            (rsid, raw_chrom, str(pos)) for rsid, raw_chrom, _, pos, _ in rows
        ),
    )
    detection = detect(export, template_roots=template_roots)
    build, build_source = select_build(detection)
    return ParsedRawFile(
        filename=file_path.name,
        md5=md5_hex,
        header=header,
        layout=layout,
        skipped_lines=skipped_lines,
        rows=rows,
        export=export,
        detection=detection,
        vendor_version=vendor_version_text(detection),
        build=build,
        build_source=build_source,
        strand_quirks=strand_quirk_map(detection),
    )
