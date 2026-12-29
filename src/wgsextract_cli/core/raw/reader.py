"""Indexed random-access and streaming reader for consensus FASTA (``.cfa`` / ``.bfa``).

Supports plain ``.cfa`` (with ``.fai``), BGZF-compressed ``.cfa.gz`` /
``.cfa.bgz`` (with ``.fai`` + ``.gzi``), and binary ``.bfa`` / ``.bfa.gz``
(with embedded seekable ``BFAI`` index footer) natively in pure Python across
Linux, macOS, and Windows with no subprocess overhead per query, while also
exposing streaming ``iter_contigs()`` and ``iter_binary_contigs()`` paths that
work on unindexed files.
"""

from __future__ import annotations

import struct
import zlib
from bisect import bisect_right
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from wgsextract_cli.core.bgzf import is_bgzf_stream
from wgsextract_cli.core.builds import (
    build_from_contig_lengths,
    build_from_reference_header,
)
from wgsextract_cli.core.online_only import fasta_body_read, reference_read
from wgsextract_cli.core.ref_library.assets import input_stem
from wgsextract_cli.core.utils import WGSExtractError
from wgsextract_cli.core.variant_files import match_chromosome_name

from ._io import (
    InsertionContig,
    build_insertion_contig,
    iter_main_sequences,
    parse_region_spec,
    peek_cfa_header,
    scan_insertions_and_metadata,
)
from .bfa import (
    BfaContigIndex,
    decode_bfa_to_ascii,
    encode_ascii_to_bfa,
    is_bfa_file,
    iter_bfa_file,
    read_bfa_footer,
)
from .consensus_codes import (
    DELETION_CHARS,
    HET_DELETION_CODES,
    INSERTION_FLAG_LOWER,
    FastaHeader,
    decode_consensus_base,
    parse_fasta_header,
    parse_insertion_anchor,
    strip_insertion_flag,
)

if TYPE_CHECKING:
    import numpy as np

CFASTA_SUFFIXES: tuple[str, ...] = (
    ".cfa",
    ".cfa.gz",
    ".cfa.bgz",
    ".bfa",
    ".bfa.gz",
    ".bfa.bgz",
)
HFASTA_SUFFIXES: tuple[str, ...] = (".hfna", ".hfna.gz", ".hfna.bgz")
_GZI_READ_CHUNK = 65_536
_HEADER_LOOKBACK = 4096
_DEFAULT_MERGE_GAP = 65_536
_DEFAULT_MAX_SPAN = 1_048_576


def is_cfasta_path(path: str | Path) -> bool:
    """Whether ``path`` carries a consensus FASTA (``.cfa`` / ``.bfa``) suffix."""
    return str(path).lower().endswith(CFASTA_SUFFIXES)


def is_hfasta_path(path: str | Path) -> bool:
    """Whether ``path`` carries a haploid consensus FASTA suffix."""
    return str(path).lower().endswith(HFASTA_SUFFIXES)


def is_consensus_fasta_path(path: str | Path) -> bool:
    """Whether ``path`` carries a ``.cfa``/``.bfa`` or ``.hfna`` consensus FASTA suffix."""
    return is_cfasta_path(path) or is_hfasta_path(path)


def is_hfasta_header(header: FastaHeader | str | None) -> bool:
    """Whether a parsed header (or raw ``>`` line) declares a haploid consensus FASTA."""
    if header is None:
        return False
    parsed = parse_fasta_header(header) if isinstance(header, str) else header
    fmt = parsed.modifiers.get("format", "")
    if fmt.startswith("wgse-haploid-fasta/"):
        return True
    if parsed.modifiers.get("assembly_type", "").lower() == "haploid":
        return True
    return parsed.modifiers.get("ploidy", "").lower() == "haploid"


def is_cfasta_header(header: FastaHeader | str | None) -> bool:
    """Whether a parsed header (or raw ``>`` line) declares the ``.cfa`` / ``.bfa`` format."""
    if header is None:
        return False
    parsed = parse_fasta_header(header) if isinstance(header, str) else header
    if is_hfasta_header(parsed):
        return False
    fmt = parsed.modifiers.get("format", "")
    if fmt.startswith(("wgse-consensus-fasta/", "wgse-consensus-fasta/")):
        return True
    return parsed.modifiers.get("assembly_type", "").lower() == "diploid"


