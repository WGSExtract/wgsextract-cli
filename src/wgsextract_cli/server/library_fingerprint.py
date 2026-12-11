"""Bounded fingerprint previews of small, single-sample human VCFs."""

from __future__ import annotations

import gzip
import hashlib
import io
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, TypedDict

from wgsextract_cli.commands.ancestry.relate import (
    CALLED_ONLY_MAX_HOM_REF,
    MIN_SHARED_SITES,
    relationship,
)
from wgsextract_cli.core.builds import build_from_chr1_length, canonical_build
from wgsextract_cli.core.vcf_header import attributes

from .library_browse import open_library_resource
from .request_validation import RequestError

MAX_FILE_BYTES = 4 << 20
MAX_TEXT_BYTES = 8 << 20
MAX_RECORD_BYTES = 64 << 10
MIN_HETEROZYGOUS = 50
MIN_CHROMOSOMES = 5
_AUTOSOMES = frozenset(str(item).encode() for item in range(1, 23))
_BASES = frozenset((b"A", b"C", b"G", b"T"))
_GENOTYPES = {
    b"0/0": 0,
    b"0|0": 0,
    b"0/1": 1,
    b"1/0": 1,
    b"0|1": 1,
    b"1|0": 1,
    b"1/1": 2,
    b"1|1": 2,
}

Site = tuple[bytes, int, bytes, bytes]
Panel = dict[tuple[bytes, int], Site]


class PanelResource(TypedDict):
    build: str
    name: str
    sha256: str


class InsufficientData(ValueError):
    """A missing or unsupported fingerprint is not a negative result."""


@dataclass(frozen=True)
class Fingerprint:
    build: str
    calls: dict[Site, int]


@dataclass(frozen=True)
class Evidence:
    shared_sites: int
    chromosomes: int
    relatedness: float
    ibs0: int

    @property
    def similar(self) -> bool:
        return (
            relationship(self.relatedness, self.ibs0, self.shared_sites)
            == "same person"
        )


def _read(stream: BinaryIO) -> bytes:
    # Cap compressed input as well as inflated text, including concatenated gzip.
    raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES:
        raise InsufficientData
    if raw.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as zipped:
            raw = zipped.read(MAX_TEXT_BYTES + 1)
        if len(raw) > MAX_TEXT_BYTES:
            raise InsufficientData
    return raw


def _position(chrom: bytes, pos: bytes) -> tuple[bytes, int] | None:
    chrom = chrom.removeprefix(b"chr")
    if chrom not in _AUTOSOMES or not pos.isdigit() or len(pos) > 10:
        return None
    return chrom, int(pos)


def _panel_sites(stream: BinaryIO, sha256: str) -> Panel:
    raw = stream.read(MAX_FILE_BYTES + 1)
    if len(raw) > MAX_FILE_BYTES or hashlib.sha256(raw).hexdigest() != sha256:
        raise InsufficientData
    result: Panel = {}
    duplicates: set[tuple[bytes, int]] = set()
    for line in io.BytesIO(_read(io.BytesIO(raw))):
        if line.startswith(b"#"):
            continue
        columns = line.rstrip(b"\r\n").split(b"\t", 5)
        if len(columns) < 5 or (position := _position(*columns[:2])) is None:
            continue
        ref, alt = columns[3:5]
        if ref not in _BASES or alt not in _BASES or ref == alt:
            continue
        if position in result:
            duplicates.add(position)
        result[position] = (*position, ref, alt)
    return {key: site for key, site in result.items() if key not in duplicates}


def _chr1_length(line: bytes) -> int | None:
    prefix = b"##contig=<"
    line = line.rstrip()
    if not line.startswith(prefix) or not line.endswith(b">"):
        return None
    fields = attributes(line[len(prefix) : -1].decode("utf-8", errors="replace"))
    name = fields.get("ID", "").strip('"').lower()
    length = fields.get("length", "").strip('"')
    if (
        name in {"chr1", "1"}
        and 1 <= len(length) <= 10
        and length.isascii()
        and length.isdecimal()
    ):
        return int(length)
    return None


