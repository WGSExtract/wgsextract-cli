"""Compact reference-base lookup for consumer microarray sites.

Each packaged table (``assets/microarray/ref_bases/<build>.bin.gz``) holds the
uppercase forward-strand reference nucleotide (A/C/G/T, 2 bits per site) at the
union of consumer microarray template coordinates for that build. Positions are
delta-varint encoded per primary contig so ~2M sites fit in ~2–3 MiB gzipped
and load offline without an 800 MB reference FASTA.

When a matching local reference FASTA is installed (or supplied via ``--ref``),
any sites missing from the packaged table — or builds without a packaged table,
such as NCBI36 or T2T-CHM13 — are resolved directly from the FASTA via
``samtools faidx``.
"""

from __future__ import annotations

import functools
import gzip
import logging
import struct
import subprocess
from array import array
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from wgsextract_cli.core.builds import canonical_build
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.ref_library.assets import (
    FASTA_EXTENSIONS,
    build_hint,
    is_fasta_path,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command

_MAGIC = b"WGSREF\x01\x00"
_MAX_COMPRESSED = 8 * 1024 * 1024
_MAX_UNCOMPRESSED = 16 * 1024 * 1024
_BASES = "ACGT"
_BASE_TO_CODE = {"A": 0, "C": 1, "G": 2, "T": 3}
PRIMARY_CHROMS: tuple[str, ...] = (*(str(i) for i in range(1, 23)), "X", "Y", "MT")

ASSETS_DIR = Path(__file__).resolve().parents[2] / "assets/microarray/ref_bases"
_BUILD_FILENAMES = {
    "hg19": "grch37.bin.gz",
    "hg38": "grch38.bin.gz",
}


def _encode_varint(value: int, out: bytearray) -> None:
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)


def encode_ref_bases(sites_by_chrom: Mapping[str, Mapping[int, str]]) -> bytes:
    """Serialize ``{chrom: {pos: base}}`` into the compact binary format."""
    ordered = [
        (chrom, sites_by_chrom[chrom])
        for chrom in PRIMARY_CHROMS
        if sites_by_chrom.get(chrom)
    ]
    out = bytearray(_MAGIC)
    out.append(len(ordered))
    for chrom, site_map in ordered:
        positions = sorted(
            (pos, _BASE_TO_CODE[base])
            for pos, base in site_map.items()
            if pos >= 1 and base in _BASE_TO_CODE
        )
        name_bytes = chrom.encode("ascii")
        out.append(len(name_bytes))
        out.extend(name_bytes)
        out.extend(struct.pack("<I", len(positions)))
        prev = 0
        packed = bytearray((len(positions) + 3) // 4)
        for index, (pos, code) in enumerate(positions):
            delta = pos - prev
            if delta <= 0:
                raise ValueError(f"Non-increasing position {pos} on {chrom}")
            _encode_varint(delta, out)
            prev = pos
            packed[index >> 2] |= code << ((index & 3) << 1)
        out.extend(packed)
    return bytes(out)


def write_ref_bases(path: Path, sites_by_chrom: Mapping[str, Mapping[int, str]]) -> int:
    """Write a deterministic gzipped ref-bases asset; returns total site count."""
    payload = encode_ref_bases(sites_by_chrom)
    path.parent.mkdir(parents=True, exist_ok=True)
    with (
        path.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0) as gz,
    ):
        gz.write(payload)
    return sum(
        1
        for chrom in PRIMARY_CHROMS
        for pos, base in sites_by_chrom.get(chrom, {}).items()
        if pos >= 1 and base in _BASE_TO_CODE
    )


@dataclass(frozen=True)
class RefBaseTable:
    """In-memory reference-base lookup keyed by normalized chromosome (1..22, X, Y, MT)."""

    build: str
    _contigs: Mapping[str, tuple[array[int], bytes]]

    @property
    def site_count(self) -> int:
        return sum(len(positions) for positions, _ in self._contigs.values())

    def get(self, chrom: str, pos: int) -> str | None:
        entry = self._contigs.get(chrom)
        if entry is None or pos < 1:
            return None
        positions, packed = entry
        index = bisect_left(positions, pos)
        if index == len(positions) or positions[index] != pos:
            return None
        return _BASES[(packed[index >> 2] >> ((index & 3) << 1)) & 3]


def decode_ref_bases(data: bytes, build: str) -> RefBaseTable:
    if len(data) < len(_MAGIC) + 1 or data[: len(_MAGIC)] != _MAGIC:
        raise WGSExtractError("Invalid microarray reference-base asset header.")
    offset = len(_MAGIC)
    contig_count = data[offset]
    offset += 1
    contigs: dict[str, tuple[array[int], bytes]] = {}
    view = memoryview(data)
    for _ in range(contig_count):
        name_len = data[offset]
        offset += 1
        name = data[offset : offset + name_len].decode("ascii")
        offset += name_len
        (count,) = struct.unpack_from("<I", view, offset)
        offset += 4
        positions = array("I")
        pos = 0
        for _ in range(count):
            shift = 0
            delta = 0
            while True:
                byte = data[offset]
                offset += 1
                delta |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            pos += delta
            positions.append(pos)
        packed_len = (count + 3) // 4
        packed = data[offset : offset + packed_len]
        offset += packed_len
        contigs[name] = (positions, packed)
    return RefBaseTable(build=build, _contigs=contigs)


