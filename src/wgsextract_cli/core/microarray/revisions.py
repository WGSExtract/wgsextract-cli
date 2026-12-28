"""Identify the vendor, chip and revision of a consumer microarray raw-data file.

Vendors have changed marker content within one advertised chip version without
renaming it. A revision is fingerprinted by its marker-ID multiset (exact),
its marker sites (ID, chromosome, position; this separates genome builds) and
a bottom-k MinHash sketch of its IDs (similarity to unseen layouts). Only
derived fingerprints are packaged, never genotypes.
"""

from __future__ import annotations

__lazy_modules__ = ["psutil"]

import base64
import contextlib
import csv
import functools
import gzip
import hashlib
import heapq
import io
import json
import logging
import math
import re
import sys
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

import psutil

from wgsextract_cli.core.microarray.templates import (
    _resolve_templates_for_format,
    delta_bases,
    get_template_format,
    stream_template_bodies,
    template_rows,
    vendor_chrom,
)
from wgsextract_cli.core.utils import WGSExtractError

CATALOGUE = (
    Path(__file__).resolve().parents[2] / "assets/microarray/revisions/catalogue.json"
)
SKETCH_SIZE = 256
_FORMAT = "wgsextract-chip-revisions"
# Second-best scores within these margins make a closest match ambiguous.
_EXACT_MARGIN = 0.005
_HEADER_LIMIT = 200

_VENDOR_CUES = (
    ("23andMe", re.compile(r"23andMe", re.I)),
    ("AncestryDNA", re.compile(r"AncestryDNA", re.I)),
    ("MyHeritage", re.compile(r"MyHeritage", re.I)),
    ("Living DNA", re.compile(r"Living\s?DNA", re.I)),
    ("FamilyTreeDNA", re.compile(r"Family\s?Tree\s?DNA|FTDNA", re.I)),
    ("SelfDecode", re.compile(r"SelfDecode", re.I)),
)
_BUILD_CUES = (
    ("NCBI36", re.compile(r"\bbuild\s*36\b|\bNCBI\s*36\b|\bhg18\b", re.I)),
    ("GRCh37", re.compile(r"\bbuild\s*37\b|\bGRCh\s*37\b|\bhg19\b", re.I)),
    ("GRCh38", re.compile(r"\bbuild\s*38\b|\bGRCh\s*38\b|\bhg38\b", re.I)),
    (
        "CHM13",
        re.compile(
            r"\bT2T[-\s]*CHM13(?:v[\d.]+)?\b|\bCHM13(?:v[\d.]+)?\b|\bhs1\b", re.I
        ),
    ),
)
# Broader than the cues above, to notice a header that names several builds.
_BUILD_MENTION = re.compile(
    r"\b(?:(?:build|GRCh|NCBI)[\s:=_-]*(?P<number>3[678])|hg(?P<ucsc>18|19|38))\b"
    r"|(?P<t2t>\bCHM13|\bhs1\b)",
    re.I,
)
_URL = re.compile(r"\bhttps?://\S+", re.I)
_CHIP_CUES = (
    re.compile(r"array version:?\s*([A-Za-z0-9._-]+)", re.I),
    re.compile(r"##chip=\s*([A-Za-z0-9._-]+)", re.I),
)
_MONTHS = {
    name: number
    for number, name in enumerate(
        ("jan feb mar apr may jun jul aug sep oct nov dec").split(), 1
    )
}
_DATE_CUES = (
    (re.compile(r"\b(\d{4})-(\d{2})-\d{2}"), (1, 2)),
    (re.compile(r"\b(\d{1,2})/\d{1,2}/(\d{4})"), (2, 1)),
    (
        re.compile(r"\b([A-Z][a-z]{2})\w*\s+\d{1,2}\s+[\d:]+\s+(?:\w+\s+)?(\d{4})"),
        (2, 1),
    ),
)
_COLUMN_LABELS = {"rsid", "# rsid", "snp", "name", "snp name", "marker"}


def _hash64(marker: str) -> int:
    return int.from_bytes(
        hashlib.blake2b(marker.encode(), digest_size=8).digest(), "big"
    )


