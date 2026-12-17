"""Conservative platform evidence from a bounded FASTQ prefix."""

import hashlib
import os
import re
from functools import lru_cache
from statistics import median, quantiles
from typing import NamedTuple

from wgsextract_cli.core.alignment.read_counts import (
    _COMPRESSED_SAMPLE_BYTES,
    _DECODED_SAMPLE_BYTES,
    _decoded_prefix,
)
from wgsextract_cli.core.constants import SEQUENCERS

LONG_READ_MIN_MEDIAN = 1000
_ASCII_SPACE = frozenset(b" \t\n\r\x0b\x0c")
_ONT_TAGS = frozenset({b"runid", b"ch", b"start_time", b"basecall_model_version_id"})
_PACBIO_TAGS = frozenset({b"np", b"rq"})
_MAX_TAG_LEN = max(len(tag) for tag in (_ONT_TAGS | _PACBIO_TAGS))


class FastqPlatform(NamedTuple):
    platform: str | None
    method: str
    statistics: dict[str, float]


class FastqSampleLimit(ValueError):
    """The bounded prefix contains no complete record."""


def fastq_evidence_fingerprint(path: str) -> str:
    info = os.stat(path)
    return _evidence_fingerprint(path, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@lru_cache(maxsize=128)
def _evidence_fingerprint(path: str, size: int, mtime: int, ctime: int) -> str:
    with open(path, "rb") as stream:
        compressed = stream.read(2) == b"\x1f\x8b"
        stream.seek(0)
        prefix = stream.read(
            _COMPRESSED_SAMPLE_BYTES if compressed else _DECODED_SAMPLE_BYTES
        )
    return "sha256:" + hashlib.sha256(prefix).hexdigest()


@lru_cache(maxsize=128)
def fastq_sequencer(path: str, size: int, mtime: int, ctime: int) -> str | None:
    """Recognize the first name without parsing any sequence/quality records."""
    data, _consumed, _exact, _size = _decoded_prefix(path, decoded_limit=1024)
    lines = data.splitlines()
    if lines and lines[0].startswith(b"@") and (fields := lines[0][1:].split()):
        qname = fields[0].decode("utf-8", errors="replace")
        candidates = (qname, qname[:-2]) if qname.endswith(("/1", "/2")) else (qname,)
        for candidate in candidates:
            if match := next(
                (
                    name
                    for name, pattern in SEQUENCERS.items()
                    if name != "Unknown" and re.search(pattern, candidate)
                ),
                None,
            ):
                return match
    return None


@lru_cache(maxsize=128)
def fastq_platform(path: str, size: int, mtime: int, ctime: int) -> FastqPlatform:
    """Sample at most 4096 records, 4 MiB compressed / 16 MiB decoded.

    The revision arguments invalidate the cache when a file is replaced.
    No read identifiers, sequences or tag values are retained as provenance.
    """
    data, consumed, exact, _size = _decoded_prefix(path)
    lines = data.splitlines()
    if not exact and not data.endswith(b"\n"):
        lines.pop()
    lengths: list[int] = []
    qualities: list[float] = []
    high_quality = bases = ont = pacbio = pacbio_hifi = 0
    max_q = 0
    index = 0
    scanned = 0
    while index < len(lines) and scanned < 4096:
        scanned += 1
        name = lines[index]
        index += 1
        length = 0
        while index < len(lines) and not lines[index].startswith(b"+"):
            length += len(lines[index])
            index += 1
        if index == len(lines):
            if not exact:
                break
            raise ValueError("incomplete FASTQ sequence")
        index += 1
        if not length:
            if index < len(lines) and not lines[index]:
                index += 1
            continue
        quality = bytearray()
        while index < len(lines) and len(quality) < length:
            quality.extend(lines[index])
            index += 1
        if len(quality) < length and not exact:
            break
        if (
            not name.startswith(b"@")
            or length != len(quality)
            or min(quality) < 33
            or max(quality) > 126
        ):
            raise ValueError("not a complete FASTQ record")
        lengths.append(length)
        qualities.append(sum(q - 33 for q in quality) / len(quality))
        bases += len(quality)
        high_quality += sum(q >= 63 for q in quality)
        max_q = max(max_q, max(quality) - 33)
        if b"=" in name:
            has_ont = False
            has_pacbio = False
            rq_raw: bytes | None = None
            np_raw: bytes | None = None
            name_len = len(name)
            pos = name.find(b"=")
            while pos != -1:
                start = pos
                while start > 0 and name[start - 1] not in _ASCII_SPACE:
                    start -= 1
                end = pos + 1
                while end < name_len and name[end] not in _ASCII_SPACE:
                    end += 1
                key_len = pos - start
                if 0 < key_len <= _MAX_TAG_LEN:
                    key = name[start:pos]
                    if key in _ONT_TAGS:
                        has_ont = True
                    elif key in _PACBIO_TAGS:
                        has_pacbio = True
                        if end > pos + 1:
                            if key == b"rq":
                                rq_raw = name[pos + 1 : end]
                            else:
                                np_raw = name[pos + 1 : end]
                pos = name.find(b"=", end)
            ont += has_ont
            pacbio += has_pacbio
            try:
                if rq_raw is not None:
                    pacbio_hifi += float(rq_raw) >= 0.99
                elif np_raw is not None:
                    pacbio_hifi += int(np_raw) >= 2
            except ValueError:
                pass
    if not lengths:
        if not exact:
            raise FastqSampleLimit("no complete record within the FASTQ sample budget")
        raise ValueError("no complete FASTQ sample")
    ordered = sorted(lengths, reverse=True)
    deciles = (
        quantiles(lengths, n=10, method="inclusive")
        if len(lengths) > 1
        else [float(lengths[0])] * 9
    )
    cumulative = 0
    n50 = ordered[0]
    for length in ordered:
        cumulative += length
        if cumulative * 2 >= bases:
            n50 = length
            break
    stats = {
        "sampled_reads": float(len(lengths)),
        "sampled_bytes": float(consumed),
        "median_length": float(median(lengths)),
        "n50_length": float(n50),
        "mean_q": sum(q * length for q, length in zip(qualities, lengths, strict=True))
        / bases,
        "max_q": float(max_q),
        "length_spread": deciles[8] / deciles[0],
    }
    # Keep 301–600 bp short-read technologies away from long-read inference.
    if stats["median_length"] < LONG_READ_MIN_MEDIAN:
        return FastqPlatform(None, "FASTQ short-read length sample", stats)
    if ont and not pacbio:
        return FastqPlatform("ont", "FASTQ ONT header tags", stats)
    if pacbio and not ont and pacbio_hifi == pacbio:
        return FastqPlatform("pacbio", "FASTQ PacBio header tags", stats)
    # HiFi's capped high qualities are useful evidence after names/tags were
    # stripped. Low-quality broad-length data could be ONT *or* CLR: don't guess.
    if (
        not ont
        and not pacbio
        and stats["mean_q"] >= 30
        and stats["max_q"] > 50
        and high_quality / bases >= 0.9
    ):
        return FastqPlatform("pacbio", "FASTQ HiFi quality and length profile", stats)
    return FastqPlatform(None, "ambiguous long-read FASTQ sample", stats)
