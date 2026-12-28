"""One grammar for literal regions; intervals are zero-based and half-open."""

from __future__ import annotations

import gzip
import hashlib
import io
import os
import re
import stat
from collections.abc import Iterable, Mapping
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from _typeshed import WriteableBuffer

    from wgsextract_cli.core.paths import PathInput

Intervals = dict[str, list[tuple[int, int]]]
READS_EXTRACT_PRESETS = ("mt", "y", "ymt", "unmapped")

_REGION_NUMBER = r"(?:[0-9]{1,3}(?:,[0-9]{3})+|[0-9]+)"
_REGION_SPAN = rf"(?:{_REGION_NUMBER}(?:-{_REGION_NUMBER}?)?|-{_REGION_NUMBER})"
_BRACED_CONTIG = r"\{[^{}\s]+\}"
_REGION_COORDINATES = re.compile(
    rf"(?P<chrom>{_BRACED_CONTIG}|[^,{{}}\s]+):(?P<span>{_REGION_SPAN})"
)
_WHOLE_BRACED_CONTIG = re.compile(_BRACED_CONTIG)
_COMMA_REGION_FIELD = re.compile(
    rf"\s*(?:{_BRACED_CONTIG}(?::{_REGION_SPAN})?|[^,{{}}\s]+:{_REGION_SPAN})\s*(?=,|$)|[^,]+"
)
_COMMA = re.compile(r"\s*,\s*")


def comma_region_items(region: str, *, strict: bool = False) -> list[str]:
    """Split comma-separated literals without splitting grouped coordinates."""
    items: list[str] = []
    end = 0
    for match in _COMMA_REGION_FIELD.finditer(region):
        gap = region[end : match.start()]
        if strict and ((items and not _COMMA.fullmatch(gap)) or (not items and gap)):
            raise ValueError("Empty interval in comma-separated selection.")
        part = match[0].strip()
        if part:
            items.append(part)
        elif strict:
            raise ValueError("Empty interval in comma-separated selection.")
        end = match.end()
    if strict and (not items or region[end:].strip()):
        raise ValueError("Empty interval in comma-separated selection.")
    return items


class InvalidRegionBounds(ValueError):
    """A literal has a zero start or reversed endpoints."""


def region_coordinates(selection: str) -> tuple[str, int, int | None]:
    """Parse a literal into its contig and 1-based inclusive coordinates."""
    selection = selection.strip()
    match = _REGION_COORDINATES.fullmatch(selection)
    if match is None:
        if _WHOLE_BRACED_CONTIG.fullmatch(selection):
            chrom = selection[1:-1]
        else:
            if not selection or re.search(r"[:,{}\s]", selection):
                raise ValueError(f"Invalid interval: {selection}")
            chrom = selection
        if chrom.startswith("-"):
            raise ValueError(f"Invalid interval: {selection}")
        return chrom, 1, None
    chrom, span = match.groups()
    if chrom.startswith("{"):
        chrom = chrom[1:-1]
    first, dash, last = span.replace(",", "").partition("-")
    start = int(first) if first else 1
    end = int(last) if last else (None if dash else start)
    if chrom.startswith("-"):
        raise ValueError(f"Invalid interval: {selection}")
    if start < 1 or (end is not None and end < start):
        raise InvalidRegionBounds(f"Invalid region interval: {selection}")
    return chrom, start, end


def literal_region(
    selection: str, lengths: Mapping[str, int], *, clip: bool = False
) -> tuple[str, int, int]:
    """Resolve a literal against a sequence dictionary, including chromosome aliases."""
    chrom, start, end = resolved_region(selection, lengths, clip=clip)
    if end is None:
        raise ValueError(f"No contig length for interval {selection!r}.")
    return chrom, start - 1, end


class UnknownRegionContig(ValueError):
    """A literal refers to a contig absent from the sequence dictionary."""


