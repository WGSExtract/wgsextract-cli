"""`tools model deepvariant`: Google's DeepVariant WGS model, converted locally."""

import hashlib
import struct
import zipfile
from pathlib import Path

import numpy as np
import pytest

from wgsextract_cli.api._specs.tools import ToolsModelDeepvariantParams
from wgsextract_cli.commands.tools import model_deepvariant
from wgsextract_cli.core import deepvariant_weights as weights
from wgsextract_cli.core.utils import UsageError, WGSExtractError

KERNEL = np.arange(6, dtype="<f4").reshape(2, 3)
# The published small model's layout: its first kernel, and where its last array ends.
SMALL_KERNEL = np.arange(70 * 750, dtype="<f4").reshape(70, 750)
SMALL_KERNEL_AT = 9_160
SMALL_SIZE = 2_490_180
SCALAR = np.array(0.5, dtype="<f4")
MAGIC = bytes.fromhex("57fb808b247547db")


def _varint(value: int) -> bytes:
    out = b""
    while value > 0x7F:
        out += bytes([value & 0x7F | 0x80])
        value >>= 7
    return out + bytes([value])


def _entry(dtype: int, shape: tuple[int, ...], offset: int, size: int) -> bytes:
    """A BundleEntryProto; like protobuf, it leaves out zeros."""
    dims = b"".join(
        b"\x12" + _varint(len(d)) + d for d in (b"\x08" + _varint(n) for n in shape)
    )
    return (
        b"\x08" + _varint(dtype) + b"\x12" + _varint(len(dims)) + dims
        + (b"\x20" + _varint(offset) if offset else b"")
        + b"\x28" + _varint(size) + b"\x35" + b"\0" * 4
    )  # fmt: skip


def _block(rows: list[tuple[bytes, bytes]]) -> bytes:
    """A table block whose keys share prefixes, as LevelDB writes them."""
    out, last = b"", b""
    for key, value in rows:
        shared = 0
        while shared < min(len(key), len(last)) and key[shared] == last[shared]:
            shared += 1
        out += _varint(shared) + _varint(len(key) - shared) + _varint(len(value))
        out += key[shared:] + value
        last = key
    return out + struct.pack("<II", 0, 1)


def _snappy(data: bytes) -> bytes:
    """``data`` as Snappy: a literal, and an overlapping copy for the final
    run of one repeated byte."""
    run = len(data) - len(data.rstrip(data[-1:])) - 1
    body = data[: len(data) - run]
    out = _varint(len(data))
    out += bytes([61 << 2]) + struct.pack("<H", len(body) - 1) + body
    while run:
        length = min(run, 64)
        out += bytes([(length - 1) << 2 | 2]) + struct.pack("<H", 1)
        run -= length
    return out


def _index(rows: list[tuple[bytes, bytes]], *, compressed: bool) -> bytes:
    block = _block(rows)
    stored = _snappy(block) if compressed else block
    table = stored + bytes([compressed]) + b"\0" * 4
    handle = _varint(0) + _varint(len(stored))
    index = _block([(b"~", handle)])
    footer = _varint(0) + _varint(0) + _varint(len(table)) + _varint(len(index))
    return table + index + b"\0" * 5 + footer.ljust(40, b"\0") + MAGIC


