"""What a BAM, CRAM, VCF or BCF says about itself: its header's assembly
and samples, and whether its index is ready (#1182). Nothing here runs a
tool; headers and indexes are read directly, and only as far as needed."""

from __future__ import annotations

import functools
import gzip
import io
import logging
import os
import re
import struct
import zlib
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal

from wgsextract_cli.core.output_schema import Constraints
from wgsextract_cli.core.paths import dataless_read_refused

GENOMIC_KINDS = frozenset({"bam", "cram", "vcf", "bcf"})
IndexState = Literal["ready", "missing", "stale", "mismatched"]
_HEADER_LIMIT = 64 << 20
# A VCF may declare a contig without its length (bcftools adds such lines).
_CONTIG_ID = re.compile(r"^##contig=<ID=([^,>]+)", re.MULTILINE)


@dataclass
class ArtifactIndex:
    path: str | None
    state: Annotated[
        IndexState,
        Constraints(
            description="ready; missing; stale (older than the file and pointing "
            "at blocks it no longer has); mismatched (another file's index)."
        ),
    ]


class HeaderLimit(ValueError):
    """The bounded header read ran out of budget."""


class _Budget(io.RawIOBase):
    """Reads at most ``remaining`` raw bytes, so a damaged gzip member header
    (an unterminated name or comment) can't make a header read scan a genome."""

    def __init__(
        self, raw: BinaryIO, remaining: int, *, raise_on_limit: bool = False
    ) -> None:
        self._raw = raw
        self._remaining = remaining
        self._raise_on_limit = raise_on_limit

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: memoryview) -> int:  # type: ignore[override]
        if buffer and self._remaining == 0 and self._raise_on_limit:
            raise HeaderLimit
        size = min(len(buffer), self._remaining)
        data = self._raw.read(size) if size else b""
        buffer[: len(data)] = data
        self._remaining -= len(data)
        return len(data)


def _raw_budget(limit: int) -> int:
    # Compression can expand incompressible text slightly; allow that plus slack.
    return limit + limit // 8 + (1 << 20)


def _gzip_reader(
    file: BinaryIO, limit: int, *, raise_on_limit: bool = False
) -> gzip.GzipFile:
    return gzip.GzipFile(
        fileobj=io.BufferedReader(
            _Budget(file, _raw_budget(limit), raise_on_limit=raise_on_limit)
        ),
        mode="rb",
    )


def _packed_record_stream(
    file: BinaryIO,
    magic: bytes,
    *,
    limit: int,
    allow_raw: bool = False,
    bam_sequences: bool = False,
) -> str | None:
    text_limit = limit - len(magic) - 4 if bam_sequences else limit
    if text_limit < 0:
        raise HeaderLimit
    if file.seekable():
        file.seek(0)
    raw = False
    if allow_raw:
        raw = file.read(len(magic)) == magic
        if file.seekable():
            file.seek(0)
    cm: AbstractContextManager[Any] = (
        nullcontext(file) if raw else _gzip_reader(file, limit, raise_on_limit=True)
    )
    with cm as stream:
        if stream.read(len(magic)) != magic:
            return None
        (length,) = struct.unpack("<i", stream.read(4))
        if length < 0:
            return None
        if length > text_limit:
            raise HeaderLimit
        header: bytes = stream.read(length)
        if len(header) != length:
            return None
        text = header.decode("utf-8", "replace").rstrip("\0")
        if bam_sequences:
            from wgsextract_cli.core.ref_library.assets import header_sequences

            if not header_sequences(text):
                return _bam_sequence_header(stream, text, text_limit - length)
        return text


