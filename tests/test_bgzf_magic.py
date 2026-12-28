"""BGZF recognition requires complete extra-field payloads."""

from io import BytesIO

import pytest

from wgsextract_cli.core._bgzf_magic import is_bgzf_stream


@pytest.mark.parametrize(
    ("extra", "declared", "expected"),
    [
        (b"BC\x02\x00", 6, False),
        (b"BC\x02\x00\x1b", 6, False),
        (b"BC\x02\x00", 4, False),
        (b"BC\x02\x00\x1b\x00XY\x02\x00", 10, False),
        (b"BC\x02\x00\x1b\x00", 6, True),
        (b"XY\x01\x00aBC\x02\x00\x1b\x00", 11, True),
    ],
)
def test_3157_is_bgzf_stream_requires_complete_extra_fields(extra, declared, expected):
    header = b"\x1f\x8b\x08\x04" + b"\x00" * 6 + declared.to_bytes(2, "little")
    assert is_bgzf_stream(BytesIO(header + extra)) is expected
