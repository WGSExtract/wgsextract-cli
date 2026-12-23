"""Compact reference-base lookup for consumer microarray sites.

Each packaged table (``assets/microarray/ref_bases/<build>.bin.gz``) holds the
uppercase forward-strand reference nucleotide (A/C/G/T, 2 bits per site) at the
union of consumer microarray template coordinates for that build. Positions are
delta-varint encoded per primary contig so ~2.3M sites fit in ~4.1 MiB gzipped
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
import os
import re
import struct
import tempfile
from array import array
from bisect import bisect_left
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

from wgsextract_cli.core import execution_context
from wgsextract_cli.core.builds import CHR1_LENGTH_BUILDS, canonical_build
from wgsextract_cli.core.chromosomes import strip_chr_prefix
from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.file_probes import ProbeError, checking
from wgsextract_cli.core.paths import online_only_message
from wgsextract_cli.core.ref_library.assets import (
    FASTA_EXTENSIONS,
    ReferenceProbe,
    build_hint,
    is_fasta_path,
    reference_genomes_dir,
    resolve_reference_library,
)
from wgsextract_cli.core.utils import WGSExtractError, run_command

_MAGIC = b"WGSREF\x01\x00"
_MAX_COMPRESSED = 8 * 1024 * 1024
_MAX_UNCOMPRESSED = 16 * 1024 * 1024
_UINT32_MAX = 0xFFFFFFFF
_RCRS_LENGTH = 16569
_NCBI36_CHR1_LENGTH = 247249719
_NCBI36_NAME_RE = re.compile(
    r"(?<![a-z0-9])(?:hg18|ncbi36|build36|b36)(?![a-z0-9])", re.I
)
_NCBI36_ALIASES = frozenset({"hg18", "ncbi36", "build36", "build 36", "b36", "36"})
_INTERVAL_MERGE_GAP = 64
_BASES = "ACGT"
_BASE_TO_CODE = {"A": 0, "C": 1, "G": 2, "T": 3}
PRIMARY_CHROMS: tuple[str, ...] = (*(str(i) for i in range(1, 23)), "X", "Y", "MT")
_PRIMARY_SET = frozenset(PRIMARY_CHROMS)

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
            if 1 <= pos <= _UINT32_MAX and base in _BASE_TO_CODE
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
        if 1 <= pos <= _UINT32_MAX and base in _BASE_TO_CODE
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
    """Decode and strictly validate a binary reference-base table."""
    total_len = len(data)
    if total_len < len(_MAGIC) + 1 or data[: len(_MAGIC)] != _MAGIC:
        raise WGSExtractError("Invalid microarray reference-base asset header.")
    offset = len(_MAGIC)
    contig_count = data[offset]
    offset += 1
    if contig_count > len(PRIMARY_CHROMS):
        raise WGSExtractError(
            "Invalid contig count in microarray reference-base asset."
        )
    contigs: dict[str, tuple[array[int], bytes]] = {}
    view = memoryview(data)
    for _ in range(contig_count):
        if offset >= total_len:
            raise WGSExtractError("Truncated contig header in reference-base asset.")
        name_len = data[offset]
        offset += 1
        if name_len == 0 or offset + name_len + 4 > total_len:
            raise WGSExtractError("Truncated contig metadata in reference-base asset.")
        try:
            name = data[offset : offset + name_len].decode("ascii")
        except UnicodeDecodeError as error:
            raise WGSExtractError(
                "Invalid contig name in reference-base asset."
            ) from error
        offset += name_len
        if name not in _PRIMARY_SET or name in contigs:
            raise WGSExtractError(
                f"Invalid or duplicate contig {name!r} in reference-base asset."
            )
        (count,) = struct.unpack_from("<I", view, offset)
        offset += 4
        packed_len = (count + 3) // 4
        # Each site needs at least 1 varint byte plus its packed 2-bit base.
        if count + packed_len > total_len - offset:
            raise WGSExtractError(
                f"Truncated site payload for contig {name!r} in reference-base asset."
            )
        positions = array("I")
        pos = 0
        for _ in range(count):
            shift = 0
            delta = 0
            while True:
                if offset >= total_len or shift > 28:
                    raise WGSExtractError(
                        f"Malformed varint for contig {name!r} in reference-base asset."
                    )
                byte = data[offset]
                offset += 1
                delta |= (byte & 0x7F) << shift
                if not (byte & 0x80):
                    break
                shift += 7
            if delta <= 0 or pos + delta > _UINT32_MAX:
                raise WGSExtractError(
                    f"Out-of-range position for contig {name!r} in reference-base asset."
                )
            pos += delta
            positions.append(pos)
        if offset + packed_len > total_len:
            raise WGSExtractError(
                f"Truncated base array for contig {name!r} in reference-base asset."
            )
        packed = data[offset : offset + packed_len]
        offset += packed_len
        contigs[name] = (positions, packed)
    if offset != total_len:
        raise WGSExtractError("Unexpected trailing bytes in reference-base asset.")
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
    except WGSExtractError:
        raise
    except (
        OSError,
        EOFError,
        ValueError,
        OverflowError,
        struct.error,
        IndexError,
    ) as error:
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
            norm = strip_chr_prefix(raw_name)
            if norm == "M":
                norm = "MT"
            if norm in _PRIMARY_SET and norm not in mapping:
                mapping[norm] = (raw_name, length)
    except OSError:
        return {}
    return mapping


def _normalize_ref_build(build: str | None) -> str:
    """Normalize a build name to canonical build tokens, including NCBI36 (hg18)."""
    if not build:
        return ""
    cleaned = build.strip().lower()
    if cleaned in _NCBI36_ALIASES:
        return "hg18"
    return canonical_build(build) or ""


def _fasta_detected_build(fasta_path: Path) -> str:
    """Identify a FASTA's canonical build from its ``.fai`` chr1 length, else filename."""
    fai_path = Path(f"{fasta_path}.fai")
    if fai_path.is_file():
        contigs = _parse_fai_contigs(fai_path)
        chr1 = contigs.get("1")
        if chr1 is not None:
            if chr1[1] == _NCBI36_CHR1_LENGTH:
                return "hg18"
            by_len = CHR1_LENGTH_BUILDS.get(chr1[1])
            if by_len:
                return by_len
    if _NCBI36_NAME_RE.search(fasta_path.name):
        return "hg18"
    return build_hint(fasta_path)