def ref_bases_asset_path(build: str | None) -> Path | None:
    canon = (canonical_build(build) or "") if build else ""
    filename = _BUILD_FILENAMES.get(canon)
    if not filename:
        return None
    path = ASSETS_DIR / filename
    return path if path.is_file() else None


@functools.lru_cache(maxsize=4)
def load_ref_bases(build: str | None) -> RefBaseTable | None:
    """Load the packaged reference-base table for ``build``, or None if unavailable."""
    path = ref_bases_asset_path(build)
    if path is None:
        return None
    canon = (canonical_build(build) or "") if build else ""
    try:
        if path.stat().st_size > _MAX_COMPRESSED:
            raise ValueError("compressed ref-base asset exceeds size limit")
        with gzip.open(path, "rb") as gz:
            data = gz.read(_MAX_UNCOMPRESSED + 1)
        if len(data) > _MAX_UNCOMPRESSED:
            raise ValueError("uncompressed ref-base asset exceeds size limit")
        return decode_ref_bases(data, canon)
    except (OSError, EOFError, ValueError, struct.error, IndexError) as error:
        raise WGSExtractError(
            f"Cannot read microarray reference-base asset {path.name}: {error}"
        ) from error


def _parse_fai_contigs(fai_path: Path) -> dict[str, tuple[str, int]]:
    """Map normalized contig names (1..22, X, Y, MT) to ``(fasta_contig_name, length)``."""
    mapping: dict[str, tuple[str, int]] = {}
    try:
        for line in fai_path.read_text(encoding="utf-8").splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            raw_name = parts[0]
            try:
                length = int(parts[1])
            except ValueError:
                continue
            norm = raw_name.removeprefix("chr")
            if norm == "M":
                norm = "MT"
            if norm in PRIMARY_CHROMS and norm not in mapping:
                mapping[norm] = (raw_name, length)
    except OSError:
        return {}
    return mapping


def find_local_fasta_for_build(
    build: str | None, ref_hint: str | Path | None = None
) -> Path | None:
    """Locate an indexed local reference FASTA matching ``build``, if present."""
    if ref_hint is not None:
        hint_path = Path(ref_hint).expanduser()
        if hint_path.is_file() and is_fasta_path(hint_path):
            return hint_path
    canon = canonical_build(build) if build else ""
    if not canon:
        return None
    search_dirs: list[Path] = []
    if ref_hint is not None:
        hint_path = Path(ref_hint).expanduser()
        if hint_path.is_dir():
            search_dirs.append(Path(reference_genomes_dir(hint_path)))
            search_dirs.append(hint_path)
    reflib = resolve_reference_library()
    if reflib:
        search_dirs.append(Path(reference_genomes_dir(reflib)))
    seen: set[Path] = set()
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        resolved = directory.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        candidates = sorted(
            p
            for p in directory.iterdir()
            if p.is_file() and p.name.lower().endswith(FASTA_EXTENSIONS)
        )
        # Prefer an indexed FASTA matching the canonical build.
        matching = [p for p in candidates if build_hint(p) == canon]
        for candidate in matching:
            if Path(f"{candidate}.fai").is_file():
                return candidate
        if matching:
            return matching[0]
    return None


def fetch_fasta_bases(
    fasta_path: Path, positions_by_chrom: Mapping[str, Iterable[int]]
) -> dict[tuple[str, int], str]:
    """Fetch uppercase A/C/G/T reference bases from ``fasta_path`` for requested sites."""
    if not positions_by_chrom:
        return {}
    samtools = get_tool_path("samtools")
    if not samtools:
        return {}
    fai_path = Path(f"{fasta_path}.fai")
    if not fai_path.is_file():
        return {}
    fai_contigs = _parse_fai_contigs(fai_path)
    results: dict[tuple[str, int], str] = {}
    for norm_chrom, raw_positions in positions_by_chrom.items():
        contig_info = fai_contigs.get(norm_chrom)
        if contig_info is None:
            continue
        fasta_contig, contig_len = contig_info
        valid_positions = sorted(
            {pos for pos in raw_positions if 1 <= pos <= contig_len}
        )
        if not valid_positions:
            continue
        try:
            proc = run_command(
                [samtools, "faidx", str(fasta_path), fasta_contig],
                capture_output=True,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as error:
            logging.debug("samtools faidx failed for %s: %s", fasta_contig, error)
            continue
        seq_parts = [
            line.strip()
            for line in proc.stdout.splitlines()
            if line and not line.startswith(">")
        ]
        sequence = "".join(seq_parts).upper()
        seq_len = len(sequence)
        for pos in valid_positions:
            if pos <= seq_len:
                base = sequence[pos - 1]
                if base in _BASE_TO_CODE:
                    results[(norm_chrom, pos)] = base
    return results