def _bam_sequence_header(stream: BinaryIO, text: str, remaining: int) -> str | None:
    # The binary dictionary shares the budget with the BAM magic and text.
    if remaining < 4:
        raise HeaderLimit
    (count,) = struct.unpack("<i", stream.read(4))
    remaining -= 4
    # Each entry needs two int32s and at least a one-byte name plus NUL.
    if count < 0:
        return None
    if count > remaining // 10:
        raise HeaderLimit
    with io.StringIO() as header:
        header.write(text)
        if count and text and not text.endswith("\n"):
            header.write("\n")
        for _ in range(count):
            if remaining < 10:
                raise HeaderLimit
            (name_size,) = struct.unpack("<i", stream.read(4))
            if name_size < 2:
                return None
            if name_size > remaining - 8:
                raise HeaderLimit
            name = stream.read(name_size)
            if len(name) != name_size or not name.endswith(b"\0"):
                return None
            contig = name[:-1].decode("ascii")
            (length,) = struct.unpack("<i", stream.read(4))
            if not contig.isprintable() or " " in contig or length <= 0:
                return None
            header.write(f"@SQ\tSN:{contig}\tLN:{length}\n")
            remaining -= name_size + 8
        return header.getvalue()


def _packed_record(
    path: Path,
    magic: bytes,
    *,
    limit: int,
    allow_raw: bool = False,
    bam_sequences: bool = False,
) -> str | None:
    with path.open("rb") as file:
        return _packed_record_stream(
            file, magic, limit=limit, allow_raw=allow_raw, bam_sequences=bam_sequences
        )


def _read_text_lines(binary: BinaryIO | gzip.GzipFile, limit: int) -> str | None:
    wrapper = io.TextIOWrapper(binary, encoding="utf-8", errors="replace")
    try:
        return _header_lines(wrapper, limit)
    finally:
        wrapper.detach()


def _text_header_stream(file: BinaryIO, limit: int) -> str | None:
    if file.seekable():
        file.seek(0)
    gzipped = file.read(2) == b"\x1f\x8b"
    if file.seekable():
        file.seek(0)
    if gzipped:
        with _gzip_reader(file, limit) as unzipped:
            return _read_text_lines(unzipped, limit)
    return _read_text_lines(file, limit)


def _text_header(path: Path, limit: int) -> str | None:
    with path.open("rb") as file:
        return _text_header_stream(file, limit)


def _header_lines(stream: io.TextIOWrapper, limit: int) -> str | None:
    lines: list[str] = []
    size = 0
    while line := stream.readline(limit - size + 1):
        size += len(line)
        if size > limit:
            raise HeaderLimit
        if not line.startswith("#"):
            break
        lines.append(line)
        if line.startswith("#CHROM"):
            break
    return "".join(lines) or None


def read_header_stream(
    stream: BinaryIO, kind: str, *, limit: int = _HEADER_LIMIT
) -> str | None:
    """The header of a BAM, BCF, VCF or plain/gzipped raw kit read from an
    already-open stream without reopening its path."""
    try:
        if kind == "bam":
            return _packed_record_stream(stream, b"BAM\x01", limit=limit)
        if kind == "bcf":
            return _packed_record_stream(
                stream, b"BCF\x02\x02", limit=limit, allow_raw=True
            )
        if kind in {"vcf", "raw"}:
            return _text_header_stream(stream, limit)
    except (OSError, EOFError, ValueError, struct.error, zlib.error) as error:
        if dataless_read_refused(error):
            raise
        logging.debug("Unreadable header in stream", exc_info=True)
    return None


def read_header(
    path: str | os.PathLike[str],
    kind: str,
    *,
    limit: int = _HEADER_LIMIT,
    bam_sequences: bool = False,
    raise_on_limit: bool = False,
) -> str | None:
    """Read a bounded header, or return None when it can't be read here.

    With bam_sequences, fill in missing BAM @SQ lines from the binary dictionary
    within the same decompressed byte budget. For BAM budget exhaustion,
    raise_on_limit propagates HeaderLimit instead of returning None.
    """
    file = Path(path)
    try:
        if kind == "bam":
            return _packed_record(
                file, b"BAM\x01", limit=limit, bam_sequences=bam_sequences
            )
        if kind == "bcf":
            return _packed_record(file, b"BCF\x02\x02", limit=limit, allow_raw=True)
        if kind in {"vcf", "raw"}:
            return _text_header(file, limit)
    except (OSError, EOFError, ValueError, struct.error, zlib.error) as error:
        if dataless_read_refused(error) or (
            raise_on_limit and isinstance(error, HeaderLimit)
        ):
            raise
        logging.debug(f"Unreadable header in {file}", exc_info=True)
    return None


