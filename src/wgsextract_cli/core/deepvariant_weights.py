"""Convert Google's DeepVariant 1.10.0 WGS model to wgse-deepvariant's weights.

The conversion runs on the user's computer from the files Google publishes;
WGS Extract doesn't pass on converted weights for Windows. It needs neither
TensorFlow nor Keras: the big model is a TensorFlow tensor bundle (an index
table naming ranges of one data file), and the small model's arrays are stored
uncompressed in its Keras archive. Both ends are pinned: the inputs by SHA-256
here, the results by the hashes wgse-deepvariant's weights are checked with
before every run. native/deepvariant/convert_weights.py does the same with
TensorFlow, for the release builds.
"""

from __future__ import annotations

__lazy_modules__ = ["numpy"]

import io
import math
import struct
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from wgsextract_cli.core.errors import WGSExtractError

_MODELS = "https://storage.googleapis.com/deepvariant/models/DeepVariant/1.10.0"
_BIG = f"{_MODELS}/savedmodels/deepvariant.wgs.savedmodel/variables"


@dataclass(frozen=True)
class Source:
    """One of Google's files: where it's published, its size and SHA-256."""

    url: str
    size: int
    sha256: str


INDEX = "variables.index"
DATA = "variables.data-00000-of-00001"
SMALL = "model.keras"
SOURCES = {
    INDEX: Source(
        f"{_BIG}/{INDEX}",
        6_661,
        "c27e79f82290fc0712c51179032cc50ebd40420184e0a923abb680e8bca50d62",
    ),
    DATA: Source(
        f"{_BIG}/{DATA}",
        87_491_787,
        "29f2862b01507cc780162384f53915e498eb6874b11ba2ff8e8caa9f72291e24",
    ),
    SMALL: Source(
        f"{_MODELS}/smallmodels/deepvariant.wgs.smallmodel/{SMALL}",
        2_500_621,
        "313cd525c62000ff55cddc27c6ed77ea1da18c7331277247abe17208ebaeb4ff",
    ),
}
# Where the pinned model.keras keeps each dense layer in its model.weights.h5.
_SMALL_ARRAYS = {
    "layer_0_kernel": (9_160, (70, 750)),
    "layer_0_bias": (219_760, (750,)),
    "layer_1_kernel": (224_864, (750, 750)),
    "layer_1_bias": (2_475_464, (750,)),
    "layer_2_kernel": (2_480_568, (750, 3)),
    "layer_2_bias": (2_490_168, (3,)),
}
_TABLE_FOOTER = 48
_TABLE_MAGIC = bytes.fromhex("57fb808b247547db")
_BLOCK_TRAILER = 5
_DT_FLOAT = 1


@dataclass(frozen=True)
class _Tensor:
    shape: tuple[int, ...]
    offset: int
    size: int


def convert(source: Path, output: Path) -> None:
    """Write ``wgs.dvw`` and ``wgs_small_weights`` into ``output`` from the
    files in ``source``. The caller checks both sides' SHA-256."""
    try:
        _write_big(source, output / "wgs.dvw")
        _write_small(source / SMALL, output / "wgs_small_weights")
    except (ValueError, IndexError, KeyError, struct.error, zipfile.BadZipFile) as e:
        raise WGSExtractError(f"Couldn't read the DeepVariant model: {e}") from e


def _write_big(source: Path, output: Path) -> None:
    """The big model's float32 variables, in the port's .dvw layout."""
    tensors = _float_tensors((source / INDEX).read_bytes())
    with output.open("wb") as out, (source / DATA).open("rb") as data:
        out.write(b"DVW1" + struct.pack("<II", 1, len(tensors)))
        offset = 0
        for name, tensor in tensors.items():
            encoded = name.encode()
            out.write(struct.pack("<I", len(encoded)) + encoded)
            out.write(struct.pack("<BB", _DT_FLOAT, len(tensor.shape)))
            out.write(struct.pack(f"<{len(tensor.shape)}I", *tensor.shape))
            out.write(struct.pack("<QQ", offset, tensor.size))
            offset += tensor.size
        for name, tensor in tensors.items():
            data.seek(tensor.offset)
            values = data.read(tensor.size)
            if len(values) != tensor.size:
                raise ValueError(f"{DATA} ends inside {name}")
            out.write(values)


def _write_small(source: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source) as archive:
        weights = archive.read("model.weights.h5")
    for name, (offset, shape) in _SMALL_ARRAYS.items():
        values = np.frombuffer(weights, "<f4", math.prod(shape), offset)
        staged = io.BytesIO()
        np.save(staged, values.reshape(shape))
        (output / f"{name}.npy").write_bytes(staged.getvalue())