def is_cfasta_file(path: str | Path) -> bool:
    """Recognize a ``.cfa`` / ``.bfa`` file by suffix, magic, or first-line header tags."""
    if is_cfasta_path(path):
        return True
    if is_hfasta_path(path):
        return False
    target = Path(path)
    if not target.is_file():
        return False
    if is_bfa_file(target):
        return True
    return is_cfasta_header(peek_cfa_header(target))


def is_hfasta_file(path: str | Path) -> bool:
    """Recognize a haploid consensus FASTA by legacy ``.hfna`` suffix or header tags."""
    if is_hfasta_path(path):
        return True
    target = Path(path)
    if not target.is_file():
        return False
    if is_bfa_file(target):
        return False
    return is_hfasta_header(peek_cfa_header(target))


def infer_cfasta_build(
    metadata: dict[str, str], contig_lengths: dict[str, int] | None = None
) -> str | None:
    """Infer genome build (e.g. ``hg38``, ``hg19``, ``t2t``) from header + contigs."""
    if contig_lengths:
        if build := build_from_contig_lengths(
            contig_lengths, allowed=("hg19", "hg38", "t2t")
        ):
            return build
    ref_code = metadata.get("reference", "").strip()
    if ref_code:
        if build := build_from_reference_header(ref_code):
            return build
    return None


@dataclass(frozen=True)
class FaiEntry:
    """One record from a SAMtools ``.fai`` index."""

    name: str
    length: int
    offset: int
    line_bases: int
    line_bytes: int

    def byte_offset(self, pos0: int) -> int:
        """Uncompressed byte offset of 0-based base index ``pos0``."""
        if self.line_bases <= 0 or self.line_bytes < self.line_bases:
            raise WGSExtractError(
                f"Malformed .fai entry for contig '{self.name}': "
                f"line_bases={self.line_bases}, line_bytes={self.line_bytes}."
            )
        return (
            self.offset
            + (pos0 // self.line_bases) * self.line_bytes
            + (pos0 % self.line_bases)
        )


@dataclass(frozen=True)
class SiteCall:
    """Decoded diploid call at one 1-based reference position."""

    chrom: str
    pos: int
    code: str
    alleles: tuple[str, str]
    has_insertion: bool = False
    insertion: InsertionContig | None = None

    @property
    def upper_code(self) -> str:
        return strip_insertion_flag(self.code)

    @property
    def is_unread(self) -> bool:
        return self.upper_code == "N"

    @property
    def is_het(self) -> bool:
        return not self.is_unread and self.alleles[0] != self.alleles[1]

    @property
    def is_hom_del(self) -> bool:
        return self.upper_code == "-"

    @property
    def is_het_del(self) -> bool:
        return self.upper_code in HET_DELETION_CODES

    @property
    def is_deletion(self) -> bool:
        return self.upper_code in DELETION_CHARS


@dataclass(frozen=True)
class RegionSlice:
    """Case-preserving consensus slice ``[start, end]`` (1-based inclusive)."""

    chrom: str
    start: int
    end: int
    sequence: str
    insertions: dict[int, InsertionContig]

    def site(self, pos1: int) -> SiteCall:
        """Decode one 1-based position inside this slice."""
        if not (self.start <= pos1 <= self.end):
            raise IndexError(
                f"Position {self.chrom}:{pos1} outside slice {self.start}-{self.end}."
            )
        ch = self.sequence[pos1 - self.start]
        has_ins = ch in INSERTION_FLAG_LOWER
        return SiteCall(
            chrom=self.chrom,
            pos=pos1,
            code=ch,
            alleles=("N", "N")
            if strip_insertion_flag(ch) in ("I", "E", "L")
            else decode_consensus_base(ch),
            has_insertion=has_ins,
            insertion=self.insertions.get(pos1) if has_ins else None,
        )


def parse_fai(fai_path: Path) -> dict[str, FaiEntry]:
    """Parse a ``.fai`` file preserving contig order."""
    entries: dict[str, FaiEntry] = {}
    try:
        with reference_read(fai_path):
            text = fai_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WGSExtractError(f"Could not read FASTA index {fai_path}: {exc}") from exc
    for lineno, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) < 5:
            raise WGSExtractError(
                f"Malformed .fai index {fai_path} line {lineno}: expected 5 columns."
            )
        try:
            entry = FaiEntry(
                name=parts[0],
                length=int(parts[1]),
                offset=int(parts[2]),
                line_bases=int(parts[3]),
                line_bytes=int(parts[4]),
            )
        except ValueError as exc:
            raise WGSExtractError(
                f"Malformed .fai index {fai_path} line {lineno}: non-integer field."
            ) from exc
        if (
            entry.length < 0
            or entry.offset < 0
            or entry.line_bases <= 0
            or entry.line_bytes < entry.line_bases
        ):
            raise WGSExtractError(
                f"Malformed .fai index {fai_path} line {lineno}: invalid field bounds."
            )
        entries[entry.name] = entry
    return entries


