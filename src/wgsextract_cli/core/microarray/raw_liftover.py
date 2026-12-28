"""Lift a consumer microarray RAW file to another reference build.

Every line keeps the vendor's layout: its delimiter, quoting, chromosome names,
column header and line endings. A data line changes only its position and,
where the chain inverts the region between the builds, its genotype, which is
complemented (A<->T, C<->G) so it stays on the plus strand. A marker is kept
only when every chain places it exactly once on the same primary chromosome
and no other marker lands on the same position; every other marker is dropped
and counted by reason. Header comment lines naming the source build are
rewritten to name the target, and a provenance line is added after them.
"""

from __future__ import annotations

import csv
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import NamedTuple

from pyliftover import LiftOver

from wgsextract_cli.core.chromosomes import chromosome_name
from wgsextract_cli.core.microarray.coordinates import Placement
from wgsextract_cli.core.microarray.raw_liftover_chains import (
    BUILD_NAMES,
    LiftStep,
)
from wgsextract_cli.core.microarray.raw_parse import (
    StrandQuirkMap,
    infer_delimiter,
    is_valid_genotype,
    normalize_chrom,
    normalize_strand_for_ref,
)
from wgsextract_cli.core.microarray.revisions import (
    _COLUMN_LABELS,
    decode_text,
    read_raw_bytes,
)
from wgsextract_cli.core.utils import WGSExtractError

_COMPLEMENT = str.maketrans("ACGTacgt", "TGCAtgca")
# GRCh37, GRCh38 and the vendors' MT are all the rCRS; UCSC's hg19 chrM is not.
_RCRS_BUILDS = frozenset({"hg19", "hg38"})
_RCRS_LENGTH = 16569
DROP_REASONS = ("unmapped", "other_contig", "ambiguous", "collision", "mitochondrial")

# How headers name each build, by the style of the name.
_HEADER_NAMES = {
    "build": {
        "hg18": "build 36",
        "hg19": "build 37",
        "hg38": "build 38",
        "t2t": "T2T-CHM13v2.0",
    },
    "grc": {"hg18": "NCBI36", "hg19": "GRCh37", "hg38": "GRCh38", "t2t": "CHM13v2.0"},
    "ucsc": {"hg18": "hg18", "hg19": "hg19", "hg38": "hg38", "t2t": "hs1"},
}
_HEADER_PATTERNS = {
    "build": {
        "hg18": r"\bbuild\s*36\b",
        "hg19": r"\bbuild\s*37\b",
        "hg38": r"\bbuild\s*38\b",
        "t2t": r"\bT2T[-\s]*CHM13(?:v[\d.]+)?\b",
    },
    "grc": {
        "hg18": r"\bNCBI\s*36\b",
        "hg19": r"\bGRCh\s*37\b",
        "hg38": r"\bGRCh\s*38\b",
        "t2t": r"(?<![-\w])CHM13(?:v[\d.]+)?\b",
    },
    "ucsc": {
        "hg18": r"\bhg18\b",
        "hg19": r"\bhg19\b",
        "hg38": r"\bhg38\b",
        "t2t": r"\bhs1\b",
    },
}


@dataclass
class LiftoverTally:
    """Markers by outcome; ``inverted`` counts kept markers in regions the chains
    invert, ``strand_corrected`` kept calls of known reverse-strand markers put
    on the plus strand."""

    total: int = 0
    lifted: int = 0
    inverted: int = 0
    strand_corrected: int = 0
    skipped_lines: int = 0
    dropped: Counter[str] = field(default_factory=Counter)
    header_lines_updated: int = 0

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    def to_dict(self) -> dict[str, object]:
        return {
            "total_markers": self.total,
            "lifted_markers": self.lifted,
            "dropped_markers": self.dropped_total,
            "dropped_by_reason": {r: self.dropped.get(r, 0) for r in DROP_REASONS},
            "complemented_markers": self.inverted,
            "strand_corrected_markers": self.strand_corrected,
            "skipped_lines": self.skipped_lines,
            "header_lines_updated": self.header_lines_updated,
        }


class _Lifted(NamedTuple):
    """Where a marker lands: ``position`` and ``inverted`` when it is kept, else
    the ``reason`` it is dropped. ``claims`` are the target-build positions on
    its chromosome that an ambiguous marker might be at; no other marker may
    take one of them."""

    position: int = 0
    inverted: bool = False
    reason: str | None = None
    claims: frozenset[int] = frozenset()


