"""Read a snapshot of a worker log without buffering the entire response."""

from __future__ import annotations

import codecs
import io
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

_BLOCK_BYTES = 64 * 1024
_NEWLINES = re.compile(rb"\r\n?|\n")


def _tail_start(log: BinaryIO, size: int, tail: int, floor: int) -> int:
    end = size
    next_starts_with_lf = False
    while end > floor:
        start = max(floor, end - _BLOCK_BYTES)
        log.seek(start)
        block = log.read(end - start)
        # A CRLF split between blocks was already counted in the later block.
        scan = block[:-1] if next_starts_with_lf and block.endswith(b"\r") else block
        for newline in reversed(list(_NEWLINES.finditer(scan))):
            offset = start + newline.end()
            if offset < size:
                tail -= 1
                if not tail:
                    return offset
        next_starts_with_lf = block.startswith(b"\n")
        end = start
    return floor


def _chunks(log: BinaryIO, remaining: int) -> Iterator[bytes]:
    decoder = io.IncrementalNewlineDecoder(
        codecs.getincrementaldecoder("utf-8")(errors="replace"), translate=True
    )
    ended_line = False
    while remaining and (block := log.read(min(remaining, _BLOCK_BYTES))):
        remaining -= len(block)
        text = decoder.decode(block)
        if text:
            yield text.encode()
            ended_line = text.endswith("\n")
    last = decoder.decode(b"", final=True)
    if last:
        yield last.encode()
        ended_line = last.endswith("\n")
    if not ended_line:
        yield b"\n"


@contextmanager
def read_job_log(
    path: Path, tail: int, max_bytes: int = 0
) -> Iterator[tuple[Iterator[bytes], bool]]:
    """Yield UTF-8 log chunks and whether the snapshot omits earlier output."""
    log: BinaryIO
    try:
        log = path.open("rb")
    except FileNotFoundError:
        log = io.BytesIO()
    with log:
        size = log.seek(0, io.SEEK_END)
        # Limit the backward scan too: a tool can write arbitrarily long lines.
        floor = max(0, size - max_bytes) if max_bytes else 0
        start = _tail_start(log, size, tail, floor) if tail else floor
        log.seek(start)
        if start == floor and start:
            # Skip any UTF-8 continuation bytes where the byte cap cut a character.
            for _ in range(3):
                if not (byte := log.read(1)) or byte[0] & 0xC0 != 0x80:
                    break
                start += 1
            log.seek(start)
        yield (_chunks(log, size - start) if start < size else iter(()), start > 0)
