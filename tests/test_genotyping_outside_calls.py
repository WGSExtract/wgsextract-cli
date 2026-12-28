from pathlib import Path

import pytest

from wgsextract_cli.commands.health import common


def test_outside_calls_are_utf8_and_an_empty_call_removes_a_stale_file(
    tmp_path: Path,
) -> None:
    path = tmp_path / "s.cyp2d6.pharmcat.tsv"
    receipt = tmp_path / "manifests" / ".s.cyp2d6.pharmcat.tsv.outside-call-source"
    assert common.write_outside_calls(str(path), [("CYP2D6", "*1/*2x≥3")])
    assert path.read_bytes() == "CYP2D6\t*1/*2x≥3\n".encode()
    assert receipt.is_file()
    assert common.write_outside_calls(str(path), []) is None
    assert not path.exists()
    assert not receipt.exists()


@pytest.mark.parametrize("previous_run", [False, True])
def test_no_calls_preserve_curated_outside_calls(tmp_path: Path, previous_run: bool):
    path = tmp_path / "s.hla.pharmcat.tsv"
    if previous_run:
        common.write_outside_calls(str(path), [("HLA-A", "*01:01/*02:01")])
    curated = b"HLA-A\t*02:01/*24:02\n"
    path.write_bytes(curated)
    assert common.write_outside_calls(str(path), []) is None
    assert path.read_bytes() == curated
