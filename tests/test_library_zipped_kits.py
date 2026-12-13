"""The library scan lists the vendor kits ``microarray`` zips, which are named
after the input (``sample_23andMe_V3.zip``), not after a vendor download."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from wgsextract_cli.commands._microarray.combined import zip_kit
from wgsextract_cli.server.library import _kind

KIT = "# 23andMe\n# rsid\tchromosome\tposition\tgenotype\nrs1\t1\t1000\tAA\n"


def test_zip_kit_replaces_the_plain_kit_and_its_old_sidecar(tmp_path: Path) -> None:
    plain = tmp_path / "sample_FTDNA_V2.csv"
    plain_bytes = b'RSID,CHROMOSOME\n"rs1","1","1000","AA"\n'
    plain.write_bytes(plain_bytes)
    old_sidecar = tmp_path / "sample_FTDNA_V2.csv.inputs.json"
    old_sidecar.write_text("{}", encoding="utf-8")

    zipped = Path(zip_kit(str(plain)))

    assert zipped == tmp_path / "sample_FTDNA_V2.zip"
    assert sorted(p.name for p in tmp_path.iterdir()) == [zipped.name]
    with zipfile.ZipFile(zipped) as archive:
        assert archive.namelist() == [plain.name]
        assert archive.read(plain.name) == plain_bytes


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED])
def test_a_zipped_generated_kit_is_raw_data(tmp_path: Path, method: int) -> None:
    kit = tmp_path / "sample_23andMe_V3.zip"
    with zipfile.ZipFile(kit, "w", method) as archive:
        archive.writestr("sample_23andMe_V3.txt", KIT)
    assert _kind(kit) == "RAW"


@pytest.mark.parametrize(
    ("member", "text"),
    [("sample.bam", KIT), ("notes.txt", "shopping list\n")],
    ids=["not-text", "not-a-kit"],
)
def test_other_zips_are_not_raw_data(tmp_path: Path, member: str, text: str) -> None:
    archive_path = tmp_path / "sample_extra.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member, text)
    assert _kind(archive_path) is None