class ChainLifter:
    """Lifts (UCSC chromosome, 1-based position) along a route of chains.

    Every chain must keep the marker on its own chromosome; a marker the chain
    places more than once is dropped, and every place it might be is followed
    through the remaining chains so no other marker is kept there."""

    def __init__(self, steps: Sequence[LiftStep]) -> None:
        self._steps = [
            (step.source, step.target, LiftOver(str(step.path))) for step in steps
        ]

    def lift(self, chrom: str, pos: int) -> _Lifted:
        places, reason, ambiguous = self._follow(0, chrom, chrom, pos, False)
        if ambiguous or len(places) > 1:
            return _Lifted(
                reason="ambiguous", claims=frozenset(p for p, _inv in places)
            )
        if not places:
            return _Lifted(reason=reason or "unmapped")
        position, inverted = places[0]
        return _Lifted(position, inverted)

    def _follow(
        self, index: int, chrom: str, here: str, pos: int, inverted: bool
    ) -> tuple[list[tuple[int, bool]], str | None, bool]:
        """(the places on chrom at the end of the route, why there are none,
        whether some chain placed it more than once)."""
        if index == len(self._steps):
            return [(pos, inverted)], None, False
        source, target, lifter = self._steps[index]
        if here == "chrM":
            if {source, target} <= _RCRS_BUILDS:
                if not 1 <= pos <= _RCRS_LENGTH:
                    return [], "unmapped", False
                return self._follow(index + 1, chrom, here, pos, inverted)
            if "t2t" in (source, target):
                # CHM13's chrM is not the rCRS and its chains don't map it.
                return [], "mitochondrial", False
        try:
            hits = lifter.convert_coordinate(here, pos - 1)
        except (ValueError, TypeError):
            hits = None
        placements = {Placement(*hit[:3]) for hit in hits or ()}
        if not placements:
            return [], "unmapped", False
        places: list[tuple[int, bool]] = []
        reason: str | None = None
        ambiguous = len(placements) > 1
        for placement in placements:
            if placement.chrom != chrom:
                reason = reason or "other_contig"
                continue
            found, why, again = self._follow(
                index + 1,
                chrom,
                placement.chrom,
                placement.position + 1,
                inverted ^ (placement.strand == "-"),
            )
            places.extend(found)
            reason = reason or why
            ambiguous = ambiguous or again
        return places, reason, ambiguous


_Lifter = ChainLifter


def _ucsc_chrom(norm_chrom: str) -> str:
    return chromosome_name(norm_chrom, prefixed=True)


def _split(line: str, delimiter: str) -> tuple[list[str], int]:
    if '"' not in line:
        return line.split(delimiter), 0
    fields = next(csv.reader([line], delimiter=delimiter))
    # csv.reader drops the original quoting. Track one bit per column,
    # accounting for the two wrappers and doubled quotes in the input.
    offset = quoted = 0
    for index, value in enumerate(fields):
        if line.startswith('"', offset):
            quoted |= 1 << index
            offset += 2 + value.count('"')
        offset += len(value) + 1
    return fields, quoted


def _join(fields: Sequence[str], delimiter: str, quoted: int) -> str:
    if not quoted:
        return delimiter.join(fields)
    return delimiter.join(
        '"' + value.replace('"', '""') + '"' if quoted & (1 << index) else value
        for index, value in enumerate(fields)
    )


def retarget_header_line(line: str, target: str) -> str:
    """line with every other build's names replaced by the target's, so a
    header never declares a build the markers are no longer on."""
    for style, patterns in _HEADER_PATTERNS.items():
        replacement = _HEADER_NAMES[style][target]

        def substitute(match: re.Match[str], replacement: str = replacement) -> str:
            text = match.group(0)
            if text[:1].isupper() and replacement[:1].islower():
                return replacement[:1].upper() + replacement[1:]
            return replacement

        for build, pattern in patterns.items():
            if build != target:
                line = re.sub(pattern, substitute, line, flags=re.I)
    return line


@dataclass(frozen=True)
class _Marker:
    index: int
    block: int
    norm_chrom: str
    source_pos: int
    fields: list[str]
    quoted: int
    target_pos: int = 0
    inverted: bool = False


def _is_marker(fields: Sequence[str]) -> bool:
    if len(fields) < 4:
        return False
    rsid, chrom, pos = (f.strip() for f in fields[:3])
    if not rsid or not chrom or not pos.isdigit():
        return False
    genotype = (
        f"{fields[3].strip()}{fields[4].strip()}"
        if len(fields) >= 5
        else fields[3].strip()
    )
    return is_valid_genotype(genotype)