def bottom_k(markers: Iterable[str], k: int = SKETCH_SIZE) -> tuple[int, ...]:
    """The k smallest 64-bit hashes of the distinct marker IDs, ascending."""
    distinct = markers if isinstance(markers, (set, frozenset)) else set(markers)
    blake2b = hashlib.blake2b
    smallest = heapq.nsmallest(
        k, (blake2b(marker.encode(), digest_size=8).digest() for marker in distinct)
    )
    from_bytes = int.from_bytes
    return tuple(from_bytes(digest, "big") for digest in smallest)


def encode_sketch(sketch: Sequence[int]) -> str:
    return base64.b64encode(b"".join(v.to_bytes(8, "big") for v in sketch)).decode()


def decode_sketch(value: str) -> tuple[int, ...]:
    raw = base64.b64decode(value, validate=True)
    if len(raw) % 8:
        raise ValueError("Invalid sketch length")
    values = tuple(int.from_bytes(raw[i : i + 8], "big") for i in range(0, len(raw), 8))
    if list(values) != sorted(set(values)):
        raise ValueError("Sketch values must be distinct and ascending")
    return values


def estimate_jaccard(a: Sequence[int], b: Sequence[int]) -> float:
    """Bottom-k estimate of the Jaccard similarity of two ID sets."""
    k = min(len(a), len(b))
    if not k:
        return 0.0
    union = heapq.nsmallest(k, set(a) | set(b))
    shared = set(a) & set(b)
    return sum(value in shared for value in union) / k


def _multiset_sha256(values: list[str]) -> str:
    values.sort()
    values.append("")
    return hashlib.sha256("\n".join(values).encode()).hexdigest()


@dataclass(frozen=True)
class Fingerprint:
    markers: int
    ids_sha256: str
    sites_sha256: str
    sketch: tuple[int, ...]
    ids: frozenset[str] = field(repr=False, compare=False)


def fingerprint(rows: Iterable[tuple[str, str, str]]) -> Fingerprint:
    """Fingerprint (ID, chromosome, position) rows; row order is ignored."""
    rows = rows if isinstance(rows, list) else list(rows)
    if not rows:
        raise WGSExtractError("The microarray file contains no markers.")
    marker_list = [marker for marker, _, _ in rows]
    ids = frozenset(marker_list)
    chrom_map: dict[str, str] = {}
    sites = [
        f"{marker}\t"
        f"{chrom_map[chrom] if chrom in chrom_map else chrom_map.setdefault(chrom, vendor_chrom(chrom))}\t"
        f"{pos}"
        for marker, chrom, pos in rows
    ]
    return Fingerprint(
        len(rows),
        _multiset_sha256(marker_list),
        _multiset_sha256(sites),
        bottom_k(ids),
        ids,
    )


@dataclass(frozen=True)
class RawExport:
    vendor: str | None
    declared_chip: str | None
    declared_build: str | None
    export_month: str | None
    layout: str
    fingerprint: Fingerprint


def _header_month(text: str) -> str | None:
    for pattern, (year_group, month_group) in _DATE_CUES:
        match = pattern.search(text)
        if not match:
            continue
        year = int(match.group(year_group))
        month_text = match.group(month_group)
        month = (
            _MONTHS.get(month_text[:3].lower())
            if month_text.isalpha()
            else int(month_text)
        )
        if month and 1 <= month <= 12 and 2000 <= year <= 2100:
            return f"{year:04d}-{month:02d}"
    return None


def _first(cues: Sequence[tuple[str, re.Pattern[str]]], text: str) -> str | None:
    return next((name for name, pattern in cues if pattern.search(text)), None)


def raw_header_identity(text: str) -> tuple[str | None, str | None, str | None]:
    """Vendor, chip and build declared in the text, without matching data rows."""
    chip = next((m.group(1) for p in _CHIP_CUES if (m := p.search(text))), None)
    return _first(_VENDOR_CUES, text), chip, _first(_BUILD_CUES, text)


def decode_text(data: bytes) -> str:
    """Raw-data text: UTF-8 (optionally with BOM) or, as some re-saved files are, UTF-16."""
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16")
    return data.decode("utf-8-sig")


