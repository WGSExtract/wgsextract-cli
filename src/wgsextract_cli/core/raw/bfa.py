"""Binary Consensus FASTA (``.bfa``) 8-bit encoding, container I/O, and vectorized IBS LUTs.

Implements the 8-bit binary consensus FASTA encoding from the cFASTA specification:

- Bit 7 (``0x80``): alphabetic case / insertion anchor (``0`` = upper, ``1`` = lower; ``=`` is lowercase ``-``)
- Bit 6 (``0x40``): IEL microarray indel flag (``0`` = normal, ``1`` = I/E/L special, ignores bits 3-0)
- Bits 5-4 (``0x30``):
  - ``00`` (``0x00``): normal diploid/haploid base (or ``I`` = ``II`` when bit 6 = 1)
  - ``01`` (``0x10``): ``N`` = unread/aNy (or ``L`` = ``DI`` when bit 6 = 1)
  - ``10`` (``0x20``): single delete ``B/D/H/V`` (ignores bits 1-0; or ``E`` = ``DD`` when bit 6 = 1)
  - ``11`` (``0x30``): double delete ``-`` / ``=`` (ignores bits 3-0)
- Bits 3-2 (``0x0C``): left allele (``00``=A, ``01``=C, ``10``=G, ``11``=T)
- Bits 1-0 (``0x03``): right allele (``00``=A, ``01``=C, ``10``=G, ``11``=T), with left <= right

The ``.bfa`` container format is both streamable (for machine-to-machine piping)
and seekable (via an optional trailing ``BFAI`` contig index footer on regular files):

- Header: ``b"BFA\\x01"`` (4 bytes) + ``flags: uint32`` (4 bytes, little-endian)
- Contig records (repeated until ``header_len == 0``):
  - ``header_len: uint32`` (0 signals end of stream)
  - ``header_utf8: bytes[header_len]`` (FASTA header line without leading ``>`` or newline)
  - ``seq_len: uint64``
  - ``seq_bytes: bytes[seq_len]`` (raw 8-bit encoded consensus bases)
- Optional seekable footer (written after ``header_len == 0`` when output is seekable):
  - ``n_contigs: uint32``
  - Repeated ``n_contigs`` times:
    ``name_len: uint16``, ``name_utf8``, ``header_offset: uint64``, ``seq_offset: uint64``, ``seq_len: uint64``
  - ``footer_start: uint64`` + ``b"BFAI"`` (4 bytes)
"""

from __future__ import annotations

import gzip
import io
import struct
import zlib
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO

from wgsextract_cli.core.online_only import fasta_body_read
from wgsextract_cli.core.paths import dataless_read_refused
from wgsextract_cli.core.utils import WGSExtractError

from .consensus_codes import FastaHeader, parse_fasta_header

if TYPE_CHECKING:
    import numpy as np

BFA_MAGIC = b"BFA\x01"
BFA_FOOTER_MAGIC = b"BFAI"
BFA_SUFFIXES: tuple[str, ...] = (".bfa", ".bfa.gz", ".bfa.bgz")

# Bit masks matching the specification
BFA_FLAG_INSERTION = 0x80
BFA_FLAG_IEL = 0x40
BFA_TYPE_MASK = 0x30
BFA_TYPE_NORMAL = 0x00
BFA_TYPE_ANY = 0x10
BFA_TYPE_SINGLE_DEL = 0x20
BFA_TYPE_DOUBLE_DEL = 0x30
BFA_BASE_MASK = 0x7F

# Canonical 8-bit codes (uppercase / no insertion flag)
BFA_A = 0x00  # 0000 00 00
BFA_M = 0x01  # 0000 00 01 (AC)
BFA_R = 0x02  # 0000 00 10 (AG)
BFA_W = 0x03  # 0000 00 11 (AT)
BFA_C = 0x05  # 0000 01 01 (CC)
BFA_S = 0x06  # 0000 01 10 (CG)
BFA_Y = 0x07  # 0000 01 11 (CT)
BFA_G = 0x0A  # 0000 10 10 (GG)
BFA_K = 0x0B  # 0000 10 11 (GT)
BFA_T = 0x0F  # 0000 11 11 (TT)