class _GziIndex:
    """In-memory BGZF ``.gzi`` index for pure-Python random uncompressed reads."""

    def __init__(self, comp_offsets: list[int], uncomp_offsets: list[int]) -> None:
        self._comp = comp_offsets
        self._uncomp = uncomp_offsets

    @classmethod
    def load(cls, gzi_path: Path) -> _GziIndex:
        try:
            with reference_read(gzi_path):
                data = gzi_path.read_bytes()
        except OSError as exc:
            raise WGSExtractError(
                f"Could not read BGZF index {gzi_path}: {exc}"
            ) from exc
        if len(data) < 8:
            raise WGSExtractError(f"Truncated .gzi index: {gzi_path}")
        (count,) = struct.unpack_from("<Q", data, 0)
        expected_len = 8 + count * 16
        if len(data) < expected_len:
            raise WGSExtractError(
                f"Truncated .gzi index {gzi_path}: expected {expected_len} bytes, got {len(data)}."
            )
        comp = [0]
        uncomp = [0]
        for i in range(count):
            c_off, u_off = struct.unpack_from("<QQ", data, 8 + i * 16)
            if c_off == 0 and u_off == 0:
                continue
            if c_off <= comp[-1] or u_off <= uncomp[-1]:
                raise WGSExtractError(
                    f"Malformed .gzi index {gzi_path}: non-monotonic offsets at entry {i}."
                )
            comp.append(c_off)
            uncomp.append(u_off)
        return cls(comp, uncomp)

    def read_uncompressed(self, fh: BinaryIO, uncomp_offset: int, length: int) -> bytes:
        """Read ``length`` uncompressed bytes starting at ``uncomp_offset``."""
        if length <= 0:
            return b""
        idx = bisect_right(self._uncomp, uncomp_offset) - 1
        if idx < 0:
            idx = 0
        c_start = self._comp[idx]
        u_start = self._uncomp[idx]
        skip = uncomp_offset - u_start
        need = skip + length

        fh.seek(c_start)
        collected = bytearray()
        pending = b""
        eof = False

        while len(collected) < need:
            if not pending:
                chunk = fh.read(_GZI_READ_CHUNK)
                if not chunk:
                    eof = True
                    break
                pending = chunk
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            while True:
                try:
                    out = decomp.decompress(pending)
                except zlib.error as exc:
                    raise WGSExtractError(
                        f"BGZF decompression failed at offset {uncomp_offset}: {exc}"
                    ) from exc
                if out:
                    collected.extend(out)
                if decomp.eof:
                    pending = decomp.unused_data
                    break
                chunk = fh.read(_GZI_READ_CHUNK)
                if not chunk:
                    raise WGSExtractError(
                        f"Truncated BGZF block at uncompressed offset {uncomp_offset}."
                    )
                pending = chunk
            if eof:
                break

        if len(collected) < need:
            raise WGSExtractError(
                f"Unexpected EOF reading BGZF stream at uncompressed offset {uncomp_offset}."
            )
        return bytes(collected[skip : skip + length])