def read_raw_bytes(path: Path, *, limit: int | None = None) -> bytes:
    """A raw-data file's bytes; a ZIP must hold one data file."""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            files = [
                info
                for info in archive.infolist()
                if not info.is_dir() and "__MACOSX" not in info.filename
            ]
            members = [
                info for info in files if not Path(info.filename).name.startswith(".")
            ]
            if not members:
                # A kit made from a dot-named input (.sample.bam) holds
                # .sample_23andMe_V5.txt; macOS metadata stays skipped.
                members = [
                    info
                    for info in files
                    if not Path(info.filename).name.startswith("._")
                    and Path(info.filename).name != ".DS_Store"
                ]
            if len(members) != 1:
                raise WGSExtractError(
                    "A zipped microarray file must contain exactly one data file."
                )
            with archive.open(members[0]) as member:
                data = member.read(-1 if limit is None else limit + 1)
    else:
        with path.open("rb") as probe:
            compressed = probe.read(2) == b"\x1f\x8b"
        opener = gzip.open if compressed else open
        with opener(path, "rb") as stream:
            data = stream.read(-1 if limit is None else limit + 1)
    if limit is not None and len(data) > limit:
        raise WGSExtractError("Microarray file exceeds the quick inspection limit.")
    return data


def declared_raw_build(header: str) -> str | None:
    """Return only the assembly explicitly stated in the kit header."""
    return _first(_BUILD_CUES, header)


def header_builds(header: Sequence[str]) -> set[str]:
    """Every assembly the header names (hg18, hg19, hg38 or t2t), ignoring links."""
    return {
        "t2t"
        if match["t2t"]
        else f"hg{match['ucsc']}"
        if match["ucsc"]
        else {"36": "hg18", "37": "hg19", "38": "hg38"}[match["number"]]
        for match in _BUILD_MENTION.finditer(_URL.sub("", "\n".join(header)))
    }


def file_declared_build(path: Path) -> str | None:
    """The assembly a raw-data file's header states; None if absent or unreadable."""
    try:
        lines = decode_text(read_raw_bytes(path)).splitlines()
    except (
        OSError,
        EOFError,
        UnicodeDecodeError,
        zlib.error,
        zipfile.BadZipFile,
        WGSExtractError,
    ):
        return None
    return declared_raw_build("\n".join(line for line in lines if line[:1] == "#"))


def read_raw_export(path: str | Path) -> RawExport:
    """Parse a raw-data export (plain, gzip or single-file ZIP) without genotypes."""
    path = Path(path)
    try:
        text = decode_text(read_raw_bytes(path))
        return parse_raw_export(io.StringIO(text), path.name)
    except (
        OSError,
        EOFError,
        UnicodeDecodeError,
        csv.Error,
        zlib.error,
        zipfile.BadZipFile,
    ) as error:
        raise WGSExtractError(f"Cannot read microarray file {path}: {error}") from error