BFA_N = 0x10  # 0001 00 00 (NN / unread)

BFA_B = 0x20  # 0010 00 00 (-A)
BFA_D = 0x24  # 0010 01 00 (-C)
BFA_H = 0x28  # 0010 10 00 (-G)
BFA_V = 0x2C  # 0010 11 00 (-T)

BFA_DEL = 0x30  # 0011 00 00 (--)
BFA_DEL_INS = BFA_DEL | BFA_FLAG_INSERTION  # 1011 00 00 ('=')

BFA_I = 0x40  # 0100 00 00 (II)
BFA_L = 0x50  # 0101 00 00 (DI)
BFA_E = 0x60  # 0110 00 00 (DD)

# IBS classification values for BFA_IBS_LUT
IBS_BOTH_UNREAD = 0
IBS_ONLY_FILE1 = 1
IBS_ONLY_FILE2 = 2
IBS_EXACT = 3  # IBS2
IBS_PARTIAL = 4  # IBS1 (shares 1 allele)
IBS_MISMATCH = 5  # IBS0 (0 shared alleles)

_UPPER_CHAR_TO_BFA: dict[str, int] = {
    "A": BFA_A,
    "C": BFA_C,
    "G": BFA_G,
    "T": BFA_T,
    "U": BFA_T,
    "M": BFA_M,
    "R": BFA_R,
    "W": BFA_W,
    "S": BFA_S,
    "Y": BFA_Y,
    "K": BFA_K,
    "B": BFA_B,
    "D": BFA_D,
    "H": BFA_H,
    "V": BFA_V,
    "N": BFA_N,
    "-": BFA_DEL,
    "I": BFA_I,
    "L": BFA_L,
    "E": BFA_E,
}

_BFA_TO_UPPER_CHAR: dict[int, str] = {
    BFA_A: "A",
    BFA_C: "C",
    BFA_G: "G",
    BFA_T: "T",
    BFA_M: "M",
    BFA_R: "R",
    BFA_W: "W",
    BFA_S: "S",
    BFA_Y: "Y",
    BFA_K: "K",
    BFA_B: "B",
    BFA_D: "D",
    BFA_H: "H",
    BFA_V: "V",
    BFA_N: "N",
    BFA_DEL: "-",
    BFA_I: "I",
    BFA_L: "L",
    BFA_E: "E",
}


def encode_char_to_bfa(ch: str) -> int:
    """Encode a single cFASTA ASCII character into its 8-bit ``.bfa`` byte."""
    if ch == "=":
        return BFA_DEL_INS
    if ch == "-":
        return BFA_DEL
    upper = ch.upper()
    code = _UPPER_CHAR_TO_BFA.get(upper)
    if code is None:
        return BFA_N
    if ch != upper:
        return code | BFA_FLAG_INSERTION
    return code


def decode_bfa_to_char(byte_val: int) -> str:
    """Decode one 8-bit ``.bfa`` byte into its cFASTA ASCII character."""
    is_lower = bool(byte_val & BFA_FLAG_INSERTION)
    is_iel = bool(byte_val & BFA_FLAG_IEL)
    btype = byte_val & BFA_TYPE_MASK

    if is_iel:
        if btype == BFA_TYPE_NORMAL:
            ch = "I"
        elif btype == BFA_TYPE_ANY:
            ch = "L"
        elif btype == BFA_TYPE_SINGLE_DEL:
            ch = "E"
        else:
            ch = "N"
        return ch.lower() if is_lower else ch

    if btype == BFA_TYPE_DOUBLE_DEL:
        return "=" if is_lower else "-"
    if btype == BFA_TYPE_ANY:
        return "n" if is_lower else "N"
    if btype == BFA_TYPE_SINGLE_DEL:
        left = (byte_val >> 2) & 0x03
        ch = ("B", "D", "H", "V")[left]
        return ch.lower() if is_lower else ch

    # Normal ACGT / RYSWKM
    left = (byte_val >> 2) & 0x03
    right = byte_val & 0x03
    if left > right:
        left, right = right, left
    canon = (left << 2) | right
    ch = _BFA_TO_UPPER_CHAR.get(canon, "N")
    return ch.lower() if is_lower else ch