@pytest.fixture(params=[False, True], ids=["plain", "snappy"])
def model(
    request: pytest.FixtureRequest, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Path:
    """A tiny model in Google's formats, standing for the published one."""
    source = tmp_path / "google"
    source.mkdir()
    data = b"\7" * 8 + SCALAR.tobytes() + KERNEL.tobytes()
    (source / weights.DATA).write_bytes(data)
    rows = [
        (b"", b"\x08\x01"),
        (b"layer/bias", _entry(1, (), 8, 4)),
        (b"layer/kernel", _entry(1, (2, 3), 12, 24)),
        (b"save_counter", _entry(9, (), 0, 8)),
    ]
    (source / weights.INDEX).write_bytes(_index(rows, compressed=request.param))
    with zipfile.ZipFile(source / weights.SMALL, "w") as archive:
        arrays = b"\0" * SMALL_KERNEL_AT + SMALL_KERNEL.tobytes()
        archive.writestr("model.weights.h5", arrays.ljust(SMALL_SIZE, b"\0"))
    for name in weights.SOURCES:
        content = (source / name).read_bytes()
        monkeypatch.setitem(
            weights.SOURCES,
            name,
            weights.Source(
                f"https://example.test/{name}",
                len(content),
                hashlib.sha256(content).hexdigest(),
            ),
        )
    return source


def _expect(monkeypatch: pytest.MonkeyPatch, folder: Path) -> None:
    """Take the files in ``folder`` for the published weights."""
    monkeypatch.setattr(
        model_deepvariant,
        "WGS_WEIGHTS_SHA256",
        {
            name: hashlib.sha256((folder / name).read_bytes()).hexdigest()
            for name in ("wgs.dvw", "wgs_small_weights/layer_0_kernel.npy")
        },
    )


def _run(source: Path, output: Path) -> None:
    model_deepvariant.run_convert(
        ToolsModelDeepvariantParams(source=source, output=output)
    )


def test_1120_conversion_keeps_only_the_float_tensors_in_dvw_layout(
    model: Path, tmp_path: Path
) -> None:
    weights.convert(model, tmp_path)
    header = b"DVW1" + struct.pack("<II", 1, 2)
    bias = struct.pack("<I", 10) + b"layer/bias" + b"\1\0" + struct.pack("<QQ", 0, 4)
    kernel = (
        struct.pack("<I", 12) + b"layer/kernel" + b"\1\2"
        + struct.pack("<IIQQ", 2, 3, 4, 24)
    )  # fmt: skip
    assert (tmp_path / "wgs.dvw").read_bytes() == (
        header + bias + kernel + SCALAR.tobytes() + KERNEL.tobytes()
    )
    small = np.load(tmp_path / "wgs_small_weights" / "layer_0_kernel.npy")
    assert small.dtype == "<f4"
    assert np.array_equal(small, SMALL_KERNEL)


def test_1120_command_publishes_verified_weights(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reference = tmp_path / "reference"
    reference.mkdir()
    weights.convert(model, reference)
    _expect(monkeypatch, reference)
    output = tmp_path / "made" / "weights"
    _run(model, output)
    for name in ("wgs.dvw", "wgs_small_weights/layer_0_kernel.npy"):
        assert (output / name).read_bytes() == (reference / name).read_bytes()
    assert [p.name for p in output.parent.iterdir()] == ["weights"]
    with pytest.raises(UsageError, match="new or empty folder"):
        _run(model, output)


@pytest.mark.parametrize("damage", ["missing", "cut off", "changed"])
def test_1120_command_refuses_inputs_that_arent_googles(
    model: Path, tmp_path: Path, damage: str
) -> None:
    path = model / weights.DATA
    if damage == "missing":
        path.unlink()
    else:
        content = path.read_bytes()
        path.write_bytes(content[:-1] + (b"" if damage == "cut off" else b"?"))
    with pytest.raises(WGSExtractError, match=f"https://example.test/{weights.DATA}"):
        _run(model, tmp_path / "weights")
    assert not (tmp_path / "weights").exists()


def test_1120_command_publishes_nothing_when_the_result_differs(
    model: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_deepvariant, "WGS_WEIGHTS_SHA256", {"wgs.dvw": "0" * 64})
    with pytest.raises(WGSExtractError, match="No weights were written"):
        _run(model, tmp_path / "weights")
    assert [p.name for p in tmp_path.iterdir()] == ["google"]


def test_1120_unreadable_index_is_reported(model: Path, tmp_path: Path) -> None:
    (model / weights.INDEX).write_bytes(b"not a checkpoint" * 8)
    with pytest.raises(WGSExtractError, match="isn't a TensorFlow checkpoint index"):
        weights.convert(model, tmp_path)