def parse_raw_export(stream: TextIO, name: str) -> RawExport:
    raw_text = stream.read()
    lines = raw_text.splitlines()
    header = [line.strip() for line in lines[:_HEADER_LIMIT] if line[:1] == "#"]
    has_quotes = '"' in raw_text
    if not has_quotes and raw_text.isascii():
        del raw_text
        delimiter = ""
        first_body_seen = False
        first_col_count = 0
        rows: list[tuple[str, str, str]] = []
        append_row = rows.append
        labels = _COLUMN_LABELS
        for line in lines:
            if not line or line[0] == "#":
                continue
            if (line[0] <= " " or line[-1] <= " ") and not line.strip():
                continue
            if not first_body_seen:
                delimiter = "\t" if "\t" in line else ","
                first_body_seen = True
                first_parts = line.split(delimiter)
                r0 = first_parts[0]
                if r0 and (r0[0] <= " " or r0[-1] <= " "):
                    r0 = r0.strip()
                if len(r0) <= 8 and r0.lower() in labels:
                    header.append(line)
                    continue
                first_col_count = len(first_parts)
                if first_col_count < 3 or not r0:
                    raise WGSExtractError(
                        f"{name}: marker row 1 is not ID, chromosome, position, ..."
                    )
                r1 = first_parts[1]
                if r1 and (r1[0] <= " " or r1[-1] <= " "):
                    r1 = r1.strip()
                r2 = first_parts[2]
                if r2 and (r2[0] <= " " or r2[-1] <= " "):
                    r2 = r2.strip()
                append_row((r0, r1, r2))
                continue
            parts = line.split(delimiter, 3)
            r0 = parts[0]
            if r0 and (r0[0] <= " " or r0[-1] <= " "):
                r0 = r0.strip()
            if (
                len(r0) <= 8
                and (r0[:2] != "rs" or len(r0) == 4)
                and r0.lower() in labels
            ):
                continue
            if not first_col_count:
                first_col_count = len(line.split(delimiter))
            if len(parts) < 3 or not r0:
                raise WGSExtractError(
                    f"{name}: marker row {len(rows) + 1} is not ID, chromosome, position, ..."
                )
            r1 = parts[1]
            if r1 and (r1[0] <= " " or r1[-1] <= " "):
                r1 = r1.strip()
            r2 = parts[2]
            if r2 and (r2[0] <= " " or r2[-1] <= " "):
                r2 = r2.strip()
            append_row((r0, r1, r2))
        del lines
        if not rows:
            raise WGSExtractError(f"{name} contains no markers.")
        text = "\n".join(header)
        vendor, chip, build = raw_header_identity(text)
        return RawExport(
            vendor=vendor,
            declared_chip=chip,
            declared_build=build,
            export_month=_header_month(text),
            layout=("tsv" if delimiter == "\t" else "csv") + str(first_col_count),
            fingerprint=fingerprint(rows),
        )
    is_ascii = raw_text.isascii()
    del raw_text
    body = [line for line in lines if line[:1] != "#" and line.strip()]
    del lines
    if not body:
        raise WGSExtractError(f"{name} contains no markers.")
    delimiter = "\t" if "\t" in body[0] else ","
    reader = (
        csv.reader(body, delimiter=delimiter)
        if has_quotes
        else (line.split(delimiter) for line in body)
    )
    rows_q: list[tuple[str, str, str]] = []
    append_q = rows_q.append
    labels = _COLUMN_LABELS
    first_seen = False
    first_cols = 0
    for row in reader:
        if not first_seen:
            first_seen = True
            if row:
                r0 = row[0]
                if not is_ascii or (r0 and (r0[0] <= " " or r0[-1] <= " ")):
                    r0 = r0.strip()
                if len(r0) <= 8 and r0.lower() in labels:
                    header.append(delimiter.join(row))
                    continue
        if row:
            r0 = row[0]
            if not is_ascii or (r0 and (r0[0] <= " " or r0[-1] <= " ")):
                r0 = r0.strip()
            if (
                len(r0) <= 8
                and (r0[:2] != "rs" or len(r0) == 4)
                and r0.lower() in labels
            ):
                continue
        else:
            r0 = ""
        if not first_cols:
            first_cols = len(row)
        if len(row) < 3 or not r0:
            raise WGSExtractError(
                f"{name}: marker row {len(rows_q) + 1} is not ID, chromosome, position, ..."
            )
        r1 = row[1]
        if not is_ascii or (r1 and (r1[0] <= " " or r1[-1] <= " ")):
            r1 = r1.strip()
        r2 = row[2]
        if not is_ascii or (r2 and (r2[0] <= " " or r2[-1] <= " ")):
            r2 = r2.strip()
        append_q((r0, r1, r2))
    del body
    if not rows_q:
        raise WGSExtractError(f"{name} contains no markers.")
    text = "\n".join(header)
    vendor, chip, build = raw_header_identity(text)
    return RawExport(
        vendor=vendor,
        declared_chip=chip,
        declared_build=build,
        export_month=_header_month(text),
        layout=("tsv" if delimiter == "\t" else "csv") + str(first_cols),
        fingerprint=fingerprint(rows_q),
    )


@dataclass(frozen=True)
class Revision:
    id: str
    vendor: str
    chip: str
    revision: str
    build: str
    markers: int
    ids_sha256: str
    sites_sha256: str
    sketch: tuple[int, ...]
    kind: str
    template: str | None
    template_relation: str | None
    template_added: int
    template_removed: int
    formats: str | None
    source: str
    exports: int
    period: str | None
    declares_vendor: bool
    # The vendor's minor variant of the chip by letter (h600.org), e.g. "v4b".
    variant: str | None = None

    @property
    def detectable(self) -> bool:
        return self.kind != "composite"


_KINDS = {"export", "reference-library", "merged", "composite"}
_RELATIONS = {"exact", "same-markers", "closest"}