def lift_raw_file(
    source_path: Path,
    output_path: Path,
    steps: Sequence[LiftStep],
    *,
    target: str,
    provenance: str,
    strand_quirks: StrandQuirkMap | None = None,
) -> LiftoverTally:
    """Write source_path lifted along steps to output_path; return the tally.

    ``strand_quirks`` (from ``raw_parse``) names markers the detected chip
    reported on the reverse strand. Their calls are put on the plus strand, as
    ``microarray merge`` and ``microarray compare`` normalize them, before the
    chains' own inversion is applied."""
    try:
        text = decode_text(read_raw_bytes(source_path))
    except (OSError, EOFError, UnicodeDecodeError) as error:
        raise WGSExtractError(
            f"Cannot read microarray file {source_path}: {error}"
        ) from error
    newline = "\r\n" if "\r\n" in text[:65536] else "\n"
    lines = text.splitlines()
    del text
    body = [line for line in lines if line[:1] != "#" and line.strip()]
    if not body:
        raise WGSExtractError(f"{source_path.name} contains no markers.")
    delimiter = infer_delimiter(body)

    tally = LiftoverTally()
    head: list[str] = []
    column_lines: list[str] = []
    markers: list[_Marker] = []
    blocks: dict[str, int] = {}
    for line in lines:
        if line[:1] == "#":
            if markers:
                tally.skipped_lines += 1  # stray comments among markers
                continue
            updated = retarget_header_line(line, target)
            tally.header_lines_updated += updated != line
            head.append(updated)
            continue
        if not line.strip():
            continue
        fields, quoted = _split(line, delimiter)
        if fields and fields[0].strip().lower() in _COLUMN_LABELS:
            column_lines.append(line)
            continue
        if not _is_marker(fields):
            tally.skipped_lines += 1
            continue
        norm = normalize_chrom(fields[1])
        block = blocks.setdefault(fields[1].strip(), len(blocks))
        markers.append(
            _Marker(len(markers), block, norm, int(fields[2].strip()), fields, quoted)
        )
    if not markers:
        raise WGSExtractError(f"{source_path.name} contains no valid markers.")
    tally.total = len(markers)

    lifter = _Lifter(steps)
    placed: list[_Marker] = []
    # Positions no marker may be kept at: shared by distinct source sites, or
    # where an ambiguous marker might be (as coordinates._project() blocks them).
    clashing: set[tuple[str, int]] = set()
    for marker in markers:
        outcome = lifter.lift(_ucsc_chrom(marker.norm_chrom), marker.source_pos)
        if outcome.reason is not None:
            tally.dropped[outcome.reason] += 1
            clashing.update((marker.norm_chrom, claim) for claim in outcome.claims)
            continue
        pos, inverted = outcome.position, outcome.inverted
        placed.append(
            _Marker(
                marker.index,
                marker.block,
                marker.norm_chrom,
                marker.source_pos,
                marker.fields,
                marker.quoted,
                pos,
                inverted,
            )
        )

    # Distinct source sites may not share a target position; repeats of one may.
    claims: dict[tuple[str, int], int] = {}
    for marker in placed:
        key = (marker.norm_chrom, marker.target_pos)
        if claims.setdefault(key, marker.source_pos) != marker.source_pos:
            clashing.add(key)
    kept = [m for m in placed if (m.norm_chrom, m.target_pos) not in clashing]
    tally.dropped["collision"] += len(placed) - len(kept)
    kept.sort(key=lambda m: (m.block, m.target_pos, m.index))
    tally.lifted = len(kept)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="") as out:
        for line in head:
            out.write(line + newline)
        if head:
            out.write(f"# {provenance}{newline}")
        for line in column_lines[:1]:
            out.write(line + newline)
        for marker in kept:
            fields = list(marker.fields)
            fields[2] = str(marker.target_pos)
            reverse_strand = _reverse_strand_call(fields, marker, strand_quirks)
            tally.strand_corrected += reverse_strand
            tally.inverted += marker.inverted
            # A reverse-strand call in an inverted region is already right.
            if reverse_strand != marker.inverted:
                for column in range(3, min(len(fields), 5)):
                    fields[column] = fields[column].translate(_COMPLEMENT)
            out.write(_join(fields, delimiter, marker.quoted) + newline)
    return tally


def _reverse_strand_call(
    fields: Sequence[str], marker: _Marker, strand_quirks: StrandQuirkMap | None
) -> bool:
    """True when the call is a known reverse-strand report of its marker."""
    if not strand_quirks:
        return False
    key = (fields[0].strip(), marker.norm_chrom, marker.source_pos)
    quirk = strand_quirks.get(key)
    if quirk is None:
        return False
    call = "".join(field.strip().upper() for field in fields[3:5])
    return normalize_strand_for_ref(call, quirk) != call


def provenance_line(target: str, version: str) -> str:
    """The comment added after the header; it names only the target build, so
    RAW readers that take the first build named in a header read the target."""
    return (
        f"Reference build: {BUILD_NAMES[target]} (lifted by WGS Extract {version} "
        "microarray liftover)"
    )