def header_lengths(header: str) -> dict[str, int]:
    from wgsextract_cli.core.ref_library.resolver import header_contig_lengths

    return header_contig_lengths(header)


def header_samples(header: str, kind: str) -> list[str]:
    if kind in ("bam", "cram"):
        from wgsextract_cli.core.alignment.metadata import read_group_samples

        return sorted(read_group_samples(header))
    from wgsextract_cli.core.vcf_samples import header_samples as vcf_header_samples

    return vcf_header_samples(header)


def alignment_samples_complete(header: str) -> bool:
    """Whether all read groups have an SM tag; independent of the known names."""
    from wgsextract_cli.core.alignment.metadata import read_groups

    groups = read_groups(header)
    return bool(groups) and all(group.get("SM", "").strip() for group in groups)


def alignment_samples(path: Path, *, require_complete: bool = True) -> list[str] | None:
    """Read alignment SMs offline. Whole-file evidence needs every group named."""
    from wgsextract_cli.core.alignment.metadata import read_groups

    if not path.is_file():
        return None
    kind = path.suffix.casefold()[1:]
    if kind == "cram":
        from wgsextract_cli.core.alignment.cram_header import read_cram_header

        header = read_cram_header(path)
    else:
        header = read_header(path, kind)
    if header is None:
        return None
    groups = read_groups(header)
    if require_complete and any(not group.get("SM") for group in groups):
        return []
    return sorted({group["SM"] for group in groups if group.get("SM")})


def assembly_of(lengths: Mapping[str, int]) -> str | None:
    from wgsextract_cli.core.builds import build_from_chr1_length

    return build_from_chr1_length(dict(lengths))


def candidate_index_paths(path: str | os.PathLike[str], kind: str) -> tuple[Path, ...]:
    """Candidate index paths a reader may probe, in htslib's order."""
    file = Path(path)
    if kind == "dfasta":
        candidates = [Path(f"{file}.fai")]
        if file.name.lower().endswith((".gz", ".bgz")):
            candidates.append(Path(f"{file}.gzi"))
        return tuple(candidates)
    own = {"bam": ".bai", "cram": ".crai", "vcf": ".tbi"}.get(kind)
    found: list[Path] = []
    seen: set[str] = set()
    for suffix in (".csi", *([own] if own else [])):
        for candidate in (Path(f"{file}{suffix}"), file.with_suffix(suffix)):
            key = str(candidate)
            if candidate != file and key not in seen:
                seen.add(key)
                found.append(candidate)
    return tuple(found)


def index_paths(path: str | os.PathLike[str], kind: str) -> list[str]:
    """Every index a reader may use, in htslib's order: a CSI before the
    format's own (.bai, .crai or .tbi), each as ``<file><ext>`` or with the
    file's extension replaced. One this run may not read (a link out of a
    server job's folders, see :mod:`read_scope`) is neither inspected nor
    listed."""
    from wgsextract_cli.core import read_scope

    file = Path(path)
    if kind == "dfasta":
        candidate = Path(f"{file}.fai")
        if read_scope.may_follow(candidate) and candidate.is_file():
            return [str(candidate)]
        return []
    found: list[str] = []
    for candidate in candidate_index_paths(file, kind):
        if read_scope.may_follow(candidate) and candidate.is_file():
            found.append(str(candidate))
    return found