def _revision(entry: dict[str, Any]) -> Revision:
    template = entry.get("template") or {}
    if not isinstance(template, dict):
        raise ValueError("template must be an object")
    revision = Revision(
        id=str(entry["id"]),
        vendor=str(entry["vendor"]),
        chip=str(entry["chip"]),
        revision=str(entry["revision"]),
        build=str(entry["build"]),
        markers=int(entry["markers"]),
        ids_sha256=str(entry["ids_sha256"]),
        sites_sha256=str(entry["sites_sha256"]),
        sketch=decode_sketch(str(entry["sketch"])),
        kind=str(entry["kind"]),
        template=template.get("name"),
        template_relation=template.get("relation"),
        template_added=int(template.get("added", 0)),
        template_removed=int(template.get("removed", 0)),
        formats=template.get("formats"),
        source=str(entry["source"]),
        exports=int(entry.get("exports", 0)),
        period=entry.get("period"),
        declares_vendor=bool(entry["declares_vendor"]),
        variant=entry.get("variant"),
    )
    if (
        revision.kind not in _KINDS
        or revision.build not in {"NCBI36", "GRCh37", "GRCh38"}
        or revision.markers <= 0
        or not re.fullmatch(r"[a-z0-9_]+", revision.id)
        or (revision.variant and not re.fullmatch(r"v[0-9]+[a-z]*", revision.variant))
        or any(
            re.fullmatch(r"[0-9a-f]{64}", value) is None
            for value in (revision.ids_sha256, revision.sites_sha256)
        )
        or (revision.template and revision.template_relation not in _RELATIONS)
        or (revision.template and get_template_format(revision.template) is None)
    ):
        raise ValueError(f"invalid revision {revision.id!r}")
    return revision


@functools.cache
def load_catalogue(path: Path = CATALOGUE) -> tuple[Revision, ...]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if data.get("format") != _FORMAT or data.get("version") != 1:
            raise ValueError("unsupported catalogue format")
        revisions = tuple(_revision(entry) for entry in data["revisions"])
        if len({r.id for r in revisions}) != len(revisions):
            raise ValueError("duplicate revision IDs")
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise WGSExtractError(
            f"Cannot read the packaged chip-revision catalogue: {error}"
        ) from error
    return revisions


@dataclass(frozen=True)
class Candidate:
    revision: Revision
    score: float
    exact_score: bool
    match: str


@dataclass(frozen=True)
class Detection:
    export: RawExport
    candidates: tuple[Candidate, ...]
    ambiguous: bool

    @property
    def best(self) -> Candidate | None:
        return self.candidates[0] if self.candidates else None

    @property
    def confidence(self) -> float:
        best = self.best
        if best is None:
            return 0.0
        if self.ambiguous:
            return round(best.score / 2, 4)
        return round(best.score, 4)


# A template body file's path, modification time (ns) and size.
_FileStamp = tuple[str, int, int]
_TemplateIdKey = tuple[str, tuple[_FileStamp, ...]]
_TEMPLATE_ID_CACHE: ContextVar[dict[_TemplateIdKey, frozenset[str]] | None] = (
    ContextVar("template_id_cache", default=None)
)

_MIB = 1024**2
# Measured on Linux x86-64 (Python 3.13) with sys.intern'd frozensets across
# the packaged templates: 119 B/row for 1 template (575k rows, no cross-template
# sharing yet), 78-87 B/row in a 2-file headerless merge (11 templates, 5.54M
# rows; +324 MB peak RSS, +429-483 MB resident), and 72 B/row across all 18
# packaged templates (9.82M rows, +706 MB resident). Using 80 B/row with a 2x
# safety factor plus 1 GiB headroom keeps 16 GB laptops and busy hosts clear of
# swapping.
TEMPLATE_CACHE_BYTES_PER_ROW = 80
TEMPLATE_CACHE_SAFETY_FACTOR = 2
TEMPLATE_CACHE_HEADROOM_BYTES = 1024**3  # 1 GiB


def template_cache_required_bytes(row_count: int) -> int:
    """Available memory required to enable the template ID cache for ``row_count`` rows."""
    estimated = max(0, row_count) * TEMPLATE_CACHE_BYTES_PER_ROW
    return TEMPLATE_CACHE_SAFETY_FACTOR * estimated + TEMPLATE_CACHE_HEADROOM_BYTES