def resolved_region(
    selection: str,
    lengths: Mapping[str, int | None],
    *,
    clip: bool = False,
    close_end: bool = True,
) -> tuple[str, int, int | None]:
    """Validate 1-based coordinates and resolve aliases, optionally keeping open ends."""
    selection = selection.strip()
    if selection.startswith("-"):
        raise ValueError(f"Invalid interval: {selection}")
    match = _REGION_COORDINATES.fullmatch(selection)
    if match and any(
        _resolve_contig(fragment, lengths) is not None
        for fragment in match["span"].split(",")[1:]
    ):
        raise ValueError(f"Ambiguous interval {selection!r}; use a BED file.")
    if selection in lengths:
        if match and _resolve_contig(match["chrom"].strip("{}"), lengths) is not None:
            raise ValueError(f"Ambiguous interval {selection!r}; use a BED file.")
        name, start, end = selection, 1, None
    else:
        name, start, end = region_coordinates(selection)
    chrom = _resolve_contig(name, lengths)
    if chrom is None:
        raise UnknownRegionContig(
            f"Contig {name!r} is not in the reference ({selection!r})."
        )
    length = lengths[chrom]
    if length is not None:
        if end is not None and clip:
            end = min(end, length)
        if not 1 <= start <= (end if end is not None else length) <= length:
            raise ValueError(
                f"Interval {selection!r} is out of bounds (length {length:,} bp)."
            )
        if end is None and close_end:
            end = length
    return chrom, start, end


def _resolve_contig(name: str, lengths: Mapping[str, int | None]) -> str | None:
    from wgsextract_cli.core.chromosomes import (
        accession_chromosome,
        chromosome_accessions,
        chromosome_aliases,
        of_another_assembly,
    )

    if name in lengths:
        return name
    aliases = [
        alias
        for alias in chromosome_aliases(name)
        if alias in lengths and not of_another_assembly(name, alias, lengths)
    ]
    if not aliases and not accession_chromosome(name):
        aliases = [a for a in chromosome_accessions(name) if a in lengths]
    if len(aliases) > 1:
        raise ValueError(f"Ambiguous contig alias {name!r}: {', '.join(aliases)}.")
    return aliases[0] if aliases else None


def format_region(
    chrom: str, start: int, end: int | None, *, brace_contigs: bool = False
) -> str:
    """Spell a 1-based closed interval explicitly for external tools."""
    if brace_contigs and (":" in chrom or "," in chrom):
        chrom = f"{{{chrom}}}"
    if end is None and start == 1:
        return chrom
    return f"{chrom}:{start}-{'' if end is None else end}"


def normalized_region(
    item: str,
    lengths: Mapping[str, int | None] | None = None,
    *,
    brace_contigs: bool = False,
) -> str:
    """A literal in a tool-safe spelling, without numeric grouping."""
    if lengths is None:
        return format_region(*region_coordinates(item), brace_contigs=brace_contigs)
    chrom, start, end = resolved_region(item, lengths)
    if item.strip() == chrom or (":" not in item and start == 1):
        end = None
    return format_region(chrom, start, end, brace_contigs=brace_contigs)


def normalized_regions(
    region: str,
    lengths: Mapping[str, int | None] | None = None,
    *,
    brace_contigs: bool = False,
) -> list[str]:
    """Normalize comma-separated literals for a consumer that does not read them."""
    items = comma_region_items(region)
    if region and not items:
        raise ValueError("Selection covers no reference bases.")
    return [
        normalized_region(item, lengths, brace_contigs=brace_contigs) for item in items
    ]


def bcftools_region_args(
    region: str | None,
    *,
    vcf: PathInput | None = None,
    lengths: Mapping[str, int | None] | None = None,
    option: str = "-r",
) -> list[str]:
    """Translate a CLI region list to bcftools' explicit, ungrouped syntax."""
    if not region:
        return []
    from wgsextract_cli.core.alignment.metadata import get_bam_header
    from wgsextract_cli.core.ref_library.models import sequence_lengths
    from wgsextract_cli.core.utils import UsageError
    from wgsextract_cli.core.variant_files import (
        vcf_header_chromosomes,
        vcf_index_chromosomes,
    )

    if vcf is not None:
        header = get_bam_header(vcf)
        declared = sequence_lengths(header)
        lengths = {
            name: declared.get(name)
            for name in [*vcf_header_chromosomes(header), *vcf_index_chromosomes(vcf)]
        }
    try:
        return [
            option,
            ",".join(normalized_regions(region, lengths or None, brace_contigs=True)),
        ]
    except ValueError as exc:
        raise UsageError(f"--region: {exc}") from exc


