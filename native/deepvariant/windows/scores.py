"""Compare native WGS big-model TFRecords by candidate, not shard order."""

import argparse
import math
import struct
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from typing import BinaryIO

type Candidate = tuple[int, bytes, tuple[bytes, ...], bytes]
type Scores = tuple[float, float, float]


def read_exact(stream: BinaryIO, size: int) -> bytes:
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("Truncated record")
    return data


def varint(stream: BinaryIO) -> int:
    value = 0
    for shift in range(0, 70, 7):
        byte = read_exact(stream, 1)[0]
        value |= (byte & 127) << shift
        if byte < 128:
            return value
    raise ValueError("Invalid protobuf varint")


def fields(data: bytes) -> Iterator[tuple[int, bytes]]:
    # Only the outer CallVariantsOutput and Variant messages are needed.
    # Keep submessages opaque: their field order varies across processes.
    stream = BytesIO(data)
    while stream.tell() < len(data):
        tag = varint(stream)
        number, wire = divmod(tag, 8)
        if wire == 0:
            yield number, varint(stream).to_bytes(8, "little")
        elif wire == 2:
            yield number, read_exact(stream, varint(stream))
        elif wire in (1, 5):
            yield number, read_exact(stream, 8 if wire == 1 else 4)
        else:
            raise ValueError(f"Unexpected protobuf wire type {wire}")


def predictions(path: Path) -> dict[Candidate, Scores]:
    result: dict[Candidate, Scores] = {}
    size = path.stat().st_size
    with path.open("rb") as stream:
        while header := stream.read(12):
            # Uncompressed native TFRecord: length, checksum, data, checksum.
            length, _ = struct.unpack("<QI", header)
            if length > size - stream.tell() - 4:
                raise ValueError(f"Invalid uncompressed TFRecord length: {length}")
            entries = list(fields(read_exact(stream, length)))
            read_exact(stream, 4)
            cvo = dict(entries)
            variant = list(fields(cvo[1]))
            values = dict(variant)
            if values[14] != b"chr20":
                raise ValueError("Expected chr20")
            pos = int.from_bytes(values.get(16, b""), "little") + 1
            alts = tuple(value for tag, value in variant if tag == 7)
            # Field 2 is AltAlleleIndices (one packed list of indices).
            key = (pos, values[6], alts, cvo[2])
            if key in result:
                raise ValueError(f"Duplicate hypothesis: {key}")
            packed = b"".join(value for tag, value in entries if tag == 3)
            p0, p1, p2 = struct.unpack("<ddd", packed)
            if not all(0 <= p <= 1 for p in (p0, p1, p2)):
                raise ValueError(f"Invalid probability: {key}")
            result[key] = (p0, p1, p2)
    if not result:
        raise ValueError(f"Empty file: {path}")
    return result


def compare(left: Path, right: Path, positions: set[int]) -> None:
    a, b = predictions(left), predictions(right)
    if a.keys() != b.keys():
        raise ValueError("Candidate or alternate-index sets differ")
    changed = flips = 0
    maximum = 0.0
    found: set[int] = set()
    for key, x in a.items():
        y = b[key]
        changed += x != y
        flips += x.index(max(x)) != y.index(max(y))
        maximum = max(maximum, *(abs(i - j) for i, j in zip(x, y, strict=True)))
        if key[0] in positions:
            found.add(key[0])
            print(key)
            for label, probs in (("left", x), ("right", y)):
                error = 1.0 - (probs[1] + probs[2])
                score = 99.0 if error <= 0 else min(99.0, -10 * math.log10(error))
                print(label, probs, "hypothesis QUAL", score)
    if missing := positions - found:
        raise ValueError(f"No big-model output for {sorted(missing)}")
    print(
        "vectors",
        len(a),
        "changed",
        changed,
        "max delta",
        maximum,
        "argmax changes",
        flips,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("left", type=Path)
    parser.add_argument("right", type=Path)
    parser.add_argument("positions", type=int, nargs="*")
    args = parser.parse_args()
    compare(args.left, args.right, set(args.positions))