def selected_template_rows(
    template_roots: Sequence[str] | None,
    *,
    catalogue: Sequence[Revision] | None = None,
) -> int:
    """Total marker rows across cacheable templates installed in ``template_roots``.

    When ``template_roots`` is None, sums every cacheable template in the
    catalogue as a conservative upper bound.
    """
    rows_by_template: dict[str, int] = {}
    for revision in catalogue or load_catalogue():
        if (
            not revision.detectable
            or not revision.template
            or revision.template_relation not in {"exact", "same-markers"}
        ):
            continue
        name = revision.template
        if revision.markers > rows_by_template.get(name, 0):
            rows_by_template[name] = revision.markers
    if template_roots is None:
        return sum(rows_by_template.values())
    roots = list(template_roots)
    if not roots:
        return 0
    total = 0
    for name, markers in rows_by_template.items():
        info = get_template_format(name)
        if info is None:
            continue
        try:
            _resolve_templates_for_format(roots, name, info)
        except WGSExtractError:
            continue
        total += markers
    return total


def _configured_memory_cap_bytes() -> int | None:
    """Configured ``memory_limit`` in bytes, or None when unset or ``auto``."""
    from wgsextract_cli.core.alignment.samtools_commands import parse_memory
    from wgsextract_cli.core.config import settings

    raw = settings.get("memory_limit")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() == "auto":
        return None
    try:
        amount, unit = parse_memory(text)
    except ValueError:
        logging.debug(
            "Microarray template cache: ignoring unparseable memory_limit=%r", raw
        )
        return None
    if amount <= 0:
        return None
    return int(amount * (1024**3 if unit == "G" else 1024**2))


def _should_enable_template_cache(row_count: int) -> bool:
    """Decide whether to cache parsed template IDs or stream them."""
    from wgsextract_cli.core.alignment import memory as alignment_memory

    estimated = max(0, row_count) * TEMPLATE_CACHE_BYTES_PER_ROW
    required = template_cache_required_bytes(row_count)
    try:
        available = max(0, int(alignment_memory.available_memory()))
    except (OSError, psutil.Error) as error:
        logging.debug(
            "Microarray template cache: disabled (unable to query available memory: %s)",
            error,
        )
        return False
    cap = _configured_memory_cap_bytes()
    budget = min(available, cap) if cap is not None else available
    enabled = budget >= required
    cap_note = f", config memory_limit={cap / _MIB:.1f} MiB" if cap is not None else ""
    logging.debug(
        "Microarray template cache: %s (rows=%d, estimated=%.1f MiB, "
        "required=%.1f MiB, available=%.1f MiB%s)",
        "enabled" if enabled else "disabled (streaming)",
        row_count,
        estimated / _MIB,
        required / _MIB,
        available / _MIB,
        cap_note,
    )
    return enabled


@contextlib.contextmanager
def template_id_cache(
    template_roots: Sequence[str] | None = None,
    *,
    catalogue: Sequence[Revision] | None = None,
) -> Iterator[bool]:
    """Parse each template body at most once while detecting several files,
    when available memory comfortably exceeds the estimated cache size.

    Entries are keyed by every body and delta base's path, mtime and size, so
    a changed template is parsed again. The IDs are interned, as templates
    share most markers. Single-file detection stays uncached: holding every
    installed template costs several hundred MB. Each thread has its own
    scope, so concurrent detections never share entries. Yields True when
    caching is active and False when streaming."""
    if _TEMPLATE_ID_CACHE.get() is not None:
        yield True
        return
    rows = selected_template_rows(template_roots, catalogue=catalogue)
    if rows == 0:
        logging.debug(
            "Microarray template cache: disabled (no cacheable templates in roots)"
        )
        yield False
        return
    if not _should_enable_template_cache(rows):
        with stream_template_bodies(True):
            yield False
        return
    token = _TEMPLATE_ID_CACHE.set({})
    try:
        with stream_template_bodies(False):
            yield True
    finally:
        _TEMPLATE_ID_CACHE.reset(token)


def _template_id_key(format_name: str, bodies: Sequence[str]) -> _TemplateIdKey | None:
    files = [*bodies, *(str(base) for body in bodies for base in delta_bases(body))]
    try:
        stats = [(path, Path(path).stat()) for path in files]
    except OSError:
        return None
    return format_name, tuple((path, s.st_mtime_ns, s.st_size) for path, s in stats)