def bed_intervals(path: str) -> list[tuple[str, int, int]]:
    """Read zero-based, half-open intervals from BED, BED.gz or BEDPE."""
    lower = path.lower()
    opener = gzip.open if lower.endswith(".gz") else open
    with opener(path, "rt", encoding="utf-8") as source:
        return _parse_bed(source, bedpe=lower.endswith((".bedpe", ".bedpe.gz")))


class _HashedReader(io.RawIOBase):
    def __init__(self, source: io.FileIO) -> None:
        self.source = source
        self.digest = hashlib.sha256()

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: WriteableBuffer, /) -> int:
        size = self.source.readinto(buffer) or 0
        if size:
            self.digest.update(memoryview(buffer).cast("B")[:size])
        return size


def bed_intervals_and_sha256(path: Path) -> tuple[list[tuple[str, int, int]], str]:
    """Parse BED and hash its original bytes through the same file descriptor."""
    lower = path.name.lower()
    with io.FileIO(path, "r") as raw:
        before = os.fstat(raw.fileno())
        reader = _HashedReader(raw)
        with io.BufferedReader(reader) as buffered:
            binary = (
                gzip.GzipFile(fileobj=buffered) if lower.endswith(".gz") else buffered
            )
            with io.TextIOWrapper(binary, encoding="utf-8") as source:
                rows = _parse_bed(source, bedpe=lower.endswith((".bedpe", ".bedpe.gz")))
        after = os.fstat(raw.fileno())
        if stat.S_ISREG(before.st_mode) and (
            before.st_size,
            before.st_mtime_ns,
            before.st_ctime_ns,
        ) != (
            after.st_size,
            after.st_mtime_ns,
            after.st_ctime_ns,
        ):
            raise ValueError(f"{path} changed while it was being read.")
    return rows, reader.digest.hexdigest()


def _parse_bed(source: Iterable[str], *, bedpe: bool) -> list[tuple[str, int, int]]:
    rows = []
    for line in source:
        fields = line.split()
        if not fields or fields[0].startswith("#") or fields[0] in {"track", "browser"}:
            continue
        try:
            if bedpe:
                if fields[0] != fields[3]:
                    continue
                chrom, start, end = fields[0], int(fields[1]), int(fields[5])
            else:
                chrom, start, end = fields[0], int(fields[1]), int(fields[2])
        except (IndexError, ValueError) as error:
            raise ValueError(f"Invalid interval: {line.strip()}") from error
        if start < 0 or end < start:
            raise ValueError(f"Invalid interval: {line.strip()}")
        rows.append((chrom, start, end))
    return rows


def is_bed_selection(region: str) -> bool:
    return region.lower().endswith(
        (".bed", ".bed.gz", ".bedpe", ".bedpe.gz")
    ) or is_region_file(region)


def alignment_intervals(
    region: str, reference: dict[str, int], alignment: dict[str, int]
) -> Intervals:
    """Strict selection for callers: no unknown contigs or clipped intervals.

    Text ranges are 1-based inclusive; BED uses 0-based half-open coordinates.
    """
    intervals: Intervals = {}
    if region.lower().endswith((".bedpe", ".bedpe.gz")):
        raise ValueError("BEDPE is not supported; provide a BED file.")
    if is_bed_selection(region):
        rows = bed_intervals(region)
    else:
        rows = [
            literal_region(part, reference)
            for part in comma_region_items(region, strict=True)
        ]
    for chrom, start, end in rows:
        _check_contig(chrom, reference, alignment)
        if start >= end or end > min(reference[chrom], alignment[chrom]):
            raise ValueError(
                f"Interval {chrom}:{start + 1}-{end} is empty or out of bounds."
            )
        intervals.setdefault(chrom, []).append((start, end))
    if not intervals:
        raise ValueError("Selection covers no reference bases.")
    return {chrom: merge_ranges(ranges) for chrom, ranges in intervals.items()}