def _readable_without_download(fasta: Path) -> bool:
    """Whether reading ``fasta`` and its indexes reads no online-only file
    this job wasn't approved to read (discovery never widens an approval)."""
    files = [fasta, Path(f"{fasta}.fai")]
    if fasta.name.lower().endswith((".gz", ".bgz", ".bgzf")):
        files.append(Path(f"{fasta}.gzi"))
    return not any(execution_context.is_unapproved_online_only(f) for f in files)


def _indexed_fastas(directory: Path) -> list[Path] | None:
    """The indexed FASTAs in ``directory``, sorted; None when it holds more
    entries than a reference probe lists (``ReferenceProbe.max_entries``)."""
    limit = ReferenceProbe().max_entries
    with os.scandir(directory) as listing:
        entries = [Path(entry.path) for entry in islice(listing, limit + 1)]
    if len(entries) > limit:
        return None
    return sorted(
        p
        for p in entries
        if p.is_file()
        and p.name.lower().endswith(FASTA_EXTENSIONS)
        and Path(f"{p}.fai").is_file()
    )


def find_local_fasta_for_build(
    build: str | None, ref_hint: str | Path | None = None
) -> Path | None:
    """Locate an indexed local reference FASTA matching ``build``, if present.

    Skips a FASTA whose bytes or indexes are online-only, unless this job
    was approved to read them, and a folder with more files than a reference
    probe lists."""
    canon = _normalize_ref_build(build)
    if ref_hint is not None:
        hint_path = Path(ref_hint).expanduser()
        if hint_path.is_file() and is_fasta_path(hint_path):
            if not Path(f"{hint_path}.fai").is_file():
                logging.warning(
                    "Ignoring unindexed reference FASTA %s for microarray reference lookup.",
                    hint_path.name,
                )
                return None
            if not _readable_without_download(hint_path):
                logging.warning(
                    "Ignoring online-only reference FASTA %s for microarray "
                    "reference lookup. %s",
                    hint_path.name,
                    online_only_message(hint_path),
                )
                return None
            detected = _fasta_detected_build(hint_path)
            if canon and detected and detected != canon:
                logging.warning(
                    "Ignoring reference FASTA %s (%s): does not match raw file build %s.",
                    hint_path.name,
                    detected,
                    canon,
                )
                return None
            return hint_path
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
        candidates = _indexed_fastas(directory)
        if candidates is None:
            logging.warning(
                "Skipping reference folder %s for microarray reference lookup: "
                "it has more than %d files. Pass --ref <FASTA> to use one.",
                directory,
                ReferenceProbe().max_entries,
            )
            continue
        for candidate in candidates:
            if (
                _readable_without_download(candidate)
                and _fasta_detected_build(candidate) == canon
            ):
                return candidate
    return None