@dataclass
class _IndexContents:
    count: int
    names: list[str] | None  # TBI and VCF CSI store them; BAI doesn't
    offsets: list[int]  # file offsets of the BGZF blocks its chunks point at


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data, self.at = data, 0

    def take(self, fmt: str) -> tuple[int, ...]:
        values = struct.unpack_from(fmt, self.data, self.at)
        self.at += struct.calcsize(fmt)
        return values

    def count(self, size: int = 1) -> int:
        """A count of items of ``size`` bytes that follow; a negative one, or
        more than the index holds, is a damaged or crafted index."""
        (value,) = self.take("<i")
        if value < 0 or self.at + value * size > len(self.data):
            raise ValueError(f"index count {value} out of bounds")
        return value

    def section(self, length: int) -> bytes:
        raw = self.data[self.at : self.at + length]
        self.at += length
        return raw

    def bins(self, count: int, csi: bool, pseudo: int, offsets: set[int]) -> None:
        for _ in range(count):
            # A bin is at least its id and chunk count (and a CSI's loffset).
            for _ in range(self.count(16 if csi else 8)):
                (bin_id,) = self.take("<I")
                if csi:
                    self.take("<Q")  # loffset
                chunks = self.take(f"<{2 * self.count(16)}Q")
                if bin_id != pseudo:  # its "chunks" are read counts
                    offsets.update(v >> 16 for v in chunks)
            if not csi:
                self.section(8 * self.count(8))


def _names(raw: bytes) -> list[str]:
    return [n.decode() for n in raw.split(b"\0") if n]


class IndexProbeLimit(Exception):
    """A bounded inspection cannot classify this sidecar."""


def _index_data(index: Path, max_bytes: int | None, *, compressed: bool) -> bytes:
    if max_bytes is None:
        return gzip.decompress(index.read_bytes()) if compressed else index.read_bytes()
    opener = gzip.open if compressed else open
    with opener(index, "rb") as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise IndexProbeLimit
    return data