def _check_contig(
    chrom: str, reference: dict[str, int], alignment: dict[str, int]
) -> None:
    if chrom not in reference:
        raise ValueError(f"Contig {chrom!r} is not in the reference.")
    if chrom not in alignment:
        raise ValueError(f"Contig {chrom!r} is not in the alignment header.")


def write_bed_intervals(path: Path, intervals: Intervals) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as destination:
        for chrom, ranges in intervals.items():
            for start, end in ranges:
                destination.write(f"{chrom}\t{start}\t{end}\n")


def is_region_file(region: str | None) -> bool:
    """Whether a ``--region`` value names a file (a BED) rather than regions.

    A long region list is no path: ``Path.is_file`` raises ENAMETOOLONG on it."""
    if not region:
        return False
    try:
        return Path(region).is_file()
    except OSError:
        return False


_MAX_REGION_LABEL = 100  # characters of a --region list kept in a file name


def region_output_suffix(region: str) -> str:
    """The file-name suffix ``reads extract`` gives a ``--region``: a BED's
    name, else the regions with ``:`` and ``,`` replaced; a list too long for a
    file name becomes ``<N>regions-<sha256 prefix>`` (#977)."""
    if is_region_file(region):
        return Path(region).name.replace(":", "_").replace(",", "_")
    suffix = region.replace(":", "_").replace(",", "_")
    if len(suffix) <= _MAX_REGION_LABEL:
        return suffix
    digest = hashlib.sha256(region.encode()).hexdigest()[:16]
    return f"{len(region_items(region, commas=True))}regions-{digest}"


def region_items(region: str, *, commas: bool, files: bool = True) -> list[str]:
    """The regions and BED files in a ``--region`` list: GATK and Parabricks
    separate them with commas, DeepVariant on the CPU with whitespace."""
    if files and is_region_file(region):
        return [region]
    if commas:
        return comma_region_items(region)
    return region.split()


def merge_ranges(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    """Union overlapping or touching half-open ranges on one contig."""
    union: list[tuple[int, int]] = []
    for start, end in sorted(ranges):
        if union and start <= union[-1][1]:
            union[-1] = (union[-1][0], max(union[-1][1], end))
        else:
            union.append((start, end))
    return union


def selected_intervals(
    region: str, lengths: dict[str, int], *, commas: bool = False, files: bool = True
) -> Intervals:
    """Union of whitespace- (or, with ``commas``, comma-) separated literals
    and BED/BED.gz/BEDPE files.

    Literal regions are validated against the contig lengths. BED rows on
    absent contigs are dropped and BED intervals are clipped to the contig.
    With ``files=False``, only literal regions are recognized.
    """
    rows = chain.from_iterable(
        bed_intervals(item)
        if files and is_bed_selection(item)
        else [literal_region(item, lengths)]
        for item in region_items(region, commas=commas, files=files)
    )
    intervals = bounded_intervals(rows, lengths)
    if not intervals:
        raise ValueError("Selection covers no reference bases.")
    return intervals


def bounded_intervals(
    rows: Iterable[tuple[str, int, int]], lengths: dict[str, int]
) -> Intervals:
    """Clip rows to known contigs and merge their nonempty half-open intervals."""
    intervals: Intervals = {}
    for chrom, start, end in rows:
        if chrom in lengths and start < (end := min(end, lengths[chrom])):
            intervals.setdefault(chrom, []).append((start, end))
    return merge_intervals(intervals)


def merge_intervals(intervals: Intervals) -> Intervals:
    """Union each contig's intervals, in ascending coordinate order."""
    return {chrom: merge_ranges(ranges) for chrom, ranges in intervals.items()}
