"""Pure BGZF stream header inspection without subprocess or runtime imports."""

from __future__ import annotations

from typing import IO

_GZIP_MAGIC = b"\x1f\x8b"


def is_bgzf_stream(stream: IO[bytes]) -> bool:
    """Check the gzip header of an already-open stream for a BGZF block."""
    header = stream.read(12)
    if len(header) < 12 or header[:4] != _GZIP_MAGIC + b"\x08\x04":
        return False
    size = int.from_bytes(header[10:12], "little")
    extra = stream.read(size)
    if len(extra) != size:
        return False
    found = False
    while extra:
        if len(extra) < 4:
            return False
        length = int.from_bytes(extra[2:4], "little")
        if len(extra) < 4 + length:
            return False
        if extra[:2] == b"BC" and length == 2:
            found = True
        extra = extra[4 + length :]
    return found
