"""Read a CRAM 2.x/3.x SAM header without a decoder or reference."""

import os
import struct
import zlib
from pathlib import Path
from typing import BinaryIO

from wgsextract_cli.core.paths import dataless_read_refused

_HEADER_LIMIT = 64 << 20


def _read(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated CRAM header")
    return data


def _itf8(stream: BinaryIO) -> int:
    first = _read(stream, 1)[0]
    if first < 0x80:
        value = first
    elif first < 0xC0:
        value = ((first & 0x3F) << 8) | _read(stream, 1)[0]
    elif first < 0xE0:
        value = ((first & 0x1F) << 16) | int.from_bytes(_read(stream, 2), "big")
    elif first < 0xF0:
        value = ((first & 0x0F) << 24) | int.from_bytes(_read(stream, 3), "big")
    else:
        data = _read(stream, 4)
        value = (
            ((first & 0x0F) << 28)
            | (data[0] << 20)
            | (data[1] << 12)
            | (data[2] << 4)
            | (data[3] & 0x0F)
        )
    return value - (1 << 32) if value & (1 << 31) else value


def _ltf8(stream: BinaryIO) -> int:
    first = _read(stream, 1)[0]
    size = 0
    while size < 8 and first & (0x80 >> size):
        size += 1
    value = first & (0xFF >> (size + 1)) if size < 8 else 0
    return (value << (8 * size)) | int.from_bytes(_read(stream, size), "big")


def _check_crc(stream: BinaryIO, start: int) -> None:
    size = stream.tell() - start
    checksum = int.from_bytes(_read(stream, 4), "little")
    stream.seek(start)
    if zlib.crc32(_read(stream, size)) != checksum:
        raise ValueError("Invalid CRAM header checksum")
    stream.seek(4, os.SEEK_CUR)


def _sam_header(stream: BinaryIO, limit: int) -> str | None:
    definition = _read(stream, 26)
    if definition[:4] != b"CRAM" or definition[4:6] not in (
        b"\x02\x00", b"\x02\x01", b"\x03\x00", b"\x03\x01"
    ):  # fmt: skip
        return None
    checksummed = definition[4] == 3
    start = stream.tell()
    (length,) = struct.unpack("<i", _read(stream, 4))
    for _ in range(3):  # reference ID, start and span
        _itf8(stream)
    if _itf8(stream) != 0:  # no alignment records in the header container
        return None
    (_ltf8 if checksummed else _itf8)(stream)  # record counter
    _ltf8(stream)  # base count
    blocks, landmarks = _itf8(stream), _itf8(stream)
    if blocks < 1 or not 0 <= landmarks <= min(length, 65536):
        return None
    for _ in range(landmarks):
        _itf8(stream)
    if checksummed:
        _check_crc(stream, start)
    start = stream.tell()
    method, content = _read(stream, 2)
    if content != 0 or _itf8(stream) != 0 or method not in (0, 1):
        return None
    size, raw_size = _itf8(stream), _itf8(stream)
    if not (
        0 <= size <= limit
        and 4 <= raw_size <= limit
        and stream.tell() - start + size + (4 if checksummed else 0) <= length
    ):
        return None
    data = _read(stream, size)
    if checksummed:
        _check_crc(stream, start)
    if method == 1:  # gzip, with a bound even if the declared size is false
        decoder = zlib.decompressobj(wbits=31)
        data = decoder.decompress(data, raw_size + 1)
        if not decoder.eof or decoder.unused_data:
            return None
    if len(data) != raw_size:
        return None
    (text_size,) = struct.unpack_from("<i", data)
    if not 0 < text_size <= raw_size - 4:
        return None
    return data[4 : 4 + text_size].rstrip(b"\0").decode("utf-8")


def read_cram_header_stream(
    stream: BinaryIO, *, limit: int = _HEADER_LIMIT
) -> str | None:
    """Return local SAM text from an already-open CRAM stream, or None if unverified."""
    try:
        stream.seek(0)
        return _sam_header(stream, limit)
    except (OSError, ValueError, zlib.error) as error:
        if dataless_read_refused(error):
            raise
        return None


def read_cram_header(path: Path, *, limit: int = _HEADER_LIMIT) -> str | None:
    """Return local SAM text from the first block, or None if unverified."""
    try:
        with path.open("rb") as stream:
            return read_cram_header_stream(stream, limit=limit)
    except (OSError, ValueError, zlib.error) as error:
        if dataless_read_refused(error):
            raise
        return None