def _merge_nearby_positions(
    positions: list[int],
) -> list[tuple[int, int, list[int]]]:
    """Group sorted 1-based positions into short ``(start, end, sites)`` intervals.

    Only sites at most ``_INTERVAL_MERGE_GAP`` apart share an interval, so
    ``samtools faidx`` returns little more than the requested bases."""
    intervals: list[tuple[int, int, list[int]]] = []
    start = end = positions[0]
    bucket = [positions[0]]
    for pos in positions[1:]:
        if pos - end <= _INTERVAL_MERGE_GAP:
            end = pos
            bucket.append(pos)
        else:
            intervals.append((start, end, bucket))
            start = end = pos
            bucket = [pos]
    intervals.append((start, end, bucket))
    return intervals


def _flush_interval_bases(
    current_key: str | None,
    by_region: Mapping[str, tuple[int, list[int]]],
    seq_chunks: list[str],
    norm_chrom: str,
    results: dict[tuple[str, int], str],
) -> None:
    if current_key is None or current_key not in by_region:
        return
    interval_start, sites = by_region[current_key]
    sequence = "".join(seq_chunks).upper()
    seq_len = len(sequence)
    for pos in sites:
        idx = pos - interval_start
        if 0 <= idx < seq_len:
            base = sequence[idx]
            if base in _BASE_TO_CODE:
                results[(norm_chrom, pos)] = base


def _fetch_contig_intervals(
    samtools: str,
    fasta_path: Path,
    fasta_contig: str,
    norm_chrom: str,
    positions: list[int],
    results: dict[tuple[str, int], str],
) -> None:
    """Query one contig's positions with a single ``samtools faidx`` call.

    The region list goes through stdin (``-r -``): passed as arguments, a
    whole contig's regions in one call would exceed Windows command-line
    limits."""
    by_region = {
        f"{fasta_contig}:{start}-{end}": (start, sites)
        for start, end, sites in _merge_nearby_positions(positions)
    }
    with tempfile.TemporaryFile() as region_list:
        region_list.write("".join(f"{region}\n" for region in by_region).encode())
        region_list.seek(0)
        try:
            with checking(f"reference bases on {fasta_contig}", fasta_path):
                proc = run_command(
                    [samtools, "faidx", "-r", "-", str(fasta_path)],
                    capture_output=True,
                    check=True,
                    stdin=region_list,
                )
        except ProbeError as error:
            error.warn()
            return
    current_key: str | None = None
    seq_chunks: list[str] = []
    for line in proc.stdout.splitlines():
        if line.startswith(">"):
            _flush_interval_bases(
                current_key, by_region, seq_chunks, norm_chrom, results
            )
            current_key = line[1:].strip().split(None, 1)[0]
            seq_chunks = []
        elif current_key is not None:
            seq_chunks.append(line.strip())
    _flush_interval_bases(current_key, by_region, seq_chunks, norm_chrom, results)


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
        # Classic UCSC hg19 chrM is Yoruba (16,571 bp), not rCRS (16,569 bp); skip to
        # avoid offset bases when comparing consumer rCRS MT positions.
        if norm_chrom == "MT" and contig_len != _RCRS_LENGTH:
            continue
        valid_positions = sorted(
            {pos for pos in raw_positions if 1 <= pos <= contig_len}
        )
        if not valid_positions:
            continue
        _fetch_contig_intervals(
            samtools, fasta_path, fasta_contig, norm_chrom, valid_positions, results
        )
    return results