def _bfa_allele_pair(byte_val: int) -> tuple[str, str] | None:
    """Return canonical sorted allele pair for IBS classification, or None if unread."""
    is_iel = bool(byte_val & BFA_FLAG_IEL)
    btype = byte_val & BFA_TYPE_MASK
    if is_iel:
        if btype == BFA_TYPE_NORMAL:
            return ("I", "I")
        if btype == BFA_TYPE_ANY:
            return ("D", "I")
        if btype == BFA_TYPE_SINGLE_DEL:
            return ("D", "D")
        return None
    if btype == BFA_TYPE_ANY:
        return None
    if btype == BFA_TYPE_DOUBLE_DEL:
        return ("-", "-")
    bases = ("A", "C", "G", "T")
    if btype == BFA_TYPE_SINGLE_DEL:
        return ("-", bases[(byte_val >> 2) & 0x03])
    left = (byte_val >> 2) & 0x03
    right = byte_val & 0x03
    if left > right:
        left, right = right, left
    return (bases[left], bases[right])


@cache
def ascii_to_bfa_lut() -> np.ndarray:
    """256-entry ``uint8`` LUT mapping ASCII byte -> 8-bit ``.bfa`` byte."""
    import numpy as np

    lut = np.full(256, BFA_N, dtype=np.uint8)
    for b in range(128):
        lut[b] = encode_char_to_bfa(chr(b))
    return lut


@cache
def bfa_to_ascii_lut() -> np.ndarray:
    """256-entry ``uint8`` LUT mapping 8-bit ``.bfa`` byte -> ASCII byte."""
    import numpy as np

    lut = np.empty(256, dtype=np.uint8)
    for b in range(256):
        lut[b] = ord(decode_bfa_to_char(b))
    return lut


@cache
def bfa_ibs_lut() -> np.ndarray:
    """256x256 ``uint8`` LUT classifying any pair of ``.bfa`` bytes into IBS status.

    Values: ``IBS_BOTH_UNREAD`` (0), ``IBS_ONLY_FILE1`` (1), ``IBS_ONLY_FILE2`` (2),
    ``IBS_EXACT`` (3), ``IBS_PARTIAL`` (4), ``IBS_MISMATCH`` (5).
    """
    import numpy as np

    lut = np.empty((256, 256), dtype=np.uint8)
    pairs = [_bfa_allele_pair(b) for b in range(256)]
    for i in range(256):
        p1 = pairs[i]
        for j in range(256):
            p2 = pairs[j]
            if p1 is None and p2 is None:
                lut[i, j] = IBS_BOTH_UNREAD
            elif p1 is None:
                lut[i, j] = IBS_ONLY_FILE2
            elif p2 is None:
                lut[i, j] = IBS_ONLY_FILE1
            elif p1 == p2:
                lut[i, j] = IBS_EXACT
            elif p1[0] == p2[0] or p1[0] == p2[1] or p1[1] == p2[0] or p1[1] == p2[1]:
                lut[i, j] = IBS_PARTIAL
            else:
                lut[i, j] = IBS_MISMATCH
    return lut


def encode_ascii_to_bfa(seq: bytes | bytearray | memoryview | str) -> np.ndarray:
    """Vectorized conversion of ASCII cFASTA sequence to 8-bit ``.bfa`` ``uint8`` array."""
    import numpy as np

    raw = seq.encode("ascii") if isinstance(seq, str) else seq
    arr = np.frombuffer(raw, dtype=np.uint8)
    return ascii_to_bfa_lut()[arr]


def decode_bfa_to_ascii(arr: bytes | bytearray | memoryview | np.ndarray) -> bytes:
    """Vectorized conversion of 8-bit ``.bfa`` bytes/array back to ASCII cFASTA bytes."""
    import numpy as np

    u8 = np.frombuffer(arr, dtype=np.uint8) if not isinstance(arr, np.ndarray) else arr
    return bytes(bfa_to_ascii_lut()[u8].tobytes())


def is_bfa_path(path: str | Path) -> bool:
    """Whether ``path`` carries a binary consensus FASTA suffix."""
    return str(path).lower().endswith(BFA_SUFFIXES)


