"""The library scan lists the vendor kits ``microarray`` zips, which are named
after the input (``sample_23andMe_V3.zip``), not after a vendor download."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from wgsextract_cli.commands._microarray.combined import zip_kit
from wgsextract_cli.core.microarray.revisions import read_raw_bytes
from wgsextract_cli.server.library import _kind, scan_library, stat_ctime_reliable
from wgsextract_cli.server.path_guard import PathGuard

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


def test_a_kit_from_a_dot_named_input_reads_back(tmp_path: Path) -> None:
    # `microarray make --input .sample.bam` writes .sample_23andMe_V5.zip.
    plain = tmp_path / ".sample_23andMe_V5.txt"
    plain.write_bytes(KIT.encode())
    zipped = Path(zip_kit(str(plain)))
    with zipfile.ZipFile(zipped, "a") as archive:  # as macOS Finder re-zips it
        archive.writestr("__MACOSX/._.sample_23andMe_V5.txt", "")
        archive.writestr(".DS_Store", "")
        archive.writestr("._.sample_23andMe_V5.txt", "")
    assert read_raw_bytes(zipped) == KIT.encode()


@pytest.mark.parametrize("method", [zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED])
def test_a_zipped_generated_kit_is_raw_data(tmp_path: Path, method: int) -> None:
    kit = tmp_path / "sample_23andMe_V3.zip"
    with zipfile.ZipFile(kit, "w", method) as archive:
        archive.writestr("sample_23andMe_V3.txt", KIT)
    assert _kind(kit) == "RAW"


_HEADS = Path(__file__).resolve().parents[1] / (
    "src/wgsextract_cli/assets/microarray/raw_file_templates/head"
)


@pytest.mark.parametrize("head", sorted(_HEADS.iterdir()), ids=lambda head: head.stem)
def test_every_shipped_vendor_header_zipped_is_raw_data(
    tmp_path: Path, head: Path
) -> None:
    # FTDNA, Genera and meuDNA headers name no vendor and label the genotype RESULT.
    row = b'"rs1","1","1000","AA"\n' if head.suffix == ".csv" else b"rs1\t1\t1000\tAA\n"
    kit = tmp_path / f"sample_{head.stem}.zip"
    with zipfile.ZipFile(kit, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(f"sample_{head.stem}{head.suffix}", head.read_bytes() + row)
    assert _kind(kit) == "RAW"


@pytest.mark.skipif(
    not stat_ctime_reliable(), reason="the scan cache is off without kernel ctime"
)
def test_a_rejected_zip_is_watched_so_rewriting_it_rescans(tmp_path: Path) -> None:
    folder = tmp_path / "lib" / "Alice"
    folder.mkdir(parents=True)
    archive_path = folder / "Alice_23andMe_V3.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("notes.txt", "not a kit\n")
    scan = scan_library(PathGuard([tmp_path / "lib"]))
    assert scan.unassigned == [] and scan.people == []
    assert archive_path in scan.watched_files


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