def _split_fai_contigs(
    entries: dict[str, FaiEntry],
) -> tuple[dict[str, FaiEntry], dict[tuple[str, int], FaiEntry]]:
    """Partition ``.fai`` entries into main reference contigs and insertion contigs."""
    main: dict[str, FaiEntry] = {}
    insertions: dict[tuple[str, int], FaiEntry] = {}
    known_names: set[str] = set()
    for name, entry in entries.items():
        anchor = parse_insertion_anchor(FastaHeader(name, {}), known_names)
        if anchor is not None:
            insertions[anchor] = entry
        else:
            base_chrom, _, _ = parse_region_spec(
                name, known_contigs=known_names, strict=False
            )
            known_names.add(base_chrom)
            known_names.add(name)
            main[name] = entry
    return main, insertions


class ConsensusFastaReader:
    """Indexed random-access and streaming reader for ``.cfa`` / ``.cfa.gz`` / ``.bfa``."""

    def __init__(self, path: str | Path, *, reference: bool = False) -> None:
        self.path = Path(path)
        self._sample = not reference
        if not self.path.is_file():
            raise WGSExtractError(f"Consensus FASTA not found: {self.path}")

        self._gzi_path = Path(f"{self.path}.gzi")
        self.is_binary = is_bfa_file(self.path, sample=self._sample)
        self._bfa_entries: dict[str, BfaContigIndex] = {}

        with (
            fasta_body_read(self.path, sample=self._sample),
            self.path.open("rb") as probe,
        ):
            self.compressed = probe.read(2) == b"\x1f\x8b"
            has_bgzf_index = False
            if self.is_binary and not self.compressed:
                self._bfa_entries = read_bfa_footer(probe)
            elif self.compressed and self._gzi_path.is_file():
                probe.seek(0)
                has_bgzf_index = is_bgzf_stream(probe)

        self.header = peek_cfa_header(self.path, sample=self._sample)
        self.metadata: dict[str, str] = (
            dict(self.header.modifiers) if self.header is not None else {}
        )

        self._fai_path = Path(f"{self.path}.fai")
        if self.is_binary:
            self.fai_entries = {
                name: FaiEntry(
                    name=name,
                    length=entry.length,
                    offset=entry.seq_offset,
                    line_bases=max(1, entry.length),
                    line_bytes=max(1, entry.length),
                )
                for name, entry in self._bfa_entries.items()
            }
        else:
            self.fai_entries = (
                parse_fai(self._fai_path) if self._fai_path.is_file() else {}
            )
        self.main_contigs, self.insertion_index = _split_fai_contigs(self.fai_entries)
        self._gzi = _GziIndex.load(self._gzi_path) if has_bgzf_index else None
        self._fh: BinaryIO | None = None

    def __enter__(self) -> ConsensusFastaReader:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None

    @property
    def indexed(self) -> bool:
        """Whether O(1) random-access indexes exist (``.fai``/``.gzi`` or ``.bfa`` footer)."""
        if self.is_binary:
            return bool(self._bfa_entries) and not self.compressed
        if not self.fai_entries:
            return False
        if self.compressed:
            return self._gzi is not None
        return True

    @property
    def sample(self) -> str:
        """Sample name from header ``[name=...]``, falling back to the file stem."""
        name = self.metadata.get("name", "").strip()
        if name:
            return name
        stem = self.path.name
        for suffix in (
            ".cfa.gz",
            ".cfa.bgz",
            ".cfa",
            ".bfa.gz",
            ".bfa.bgz",
            ".bfa",
        ):
            if stem.lower().endswith(suffix):
                return stem[: -len(suffix)]
        return input_stem(self.path)

    @property
    def reference_code(self) -> str | None:
        ref = self.metadata.get("reference", "").strip()
        return ref or None

    @property
    def contig_lengths(self) -> dict[str, int]:
        return {name: entry.length for name, entry in self.main_contigs.items()}

    @property
    def known_contig_lengths(self) -> dict[str, int]:
        """Contig lengths available without scanning the body: ``.fai``/``.bfa`` entries
        (even when a compressed cFASTA has no ``.gzi``), else the first FASTA
        header's ``LN`` tag when present."""
        if self.contig_lengths:
            return dict(self.contig_lengths)
        if self.header is not None:
            raw_ln = self.metadata.get("LN")
            if raw_ln:
                try:
                    return {self.header.name: int(raw_ln)}
                except ValueError:
                    pass
        return {}

    @property
    def build(self) -> str | None:
        lengths = self.known_contig_lengths
        if not lengths and self.header is not None:
            # Unindexed and without LN: the name alone may be an accession.
            lengths = {self.header.name: 0}
        return infer_cfasta_build(self.metadata, lengths or None)

    def resolve_contig(self, chrom: str) -> str | None:
        """Match a chromosome name (e.g. ``1`` / ``chr1``, ``MT`` / ``chrM``)."""
        if chrom in self.main_contigs:
            return chrom
        return match_chromosome_name(chrom, self.contig_lengths)

    def _require_indexed(self) -> None:
        if not self.indexed:
            missing = (
                f"{self.path.name}.fai and {self.path.name}.gzi"
                if self.compressed
                else f"{self.path.name}.fai"
            )
            raise WGSExtractError(
                f"{self.path.name} is not indexed for random access (missing {missing}). "
                f"Build indexes with 'samtools faidx {self.path.name}'."
            )

    def _read_uncompressed(self, offset: int, length: int) -> bytes:
        self._require_indexed()
        # An open handle does not keep a cloud placeholder from being evicted.
        with fasta_body_read(self.path, sample=self._sample):
            if self._fh is None:
                self._fh = self.path.open("rb")
            fh = self._fh
            if self._gzi is not None:
                return self._gzi.read_uncompressed(fh, offset, length)
            fh.seek(offset)
            data = fh.read(length)
        if len(data) < length:
            raise WGSExtractError(
                f"Unexpected EOF reading {self.path.name} at offset {offset}."
            )
        return data

    def fetch_binary_slice(self, entry: FaiEntry, start0: int, end0: int) -> np.ndarray:
        """Fetch 8-bit ``.bfa`` encoded ``uint8`` bases ``[start0, end0)`` from an indexed contig."""
        import numpy as np

        if start0 < 0 or end0 > entry.length or start0 > end0:
            raise WGSExtractError(
                f"Slice [{start0}, {end0}) out of bounds for contig '{entry.name}' "
                f"(length {entry.length})."
            )
        if start0 == end0:
            return np.empty(0, dtype=np.uint8)
        if self.is_binary:
            raw = self._read_uncompressed(entry.offset + start0, end0 - start0)
            return np.frombuffer(raw, dtype=np.uint8).copy()
        seq = self.fetch_raw_slice(entry, start0, end0)
        return encode_ascii_to_bfa(seq)

    def fetch_raw_slice(self, entry: FaiEntry, start0: int, end0: int) -> str:
        """Fetch raw case-preserving ASCII bases ``[start0, end0)`` from an indexed contig."""
        if start0 < 0 or end0 > entry.length or start0 > end0:
            raise WGSExtractError(
                f"Slice [{start0}, {end0}) out of bounds for contig '{entry.name}' "
                f"(length {entry.length})."
            )
        if start0 == end0:
            return ""
        if self.is_binary:
            raw = self._read_uncompressed(entry.offset + start0, end0 - start0)
            return decode_bfa_to_ascii(raw).decode("ascii")
        b_start = entry.byte_offset(start0)
        b_last = entry.byte_offset(end0 - 1)
        raw = self._read_uncompressed(b_start, b_last - b_start + 1)
        try:
            seq = raw.replace(b"\n", b"").replace(b"\r", b"").decode("ascii")
        except UnicodeDecodeError as exc:
            raise WGSExtractError(
                f"Non-ASCII sequence bytes on '{entry.name}' [{start0}, {end0}): "
                "the .fai index may be stale or corrupt."
            ) from exc
        if len(seq) != end0 - start0:
            raise WGSExtractError(
                f"Index mismatch on '{entry.name}' [{start0}, {end0}): "
                f"expected {end0 - start0} bases, read {len(seq)}."
            )
        return seq

    def fetch_header_for_entry(self, entry: FaiEntry) -> FastaHeader:
        """Read the header immediately preceding ``entry.offset``."""
        if self.is_binary:
            bfa_ent = self._bfa_entries.get(entry.name)
            if bfa_ent is None:
                return FastaHeader(entry.name, {})
            hlen_raw = self._read_uncompressed(bfa_ent.header_offset, 4)
            (hlen,) = struct.unpack("<I", hlen_raw)
            hdr_bytes = self._read_uncompressed(bfa_ent.header_offset + 4, hlen)
            return parse_fasta_header(hdr_bytes.decode("utf-8", errors="replace"))
        if entry.offset <= 0:
            return FastaHeader(entry.name, {})
        lookback = _HEADER_LOOKBACK
        max_lookback = min(entry.offset, 1 << 20)
        while True:
            start = max(0, entry.offset - lookback)
            raw = self._read_uncompressed(start, entry.offset - start)
            text = raw.decode("utf-8", errors="replace")
            # Find the last '>' that starts a line (at offset 0 or right after '\n').
            pos = text.rfind("\n>")
            if pos >= 0:
                header_line = text[pos + 1 :].splitlines()[0]
                return parse_fasta_header(header_line)
            if start == 0 and text.startswith(">"):
                header_line = text.splitlines()[0]
                return parse_fasta_header(header_line)
            if lookback >= max_lookback:
                raise WGSExtractError(
                    f"Could not locate FASTA header line preceding '{entry.name}' "
                    f"at offset {entry.offset}."
                )
            lookback = min(lookback * 2, max_lookback)

    def fetch_insertion(self, chrom: str, pos1: int) -> InsertionContig | None:
        """Fetch and validate the insertion contig anchored at ``(chrom, pos1)``."""
        resolved = self.resolve_contig(chrom)
        if resolved is None:
            return None
        entry = self.insertion_index.get((resolved, pos1))
        if entry is None:
            return None
        header = self.fetch_header_for_entry(entry)
        seq = self.fetch_raw_slice(entry, 0, entry.length)
        return build_insertion_contig(header, seq)

    def fetch_region(
        self,
        chrom: str,
        start1: int,
        end1: int | None = None,
        *,
        include_insertions: bool = True,
    ) -> RegionSlice:
        """Fetch 1-based inclusive region ``[start1, end1]`` with optional insertions."""
        self._require_indexed()
        resolved = self.resolve_contig(chrom)
        if resolved is None:
            raise WGSExtractError(
                f"Contig '{chrom}' not found in consensus FASTA {self.path.name}."
            )
        entry = self.main_contigs[resolved]
        hi = entry.length if end1 is None else min(end1, entry.length)
        if start1 < 1 or hi < start1:
            raise WGSExtractError(
                f"Invalid region {resolved}:{start1}-{hi} (contig length {entry.length})."
            )
        seq = self.fetch_raw_slice(entry, start1 - 1, hi)
        insertions: dict[int, InsertionContig] = {}
        if include_insertions and ("=" in seq or not seq.isupper()):
            for idx, ch in enumerate(seq):
                if ch in INSERTION_FLAG_LOWER:
                    anchor_pos = start1 + idx
                    ins = self.fetch_insertion(resolved, anchor_pos)
                    if ins is not None:
                        insertions[anchor_pos] = ins
        return RegionSlice(
            chrom=resolved,
            start=start1,
            end=hi,
            sequence=seq,
            insertions=insertions,
        )

    def site_call(
        self, chrom: str, pos1: int, *, include_insertion: bool = True
    ) -> SiteCall:
        """Fetch and decode a single 1-based site."""
        region = self.fetch_region(
            chrom, pos1, pos1, include_insertions=include_insertion
        )
        return region.site(pos1)

    def fetch_sites(
        self,
        sites: Sequence[tuple[str, int]],
        *,
        include_insertions: bool = True,
        merge_gap: int = _DEFAULT_MERGE_GAP,
        max_span: int = _DEFAULT_MAX_SPAN,
    ) -> dict[tuple[str, int], SiteCall]:
        """Batch-fetch many ``(chrom, pos1)`` sites by merging nearby windows.

        Keys in the returned dict match the caller's ``(chrom, pos1)`` tuples;
        sites whose contig is absent or position is out of bounds are omitted.
        """
        self._require_indexed()
        grouped: dict[str, list[tuple[int, tuple[str, int]]]] = {}
        contig_cache: dict[str, str | None] = {}
        for key in sites:
            chrom, pos1 = key
            if pos1 < 1:
                continue
            if chrom not in contig_cache:
                contig_cache[chrom] = self.resolve_contig(chrom)
            resolved = contig_cache[chrom]
            if resolved is None:
                continue
            entry = self.main_contigs[resolved]
            if pos1 > entry.length:
                continue
            grouped.setdefault(resolved, []).append((pos1, key))

        results: dict[tuple[str, int], SiteCall] = {}
        for resolved, items in grouped.items():
            items.sort(key=lambda item: item[0])
            win_start = items[0][0]
            win_end = win_start
            window: list[tuple[int, tuple[str, int]]] = []
            for pos1, orig_key in items:
                if window and (
                    pos1 - win_end > merge_gap or pos1 - win_start >= max_span
                ):
                    self._fill_window(
                        resolved,
                        win_start,
                        win_end,
                        window,
                        results,
                        include_insertions,
                    )
                    win_start = pos1
                    window = []
                win_end = pos1
                window.append((pos1, orig_key))
            if window:
                self._fill_window(
                    resolved, win_start, win_end, window, results, include_insertions
                )
        return results

    def _fill_window(
        self,
        resolved: str,
        win_start: int,
        win_end: int,
        window: list[tuple[int, tuple[str, int]]],
        results: dict[tuple[str, int], SiteCall],
        include_insertions: bool,
    ) -> None:
        entry = self.main_contigs[resolved]
        seq = self.fetch_raw_slice(entry, win_start - 1, win_end)
        for pos1, orig_key in window:
            ch = seq[pos1 - win_start]
            has_ins = ch in INSERTION_FLAG_LOWER
            ins = (
                self.fetch_insertion(resolved, pos1)
                if has_ins and include_insertions
                else None
            )
            results[orig_key] = SiteCall(
                chrom=resolved,
                pos=pos1,
                code=ch,
                alleles=("N", "N")
                if strip_insertion_flag(ch) in ("I", "E", "L")
                else decode_consensus_base(ch),
                has_insertion=has_ins,
                insertion=ins,
            )

    def iter_contigs(
        self,
    ) -> Iterator[tuple[FastaHeader, str, dict[int, InsertionContig]]]:
        """Stream all main contigs with their headers and anchored insertion contigs.

        Works on both indexed and unindexed ``.cfa`` / ``.cfa.gz`` / ``.bfa`` files.
        """
        known = set(self.main_contigs)
        insertions, _meta, _headers = scan_insertions_and_metadata(
            str(self.path), known, sample=self._sample
        )
        known.update(h.name for h in _headers)
        by_chrom: dict[str, dict[int, InsertionContig]] = {}
        for (chrom, pos1), contig in insertions.items():
            by_chrom.setdefault(chrom, {})[pos1] = contig
        for header, seq in iter_main_sequences(
            str(self.path), known, sample=self._sample
        ):
            base_chrom, _, _ = parse_region_spec(
                header.name, known_contigs=known, strict=False
            )
            yield header, seq, by_chrom.get(header.name) or by_chrom.get(base_chrom, {})

    def iter_binary_contigs(
        self,
    ) -> Iterator[tuple[FastaHeader, np.ndarray, dict[int, InsertionContig]]]:
        """Stream all main contigs as 8-bit ``.bfa`` ``uint8`` arrays."""
        import numpy as np

        if self.is_binary:
            known = set(self.main_contigs)
            insertions, _meta, _headers = scan_insertions_and_metadata(
                str(self.path), known, sample=self._sample
            )
            known.update(h.name for h in _headers)
            by_chrom: dict[str, dict[int, InsertionContig]] = {}
            for (chrom, pos1), contig in insertions.items():
                by_chrom.setdefault(chrom, {})[pos1] = contig
            for header, seq_bytes in iter_bfa_file(self.path, sample=self._sample):
                if parse_insertion_anchor(header, known) is None:
                    base_chrom, _, _ = parse_region_spec(
                        header.name, known_contigs=known, strict=False
                    )
                    yield (
                        header,
                        np.frombuffer(seq_bytes, dtype=np.uint8),
                        by_chrom.get(header.name) or by_chrom.get(base_chrom, {}),
                    )
            return
        for header, seq_str, ins_map in self.iter_contigs():
            yield header, encode_ascii_to_bfa(seq_str), ins_map