def _float_tensors(table: bytes) -> dict[str, _Tensor]:
    """The index's float32 tensors, by name in order (a LevelDB-format table
    of BundleEntryProto messages; its first key, "", is the bundle header)."""
    if len(table) < _TABLE_FOOTER or not table.endswith(_TABLE_MAGIC):
        raise ValueError(f"{INDEX} isn't a TensorFlow checkpoint index")
    footer = table[-_TABLE_FOOTER:]
    _, at = _handle(footer, 0)
    index, _ = _handle(footer, at)
    tensors: dict[str, _Tensor] = {}
    for _, value in _entries(_block(table, *index)):
        for key, entry in _entries(_block(table, *_handle(value, 0)[0])):
            if key and (tensor := _tensor(entry)):
                tensors[key.decode()] = tensor
    if not tensors:
        raise ValueError(f"{INDEX} names no float32 variables")
    return dict(sorted(tensors.items()))


def _tensor(message: bytes) -> _Tensor | None:
    fields = dict(_fields(message))
    if fields.get(1) != _DT_FLOAT:
        return None
    dims = [dict(_fields(d)).get(1, 0) for n, d in _fields(_bytes(fields, 2)) if n == 2]
    return _Tensor(
        tuple(int(d) for d in dims), int(fields.get(4, 0)), int(fields.get(5, 0))
    )


def _bytes(fields: dict[int, int | bytes], number: int) -> bytes:
    value = fields.get(number, b"")
    if not isinstance(value, bytes):
        raise ValueError(f"{INDEX} has an unexpected entry")
    return value


def _fields(message: bytes | int) -> Iterator[tuple[int, int | bytes]]:
    """A protobuf message's (field number, value) pairs."""
    if isinstance(message, int):
        raise ValueError(f"{INDEX} has an unexpected entry")
    at = 0
    while at < len(message):
        tag, at = _varint(message, at)
        number, wire = tag >> 3, tag & 7
        if wire == 0:
            value, at = _varint(message, at)
            yield number, value
            continue
        if wire == 2:
            size, at = _varint(message, at)
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
        else:
            raise ValueError(f"{INDEX} has an unexpected entry")
        yield number, message[at : at + size]
        at += size


def _varint(data: bytes, at: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = data[at]
        at += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, at
        shift += 7


def _handle(data: bytes, at: int) -> tuple[tuple[int, int], int]:
    offset, at = _varint(data, at)
    size, at = _varint(data, at)
    return (offset, size), at


def _block(table: bytes, offset: int, size: int) -> bytes:
    content, kind = table[offset : offset + size], table[offset + size]
    if offset + size + _BLOCK_TRAILER > len(table) or kind > 1:
        raise ValueError(f"{INDEX} has an unexpected block")
    return _unsnappy(content) if kind else content


def _entries(block: bytes) -> Iterator[tuple[bytes, bytes]]:
    """A table block's keys and values; each key drops the prefix it shares
    with the one before it."""
    restarts = struct.unpack_from("<I", block, len(block) - 4)[0]
    end = len(block) - 4 * (restarts + 1)
    at, key = 0, b""
    while at < end:
        shared, at = _varint(block, at)
        added, at = _varint(block, at)
        size, at = _varint(block, at)
        key = key[:shared] + block[at : at + added]
        at += added
        yield key, block[at : at + size]
        at += size


def _unsnappy(data: bytes) -> bytes:
    size, at = _varint(data, 0)
    out = bytearray()
    while at < len(data):
        tag = data[at]
        at += 1
        if tag & 3 == 0:  # a literal, its length in the tag or the next bytes
            length = (tag >> 2) + 1
            if length > 60:
                extra = length - 60
                length = int.from_bytes(data[at : at + extra], "little") + 1
                at += extra
            out += data[at : at + length]
            at += length
            continue
        if tag & 3 == 1:
            length = ((tag >> 2) & 7) + 4
            back = (tag >> 5) << 8 | data[at]
            at += 1
        else:
            length = (tag >> 2) + 1
            width = 2 if tag & 3 == 2 else 4
            back = int.from_bytes(data[at : at + width], "little")
            at += width
        start = len(out) - back
        if back == 0 or start < 0:
            raise ValueError(f"{INDEX} has a damaged block")
        for i in range(length):  # a copy may overlap what it writes
            out.append(out[start + i])
    if len(out) != size:
        raise ValueError(f"{INDEX} has a damaged block")
    return bytes(out)
