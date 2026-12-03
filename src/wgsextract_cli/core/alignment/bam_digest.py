"""Hash decoded BAM records without rounding auxiliary floating-point values."""

import gzip
import hashlib
import subprocess
from collections import Counter
from pathlib import Path
from struct import Struct
from typing import Protocol

from wgsextract_cli.core.dependencies import get_tool_path
from wgsextract_cli.core.process_registry import managed_process
from wgsextract_cli.core.run_log import record_command

_U32 = Struct("<I")
_FLAG_COUNTS = Struct("<HHI")
_WIDTH = {
    b"A": 1,
    b"c": 1,
    b"C": 1,
    b"s": 2,
    b"S": 2,
    b"i": 4,
    b"I": 4,
    b"f": 4,
    b"d": 8,
}
_INTEGERS = {b"c", b"C", b"s", b"S", b"i", b"I"}
_SIGNED = {b"c", b"s", b"i"}


class _ByteStream(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def _read(stream: _ByteStream, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise EOFError("Incomplete BAM stream.")
    return data


def _u32(stream: _ByteStream) -> int:
    return int(_U32.unpack(_read(stream, 4))[0])


def _skip_header(stream: _ByteStream) -> None:
    if _read(stream, 4) != b"BAM\x01":
        raise ValueError("Expected decoded BAM from samtools.")
    _read(stream, _u32(stream))
    for _ in range(_u32(stream)):
        _read(stream, _u32(stream) + 4)


def _tags(block: bytes, pos: int) -> list[bytes]:
    tags = []
    while pos < len(block):
        start = pos
        kind = block[pos + 2 : pos + 3]
        value = pos + 3
        if kind in _WIDTH:
            pos = value + _WIDTH[kind]
        elif kind in {b"Z", b"H"}:
            pos = block.index(b"\x00", value) + 1
        elif kind == b"B":
            width = _WIDTH.get(block[value : value + 1])
            if width is None:
                raise ValueError("Invalid BAM array tag.")
            count = _U32.unpack_from(block, value + 1)[0]
            pos = value + 5 + width * count
        else:
            raise ValueError("Unknown BAM auxiliary tag type.")
        if pos > len(block):
            raise EOFError("Incomplete BAM auxiliary tag.")
        if kind in _INTEGERS:
            number = int.from_bytes(block[value:pos], "little", signed=kind in _SIGNED)
            tags.append(
                block[start : start + 2]
                + b"i"
                + number.to_bytes(8, "little", signed=True)
            )
        else:
            tags.append(block[start:pos])
    return sorted(tags)


def _digest(stream: _ByteStream) -> tuple[bytes, Counter[int]]:
    _skip_header(stream)
    digest = hashlib.sha256()
    counts: Counter[int] = Counter()
    while size := stream.read(4):
        block = _read(stream, _U32.unpack(size)[0])
        cigar_count, flags, sequence_len = _FLAG_COUNTS.unpack_from(block, 12)
        variable = (
            32 + block[8] + 4 * cigar_count + (sequence_len + 1) // 2 + sequence_len
        )
        if variable > len(block):
            raise EOFError("Incomplete BAM record.")
        # BAM's bin is a derived coordinate lookup hint, not alignment data.
        fixed = block[:10] + block[12:variable]
        canonical = b"".join([_U32.pack(len(fixed)), fixed, *_tags(block, variable)])
        digest.update(_U32.pack(len(canonical)))
        digest.update(canonical)
        counts[flags] += 1
    return digest.digest(), counts


def decoded_bam_digest(
    path: Path, ref: Path | None, *, stored_tags: bool = False
) -> tuple[bytes, Counter[int]]:
    args = ["samtools", "view", "-u"]
    if ref is not None:
        args += ["-T", str(ref)]
        if stored_tags:
            args += ["--input-fmt-option", "decode_md=0"]
    args += ["--", str(path)]
    record_command(args)
    tool = get_tool_path("samtools") or "samtools"
    with managed_process([tool, *args[1:]], stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        with gzip.GzipFile(fileobj=process.stdout, mode="rb") as stream:
            evidence = _digest(stream)
        if process.wait():
            raise subprocess.CalledProcessError(process.returncode, args)
    return evidence