def template_ids(format_name: str, roots: Sequence[str]) -> frozenset[str] | None:
    """A template's marker IDs, or None when it is not installed."""
    info = get_template_format(format_name)
    if info is None:
        return None
    try:
        _, bodies = _resolve_templates_for_format(list(roots), format_name, info)
    except WGSExtractError:
        return None
    markers = (
        marker for body in bodies for marker, _, _ in template_rows(format_name, body)
    )
    cache = _TEMPLATE_ID_CACHE.get()
    key = _template_id_key(format_name, bodies) if cache is not None else None
    if cache is None or key is None:
        return frozenset(markers)
    if (ids := cache.get(key)) is None:
        ids = cache[key] = frozenset(map(sys.intern, markers))
    return ids


def _margin(candidate: Candidate) -> float:
    if candidate.exact_score:
        return _EXACT_MARGIN
    # Two standard errors of the bottom-k estimate.
    p = candidate.score
    return max(_EXACT_MARGIN, 2 * math.sqrt(max(p * (1 - p), 0.01) / SKETCH_SIZE))


def _rank(
    candidate: Candidate, marker_count: int
) -> tuple[float, bool, bool, int, str]:
    return (
        -candidate.score,
        not candidate.exact_score,
        candidate.match != "exact",
        abs(candidate.revision.markers - marker_count),
        candidate.revision.id,
    )


def detect(
    export: RawExport,
    catalogue: Sequence[Revision] | None = None,
    template_roots: Sequence[str] = (),
    *,
    limit: int = 3,
) -> Detection:
    """Rank catalogue revisions by marker-set similarity to an export.

    An identical marker multiset scores 1. Otherwise the score is the Jaccard
    similarity of the marker-ID sets: exact when the revision's template is
    installed and identical to it, otherwise a bottom-k estimate.
    """
    revisions = [r for r in catalogue or load_catalogue() if r.detectable]
    # A header naming the vendor selects its revisions; a file without one
    # cannot come from a vendor whose exports always name themselves.
    revisions = [
        r
        for r in revisions
        if (r.vendor == export.vendor if export.vendor else not r.declares_vendor)
    ] or revisions
    fp = export.fingerprint
    scored: list[Candidate] = []
    for revision in revisions:
        if revision.ids_sha256 == fp.ids_sha256:
            match = "exact" if revision.sites_sha256 == fp.sites_sha256 else "markers"
            scored.append(Candidate(revision, 1.0, True, match))
        else:
            # A multiset hash mismatch does not establish unequal ID sets.
            # Only a complete sketch gives the revision's distinct count.
            estimate = estimate_jaccard(fp.sketch, revision.sketch)
            # Row count is an upper bound on the revision's distinct IDs.
            if fp.ids:
                estimate = min(estimate, revision.markers / len(fp.ids))
            if len(revision.sketch) < SKETCH_SIZE:
                small, large = sorted((len(fp.ids), len(revision.sketch)))
                if large:
                    bound = small / large
                    if small == large and fp.sketch != revision.sketch:
                        bound = (large - 1) / (large + 1)
                    estimate = min(estimate, bound)
            scored.append(Candidate(revision, estimate, False, "closest"))
    scored.sort(key=lambda candidate: _rank(candidate, fp.markers))
    if scored and not scored[0].exact_score and template_roots:
        refined: list[Candidate] = []
        cutoff = scored[0].score - 2 * _margin(scored[0])
        for candidate in scored:
            revision = candidate.revision
            ids = (
                template_ids(revision.template, template_roots)
                if candidate.score >= cutoff
                and revision.template
                and revision.template_relation in {"exact", "same-markers"}
                else None
            )
            if ids is None:
                refined.append(candidate)
                continue
            score = len(fp.ids & ids) / len(fp.ids | ids)
            refined.append(Candidate(revision, score, True, "closest"))
        scored = sorted(refined, key=lambda candidate: _rank(candidate, fp.markers))
    # An identical marker list is decisive, whatever its coordinates, unless
    # another revision has that list on other coordinates too.
    ambiguous = len(scored) > 1 and (
        scored[0].match == scored[1].match == "markers"
        if scored[0].match in {"exact", "markers"}
        else scored[0].score - scored[1].score
        < max(_margin(scored[0]), _margin(scored[1]))
    )
    return Detection(export, tuple(scored[:limit]), ambiguous)