def is_bfa_magic(magic: bytes) -> bool:
    """Whether leading 4 bytes match the ``.bfa`` container magic."""
    return len(magic) >= 4 and magic[:4] == BFA_MAGIC


def is_bfa_file(path: str | Path, *, sample: bool = True) -> bool:
    """Recognize a ``.bfa`` or ``.bfa.gz`` file by suffix or container magic."""
    if is_bfa_path(path):
        return True
    target = Path(path)
    if not target.is_file():
        return False
    try:
        with fasta_body_read(target, sample=sample), target.open("rb") as fh:
            head = fh.read(4)
            if is_bfa_magic(head):
                return True
            if head[:2] == b"\x1f\x8b":
                fh.seek(0)
                with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                    return is_bfa_magic(gz.read(4))
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as err:
        if isinstance(err, OSError) and dataless_read_refused(err):
            raise
        return False
    return False


def peek_bfa_header(path: str | Path, *, sample: bool = True) -> FastaHeader | None:
    """Read and parse the first contig header from a ``.bfa`` / ``.bfa.gz`` file."""
    target = Path(path)
    try:
        with fasta_body_read(target, sample=sample), target.open("rb") as fh:
            head = fh.read(4)
            fh.seek(0)
            if head[:2] == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                    return _read_first_header_from_stream(gz)
            return _read_first_header_from_stream(fh)
    except (OSError, EOFError, gzip.BadGzipFile, zlib.error) as err:
        if isinstance(err, OSError) and dataless_read_refused(err):
            raise
        return None


def _read_exact(stream: BinaryIO, n: int) -> bytes:
    buf = stream.read(n)
    if len(buf) < n:
        raise WGSExtractError(
            f"Unexpected EOF reading binary consensus FASTA (.bfa): expected {n} bytes, got {len(buf)}."
        )
    return buf


def _read_first_header_from_stream(
    stream: BinaryIO | gzip.GzipFile,
) -> FastaHeader | None:
    magic = stream.read(4)
    if not is_bfa_magic(magic):
        return None
    flags_raw = stream.read(4)
    if len(flags_raw) < 4:
        return None
    hlen_raw = stream.read(4)
    if len(hlen_raw) < 4:
        return None
    (hlen,) = struct.unpack("<I", hlen_raw)
    if hlen == 0:
        return None
    hdr_bytes = stream.read(hlen)
    if len(hdr_bytes) < hlen:
        return None
    return parse_fasta_header(hdr_bytes.decode("utf-8", errors="replace"))


@dataclass(frozen=True)
class BfaContigIndex:
    """Seekable offset entry for one contig inside a ``.bfa`` file."""

    name: str
    header_offset: int
    seq_offset: int
    length: int