def _index_contents(index: Path, max_bytes: int | None) -> _IndexContents | None:
    """What a BAI, TBI or CSI records; None for another format (CRAI)."""
    with index.open("rb") as stream:
        compressed = stream.read(4) != b"BAI\x01"
    data = _index_data(index, max_bytes, compressed=compressed)
    reader = _Reader(data)
    magic = data[:4]
    reader.at = 4
    offsets: set[int] = set()
    names: list[str] | None = None
    # Every count and length is checked against what follows it.
    if magic == b"BAI\x01":
        count = reader.count(8)  # a reference is at least two counts
        reader.bins(count, False, 37450, offsets)
    elif magic == b"TBI\x01":
        count = reader.count(8)
        reader.take("<6i")  # format, columns, meta character, skipped lines
        names = _names(reader.section(reader.count()))
        reader.bins(count, False, 37450, offsets)
    elif magic == b"CSI\x01":
        _shift, depth = reader.take("<2i")
        if not 0 <= depth <= 64:  # the pseudo-bin's number grows as 8**depth
            raise ValueError(f"CSI depth {depth} out of bounds")
        aux = _Reader(reader.section(reader.count()))
        if len(aux.data) >= 28:
            aux.at = 24
            names = _names(aux.section(aux.count()))
        count = reader.count(4)
        reader.bins(count, True, ((1 << (3 * depth + 3)) - 1) // 7 + 1, offsets)
    else:
        return None
    return _IndexContents(count, names, sorted(offsets))


def _blocks_exist(file: Path, offsets: Sequence[int], sample: int = 64) -> bool:
    """Whether the BGZF blocks an index points at are in ``file`` (a sample
    spread over it, and the last): an index of another version of the file
    points into other blocks, or past its end."""
    size = file.stat().st_size
    step = max(1, len(offsets) // sample)
    with file.open("rb") as stream:
        for offset in sorted({*offsets[::step], *offsets[-1:]}):
            if offset == size:
                continue
            stream.seek(offset)
            if offset > size or stream.read(4) != b"\x1f\x8b\x08\x04":
                return False
    return True


def index_state(
    path: str | os.PathLike[str],
    kind: str,
    header: str | None,
    *,
    max_bytes: int | None = None,
) -> ArtifactIndex | None:
    """The state of a file's indexes; None for a file that can't have one
    (an uncompressed VCF). Each index a reader may pick is checked, and the
    first that is unusable is reported; else the one htslib picks.

    ``stale``: older than the file, and pointing at blocks the file no longer
    has. An older index whose blocks are all there is the file's own:
    downloads and copies often leave the index the older file. ``mismatched``:
    another sequence dictionary, blocks that aren't the file's though the
    index is newer, or an unreadable index. Without a size limit only the
    CRAI's presence is checked, as in manifest generation. Bounded callers
    get a checked CRAI and ``IndexProbeLimit`` for oversized index metadata."""
    file = Path(path)
    if kind == "vcf" and not file.name.lower().endswith((".gz", ".bgz")):
        return None
    found = index_paths(file, kind)
    if not found:
        return ArtifactIndex(None, "missing")
    for index in found:
        state = _index_file_state(file, Path(index), kind, header, max_bytes)
        if state != "ready":
            return ArtifactIndex(index, state)
    return ArtifactIndex(found[0], "ready")


def _index_file_state(
    file: Path, index: Path, kind: str, header: str | None, max_bytes: int | None
) -> IndexState:
    if index.suffix == ".crai" and max_bytes is None:
        return "ready"
    try:
        older = index.stat().st_mtime_ns < file.stat().st_mtime_ns
        if index.suffix == ".crai":
            return _crai_state(file, index, older, max_bytes)
        contents = _index_contents(index, max_bytes)
        if contents is None:
            return "mismatched"
        blocks = _blocks_exist(file, contents.offsets)
    except (OSError, EOFError, ValueError, struct.error, zlib.error):
        return "mismatched"
    if header is not None:
        # Every contig the header declares, with or without a length (bcftools
        # writes ##contig=<ID=chrM> for one it met without a header line).
        declared = set(header_lengths(header)) | set(_CONTIG_ID.findall(header))
        # A BAI/CSI of a BAM, or a BCF's CSI, counts every header contig.
        if kind in ("bam", "cram", "bcf") and contents.count != len(declared):
            return "mismatched"
        names = set(contents.names or ())
        if declared and not names <= declared:
            return "mismatched"
    if not blocks:
        return "stale" if older else "mismatched"
    return "ready"


def _crai_state(
    file: Path, index: Path, older: bool, max_bytes: int | None
) -> IndexState:
    with index.open("rb") as stream:
        compressed = stream.read(2) == b"\x1f\x8b"
    end = file.stat().st_size
    data = _index_data(index, max_bytes, compressed=compressed)
    if not compressed and not data:
        return "mismatched"
    for row in data.splitlines():
        _, _, _, container, offset, length = map(int, row.split())
        if min(container, offset, length) < 0:
            return "mismatched"
        if container + offset + length > end:
            return "stale" if older else "mismatched"
    return "ready"


@dataclass
class FileFacts:
    # The header's contig lengths, not its text: headers can be large, and
    # these facts are cached.
    lengths: dict[str, int]
    assembly: str | None
    samples: list[str]
    index: ArtifactIndex | None


def file_facts(path: str, kind: str) -> FileFacts:
    """A file's facts, read once per version of it and its index (a
    consumer's check and the manifest both need them)."""
    try:
        info = os.stat(path)
        indexes = tuple((i, os.stat(i).st_mtime_ns) for i in index_paths(path, kind))
    except OSError:
        return _read_facts(path, kind)
    return _cached_facts(path, kind, info.st_mtime_ns, info.st_size, indexes)


@functools.lru_cache(maxsize=64)
def _cached_facts(path: str, kind: str, *_version: object) -> FileFacts:
    return _read_facts(path, kind)


def _read_facts(path: str, kind: str) -> FileFacts:
    header = read_header(path, kind)
    lengths = header_lengths(header) if header else {}
    return FileFacts(
        lengths,
        assembly_of(lengths) if lengths else None,
        header_samples(header, kind) if header else [],
        index_state(path, kind, header),
    )