def fingerprint(stream: BinaryIO, panels: dict[str, Panel]) -> Fingerprint:
    build = None
    header = False
    calls: dict[Site, int] = {}
    seen: set[Site] = set()
    for line in io.BytesIO(_read(stream)):
        if len(line) > MAX_RECORD_BYTES:
            raise InsufficientData
        if not header:
            if (length := _chr1_length(line)) is not None:
                detected = canonical_build(build_from_chr1_length({"chr1": length}))
                if build and build != detected:
                    raise InsufficientData
                build = detected
            elif line.startswith(b"#CHROM\t"):
                if build not in panels or len(line.rstrip().split(b"\t")) != 10:
                    raise InsufficientData
                header = True
            elif not line.startswith(b"##"):
                raise InsufficientData
            continue
        fields = line.rstrip(b"\r\n").split(b"\t", 10)
        if len(fields) != 10:
            raise InsufficientData
        if fields[6] not in {b".", b"PASS", b"RefCall"}:
            continue
        assert build is not None
        position = _position(*fields[:2])
        site = panels[build].get(position) if position is not None else None
        if site is None or fields[3] != site[2] or fields[4] not in {site[3], b"."}:
            continue
        # Duplicate records for one panel allele are not independent calls.
        if site in seen:
            calls.pop(site, None)
            continue
        seen.add(site)
        call = _genotype(fields[8], fields[9])
        if call is not None and (
            call == 0 or (fields[4] != b"." and fields[6] != b"RefCall")
        ):
            calls[site] = call
    if build is None or not header or len(calls) < MIN_SHARED_SITES:
        raise InsufficientData
    return Fingerprint(build, calls)


def _genotype(fmt: bytes, sample: bytes) -> int | None:
    values = dict(zip(fmt.split(b":"), sample.split(b":"), strict=False))
    for field, minimum in ((b"GQ", 20), (b"DP", 8)):
        value = values.get(field, b"")
        if not value.isdigit() or len(value) > 8 or int(value) < minimum:
            return None
    return _GENOTYPES.get(values.get(b"GT", b""))


def compare(left: Fingerprint, right: Fingerprint) -> Evidence | None:
    if left.build != right.build:
        return None
    shared = left.calls.keys() & right.calls.keys()
    chromosomes = {site[0] for site in shared}
    if len(shared) < MIN_SHARED_SITES or len(chromosomes) < MIN_CHROMOSOMES:
        return None
    pairs = [(left.calls[site], right.calls[site]) for site in shared]
    for index in (0, 1):
        # As in ancestry relate, variant-only VCFs can inflate apparent relatedness.
        if (
            sum(pair[index] == 0 for pair in pairs)
            < len(shared) * CALLED_ONLY_MAX_HOM_REF
            or sum(pair[index] == 1 for pair in pairs) < MIN_HETEROZYGOUS
        ):
            return None
    shared_hets = pairs.count((1, 1))
    ibs0 = pairs.count((2, 0)) + pairs.count((0, 2))
    hets = sum((a == 1) + (b == 1) for a, b in pairs)
    # Somalier's relatedness statistic, calculated only at jointly callable sites.
    return Evidence(
        len(shared), len(chromosomes), 2 * (shared_hets - 2 * ibs0) / hets, ibs0
    )


def load_panels(
    reference_library: Path,
    resources: list[PanelResource],
    allowed_storage: Callable[[Path], bool],
) -> dict[str, Panel]:
    panels: dict[str, Panel] = {}
    for resource in resources:
        parts = ("somalier", resource["name"])
        if not allowed_storage(reference_library.joinpath(*parts)):
            continue
        try:
            with open_library_resource(reference_library, parts) as stream:
                panels[resource["build"]] = _panel_sites(stream, resource["sha256"])
        except (OSError, EOFError, ValueError, RequestError, zlib.error):
            continue
    return panels