class BfaWriter:
    """Streaming and seekable writer for ``.bfa`` binary consensus FASTA files."""

    def __init__(self, stream: BinaryIO, *, write_footer: bool = True) -> None:
        self._stream = stream
        self._write_footer = write_footer
        self._entries: list[BfaContigIndex] = []
        self._closed = False
        self._stream.write(BFA_MAGIC)
        self._stream.write(struct.pack("<I", 0))

    def __enter__(self) -> BfaWriter:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _tell_or_none(self) -> int | None:
        try:
            return self._stream.tell()
        except (OSError, io.UnsupportedOperation):
            return None

    def write_contig_ascii(
        self, header_line: str, seq: bytes | bytearray | memoryview | str
    ) -> None:
        """Encode an ASCII cFASTA sequence to 8-bit ``.bfa`` bytes and write it."""
        encoded = encode_ascii_to_bfa(seq)
        self.write_contig_binary(header_line, encoded.tobytes())

    def write_contig_binary(
        self, header_line: str, seq_bytes: bytes | bytearray | memoryview
    ) -> None:
        """Write one contig header and raw 8-bit encoded ``.bfa`` sequence."""
        if self._closed:
            raise WGSExtractError("Cannot write to a closed BfaWriter.")
        clean_hdr = header_line.lstrip(">").rstrip("\r\n")
        hdr_bytes = clean_hdr.encode("utf-8")
        name = clean_hdr.split(" ", 1)[0]

        header_offset = self._tell_or_none()
        self._stream.write(struct.pack("<I", len(hdr_bytes)))
        self._stream.write(hdr_bytes)
        self._stream.write(struct.pack("<Q", len(seq_bytes)))
        seq_offset = self._tell_or_none()
        self._stream.write(seq_bytes)

        if header_offset is not None and seq_offset is not None:
            self._entries.append(
                BfaContigIndex(
                    name=name,
                    header_offset=header_offset,
                    seq_offset=seq_offset,
                    length=len(seq_bytes),
                )
            )

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # End-of-stream sentinel
        self._stream.write(struct.pack("<I", 0))
        if self._write_footer and self._entries:
            footer_start = self._tell_or_none()
            if footer_start is not None:
                self._stream.write(struct.pack("<I", len(self._entries)))
                for entry in self._entries:
                    name_b = entry.name.encode("utf-8")
                    self._stream.write(struct.pack("<H", len(name_b)))
                    self._stream.write(name_b)
                    self._stream.write(
                        struct.pack(
                            "<QQQ",
                            entry.header_offset,
                            entry.seq_offset,
                            entry.length,
                        )
                    )
                self._stream.write(struct.pack("<Q", footer_start))
                self._stream.write(BFA_FOOTER_MAGIC)
        self._stream.flush()


def read_bfa_footer(fh: BinaryIO) -> dict[str, BfaContigIndex]:
    """Read the trailing ``BFAI`` index footer from a seekable uncompressed ``.bfa`` file."""
    fh.seek(0, io.SEEK_END)
    size = fh.tell()
    if size < 12:
        return {}
    fh.seek(size - 12)
    footer_start, magic = struct.unpack("<Q4s", fh.read(12))
    if magic != BFA_FOOTER_MAGIC or footer_start >= size - 12:
        return {}
    fh.seek(footer_start)
    (n_contigs,) = struct.unpack("<I", _read_exact(fh, 4))
    entries: dict[str, BfaContigIndex] = {}
    for _ in range(n_contigs):
        (name_len,) = struct.unpack("<H", _read_exact(fh, 2))
        name = _read_exact(fh, name_len).decode("utf-8")
        h_off, s_off, length = struct.unpack("<QQQ", _read_exact(fh, 24))
        entries[name] = BfaContigIndex(
            name=name, header_offset=h_off, seq_offset=s_off, length=length
        )
    return entries


def iter_bfa_stream(stream: BinaryIO) -> Iterator[tuple[FastaHeader, bytes]]:
    """Stream ``(FastaHeader, raw_bfa_bytes)`` records from any ``.bfa`` binary stream."""
    magic = _read_exact(stream, 4)
    if not is_bfa_magic(magic):
        raise WGSExtractError(
            "Invalid binary consensus FASTA (.bfa) header: missing BFA magic."
        )
    _read_exact(stream, 4)  # flags
    while True:
        hlen_raw = stream.read(4)
        if not hlen_raw or len(hlen_raw) < 4:
            break
        (hlen,) = struct.unpack("<I", hlen_raw)
        if hlen == 0:
            break
        hdr_text = _read_exact(stream, hlen).decode("utf-8", errors="replace")
        (seq_len,) = struct.unpack("<Q", _read_exact(stream, 8))
        seq_bytes = _read_exact(stream, seq_len)
        yield parse_fasta_header(hdr_text), seq_bytes


def iter_bfa_file(
    path: str | Path, *, sample: bool = True
) -> Iterator[tuple[FastaHeader, bytes]]:
    """Stream ``(FastaHeader, raw_bfa_bytes)`` from a ``.bfa`` or ``.bfa.gz`` file."""
    target = Path(path)
    with fasta_body_read(target, sample=sample), target.open("rb") as fh:
        magic2 = fh.read(2)
        fh.seek(0)
        if magic2 == b"\x1f\x8b":
            with gzip.GzipFile(fileobj=fh, mode="rb") as gz:
                yield from iter_bfa_stream(gz)  # type: ignore[arg-type]
        else:
            yield from iter_bfa_stream(fh)
